"""Read in-game text out loud: screenshot -> text (Claude vision or Windows OCR) -> natural voice.

Voices: Microsoft neural voices through edge-tts (free, no key, no GPU). Falls back to Kokoro offline
(only when its model files are there), then to the built-in Windows voice (SAPI).
"""

import asyncio
import json
import math
import re
import subprocess
import queue
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, wait as wait_futures
from pathlib import Path

import numpy as np

VOICES = [  # (id, label) - a short list of the most natural English voices
    ("en-US-AndrewMultilingualNeural", "Andrew (US, warm)"),
    ("en-US-AvaMultilingualNeural", "Ava (US)"),
    ("en-US-BrianMultilingualNeural", "Brian (US, casual)"),
    ("en-US-EmmaMultilingualNeural", "Emma (US)"),
    ("en-GB-RyanNeural", "Ryan (UK)"),
    ("en-GB-SoniaNeural", "Sonia (UK)"),
    ("en-IE-ConnorNeural", "Connor (Irish)"),
    ("en-US-GuyNeural", "Guy (US, narrator)"),
]


# ------------------------------------------------------------------ text from the screen
def ocr_windows(image_path: str) -> str:
    """Windows' built-in OCR (instant, CPU). Good on clean fonts, weaker on handwriting.

    Runs in a separate process: the winrt package ships its own older MSVCP140.dll, and once that is
    loaded into the app, faster-whisper (ctranslate2) crashes on it (access violation) when F10 loads it."""
    import sys
    exe = Path(sys.executable).with_name("python.exe")
    r = subprocess.run([str(exe), str(Path(__file__).resolve()), "--ocr", str(image_path)],
                       capture_output=True, text=True, encoding="utf-8", timeout=30,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "OCR process failed").strip().splitlines()[-1])
    return json.loads(r.stdout)["text"]


def _ocr_in_this_process(image_path: str) -> str:
    from PIL import Image
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    img = Image.open(image_path).convert("RGBA")
    # OCR works best at roughly 1500-2500 px wide.
    if img.width < 1500:
        img = img.resize((img.width * 2, img.height * 2))
    b, g, r, a = img.split()[2], img.split()[1], img.split()[0], img.split()[3]
    bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()
    w = DataWriter()
    w.write_bytes(bgra)
    bmp = SoftwareBitmap.create_copy_from_buffer(w.detach_buffer(), BitmapPixelFormat.BGRA8, img.width, img.height)
    engine = OcrEngine.try_create_from_user_profile_languages()

    async def run():
        return await engine.recognize_async(bmp)
    res = asyncio.run(run())
    lines = [l.text for l in res.lines]
    # Drop typical HUD/controls noise: very short lines and button prompts.
    keep = [l for l in lines if len(l) > 2 and not re.match(r"^\W?[A-Z]{1,3}\W?\s+(Back|Close|Select|Zoom|Turn|Exit|Next|Rotate)", l)]
    return "\n".join(keep).strip()


def looks_readable(text: str | None) -> bool:
    """Is the OCR result real text (vs. garbage from a handwritten / stylised font)?"""
    if not text or len(text) < 12:
        return False
    words = re.findall(r"\S+", text)
    good = [w for w in words if re.fullmatch(r"[\"'(]?[A-Za-z][a-z']*[A-Za-z]?[.,;:!?\"')]*|\d+[.,]?|[AaI][.,]?", w)
            and (re.search(r"[aeiouyAEIOUY]", w) or len(w) <= 3 or w[0].isdigit())]
    return len(words) >= 3 and len(good) / len(words) >= 0.75


READ_PROMPT = (
    "The image at {path} is a screenshot from the video game {game}. The player wants the in-game text read "
    "out loud to them. Use Read to view it, then output ONLY the readable story/in-game text - notes, letters, "
    "documents, diaries, signs, posters, subtitles, dialogue, item or file descriptions - exactly as written, "
    "in natural reading order, fixing only obvious line-break hyphenation. Leave out HUD, button prompts, "
    "controls, menus, map labels, and anything that isn't meant to be read. No comments, no quotes around it, "
    "no intro. If there is no such text, output exactly: NONE")


def text_via_claude(exe: str, image_path: str, game: str, model: str = "haiku", timeout: int = 90) -> str | None:
    """Claude reads the screenshot (handles handwriting / stylised fonts, skips UI). No GPU."""
    import brains                     # here, not at the top: brains is only needed for this Claude run
    cmd = [exe, "-p", READ_PROMPT.format(path=image_path, game=game or "a video game"),
           "--output-format", "json", "--model", model, "--allowedTools", "Read",
           "--disallowedTools", "Bash,Edit,Write,WebSearch,WebFetch,NotebookEdit,Agent", "--strict-mcp-config",
           "--settings", brains.no_plugins_settings()]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout,
                       cwd=str(Path(image_path).parent), creationflags=subprocess.CREATE_NO_WINDOW)
    d = json.loads(r.stdout)
    if d.get("is_error"):
        raise RuntimeError(d.get("result"))
    text = (d.get("result") or "").strip()
    return None if text.upper().strip(". ") == "NONE" else text


# ------------------------------------------------------------------ speaking
def chunk_text(text: str, max_len: int = 220) -> list[str]:
    """Sentence groups of ~max_len chars so the first one starts playing quickly."""
    text = re.sub(r"[ \t]+", " ", text)
    sents = re.split(r"(?<=[.!?…])\s+|\n{2,}", text)
    out, cur = [], ""
    for s in sents:
        s = s.replace("\n", " ").strip()
        if not s:
            continue
        if cur and len(cur) + len(s) > max_len:
            out.append(cur)
            cur = ""
        cur = (cur + " " + s).strip()
    if cur:
        out.append(cur)
    return out


def kokoro_paths(models_dir=None) -> tuple[Path, Path]:
    """(kokoro-v1.0.onnx, voices-v1.0.bin) in models_dir, or in models\\ next to this file when it is not set."""
    m = Path(models_dir) if models_dir else Path(__file__).resolve().parent / "models"
    return m / "kokoro-v1.0.onnx", m / "voices-v1.0.bin"


def sapi_rate(rate: str) -> int:
    """edge-tts rate like "+10%" -> SAPI Rate -10..10. SAPI rate 10 is about 3x as fast, -10 about 1/3."""
    m = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?)\s*%?\s*", rate or "")
    if not m:
        return 0
    f = max(1 + float(m.group(1)) / 100, 1e-3)
    return max(-10, min(10, round(10 * math.log(f, 3))))


class Speaker:
    """Speaks text with an edge-tts neural voice; synthesises the next chunk while the current one plays.
    stop() interrupts immediately. prefetch() makes audio ahead in the background so a later say() starts at once."""
    CACHE_MAX = 40                       # chunks of made audio kept, oldest dropped first (~a few answers)

    def __init__(self, log=print, models_dir=None):
        self.log = log
        self.models_dir = models_dir     # Kokoro model folder (None/"" = models\ next to this file)
        self.stop_flag = threading.Event()
        self.lock = threading.Lock()
        self.speaking = False
        self.gen = 0                     # every say()/stop() bumps it; older say() calls then go quiet
        self._gen_lock = threading.Lock()
        self._kokoro = None
        self._kokoro_lock = threading.Lock()   # say() and the prefetch worker may both need the model first
        self._cache = OrderedDict()      # (chunk, voice, rate) -> Future of float32 audio at 24 kHz
        self._cache_lock = threading.Lock()
        self._jobs = queue.Queue()       # (job id, texts, voice, rate) for the one prefetch worker
        self._job = 0                    # id of the newest prefetch request; prefetch() and stop() bump it
        self._worker = None

    def stop(self) -> int:
        """Cut off what is playing. Returns a ticket for say(gen=...): take it on the calling thread, so the
        newest request wins even when the worker threads start out of order."""
        with self._gen_lock:
            self.gen += 1
            ticket = self.gen
        self._drop_jobs()
        self.stop_flag.set()
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass
        return ticket

    def _edge_audio(self, text: str, voice: str, rate: str) -> np.ndarray:
        import edge_tts
        import miniaudio

        async def synth():
            buf = b""
            async for ch in edge_tts.Communicate(text, voice, rate=rate).stream():
                if ch["type"] == "audio":
                    buf += ch["data"]
            return buf
        mp3 = asyncio.run(synth())
        d = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.FLOAT32, nchannels=1, sample_rate=24000)
        return np.frombuffer(d.samples, dtype=np.float32)

    def _kokoro_audio(self, text: str) -> np.ndarray:
        with self._kokoro_lock:
            if self._kokoro is None:
                from kokoro_onnx import Kokoro
                onnx, voices = kokoro_paths(self.models_dir)
                if not (onnx.is_file() and voices.is_file()):
                    raise FileNotFoundError(f"offline voice model not found: put kokoro-v1.0.onnx and voices-v1.0.bin "
                                            f"in {onnx.parent}")
                self._kokoro = Kokoro(str(onnx), str(voices))
        samples, sr = self._kokoro.create(text, voice="af_heart", speed=1.05, lang="en-us")
        if sr != 24000:
            samples = np.interp(np.arange(0, len(samples), sr / 24000), np.arange(len(samples)), samples)
        return samples.astype(np.float32)

    def _sapi_audio(self, text: str, rate: str = "+0%") -> np.ndarray:
        """Built-in Windows voice (offline, no download) into memory: 22 kHz 16-bit mono -> float32 at 24 kHz."""
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()             # COM is per thread; say() synthesises in a worker thread
        v = ms = fmt = None
        try:
            v = win32com.client.Dispatch("SAPI.SpVoice")
            ms = win32com.client.Dispatch("SAPI.SpMemoryStream")
            fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
            fmt.Type = 22                    # SAFT22kHz16BitMono
            ms.Format = fmt
            v.AudioOutputStream = ms
            v.Rate = sapi_rate(rate)
            v.Speak(text, 16)                # SVSFIsNotXML: read "<" as text
            data = bytes(ms.GetData())
        finally:
            v = ms = fmt = None              # release the COM objects before CoUninitialize (else a warning)
            pythoncom.CoUninitialize()
        samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768
        samples = np.interp(np.arange(0, len(samples), 22050 / 24000), np.arange(len(samples)), samples)
        return samples.astype(np.float32)

    def _voice_chain(self, voice: str, rate: str):
        """synth(chunk): edge-tts, then Kokoro (only when its model files exist), then the Windows voice.
        Once a voice fails, the next one is kept for the rest of this chain."""
        voices = [("edge-tts", lambda c: self._edge_audio(c, voice, rate))]
        if all(p.is_file() for p in kokoro_paths(self.models_dir)):   # no model files = skip, no error spam
            voices.append(("offline Kokoro voice", self._kokoro_audio))
        voices.append(("Windows voice", lambda c: self._sapi_audio(c, rate)))
        cur = 0

        def synth(c):
            nonlocal cur
            err = None
            while cur < len(voices):
                name, fn = voices[cur]
                try:
                    return fn(c)
                except Exception as e:
                    err = e
                    cur += 1
                    if cur < len(voices):
                        self.log(f"{name} failed ({e}); using {voices[cur][0]}")
            raise RuntimeError(f"no voice worked: {err}")
        synth.primary = lambda: cur == 0     # True while the first voice still works (only its audio is kept)
        return synth

    def _remember(self, key, fut: Future):
        with self._cache_lock:
            self._cache[key] = fut
            self._cache.move_to_end(key)
            while len(self._cache) > self.CACHE_MAX:
                self._cache.popitem(last=False)

    def _cached(self, key, my: int):
        """Audio made earlier for key, or None. Waits for audio the prefetch worker is making right now
        (never for queued work: a key is stored only when its making starts). my: the say() ticket; the wait
        ends early when stop() or a newer say() replaced it."""
        with self._cache_lock:
            fut = self._cache.get(key)
            if fut is not None:
                self._cache.move_to_end(key)
        if fut is None:
            return None
        end = time.monotonic() + 45     # a slow voice server can take 14 s a chunk; stop()/newer say end it at once
        while not fut.done():
            if my != self.gen or time.monotonic() > end:   # replaced, or stuck: say() moves on
                return None
            wait_futures([fut], timeout=0.1)
        try:
            return fut.result()
        except Exception:                # failed: say() makes it itself
            return None

    def _drop_jobs(self) -> int:
        """Forget the queued work ahead; the worker leaves its current job after the chunk it is making.
        Returns the id for a new job."""
        with self._cache_lock:
            self._job += 1
            while True:
                try:
                    self._jobs.get_nowait()
                except queue.Empty:
                    return self._job

    def prefetch(self, texts, voice: str, rate: str = "+0%"):
        """Make the audio of texts in the background (one worker thread, never plays sound, never blocks).
        A later say() of the same text, voice and rate then plays it at once. Failures are only logged.
        Only the newest request is worked on: it replaces older ones that are not done yet."""
        self._jobs.put((self._drop_jobs(), list(texts), voice, rate))
        with self._cache_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._prefetch_loop, daemon=True)
                self._worker.start()

    def _prefetch_loop(self):
        while True:
            try:                         # nothing may end the worker: say() makes any missing audio itself
                job, texts, voice, rate = self._jobs.get()
                for c in (c for t in texts for c in chunk_text(t)):
                    if job != self._job:     # a newer request or stop()
                        break
                    key = (c, voice, rate)
                    with self._cache_lock:
                        if key in self._cache:
                            continue
                    fut = Future()
                    self._remember(key, fut)
                    try:
                        fut.set_result(self._edge_audio(c, voice, rate))   # a say() waiting for it plays it
                    except Exception as e:   # only edge ahead: a fallback voice's audio would not be kept anyway
                        with self._cache_lock:
                            if self._cache.get(key) is fut:
                                del self._cache[key]
                        fut.set_exception(e)     # a say() waiting for it makes it itself, with the full voice order
                        self.log(f"making audio ahead failed ({e}); it is made when read")
                        break
            except Exception:
                pass

    def say(self, text: str, voice: str, rate: str = "+0%", gen: int | None = None):
        """Blocking. Call from a worker thread. A newer say() or stop() replaces this one - calls
        never queue up behind each other (that read whole answers after a few F7 presses).
        gen: a ticket from stop() taken on the calling thread; None = take one now."""
        import sounddevice as sd
        from concurrent.futures import ThreadPoolExecutor
        t0 = time.monotonic()
        with self._gen_lock:
            if gen is None:
                self.gen += 1
                gen = self.gen
            my = gen
            if my != self.gen:               # a newer request came first: don't cut that one off
                return
            self.stop_flag.set()             # cut off whatever is playing now; under the lock, so a newer
            try:                             # say() cannot start playing between the check and this cut
                sd.stop()
            except Exception:
                pass
        with self.lock:
            if my != self.gen:               # replaced while waiting for the previous one to finish
                return
            self.stop_flag.clear()
            self.speaking = True
            try:
                chunks = chunk_text(text)
                if not chunks:
                    return
                chain = self._voice_chain(voice, rate)   # one chain per say: a failed voice stays skipped

                def synth(c):
                    key = (c, voice, rate)
                    audio = self._cached(key, my)
                    if audio is not None:
                        return audio, "cached"
                    if my != self.gen:                   # replaced while waiting: make nothing
                        return None, "stopped"
                    audio = chain(c)
                    if chain.primary():                  # a fallback voice's audio is not kept
                        fut = Future()
                        fut.set_result(audio)
                        self._remember(key, fut)         # Back to this step is instant too
                    return audio, "made"

                ex = ThreadPoolExecutor(1)
                try:
                    nxt = ex.submit(synth, chunks[0])
                    for i in range(len(chunks)):
                        while not nxt.done():            # replaced: free the lock now, not after this chunk's
                            if my != self.gen:           # network call (the newest say would wait for it)
                                return
                            wait_futures([nxt], timeout=0.05)
                        audio, how = nxt.result()
                        if i + 1 < len(chunks):
                            nxt = ex.submit(synth, chunks[i + 1])
                        if self.stop_flag.is_set() or my != self.gen:
                            break
                        if i == 0:
                            self.log(f"Speak: {len(text)} chars, sound after {time.monotonic() - t0:.2f} s ({how})")
                        sd.play(audio, 24000)
                        if self.stop_flag.is_set() or my != self.gen:   # a stop() while the stream opened
                            sd.stop()                                   # only stopped the stream before it
                            break
                        sd.wait()
                        if self.stop_flag.is_set() or my != self.gen:
                            break
                finally:
                    ex.shutdown(wait=False, cancel_futures=True)   # a replaced chunk finishes on its own thread
            finally:
                self.speaking = False


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "--ocr":
        print(json.dumps({"text": _ocr_in_this_process(sys.argv[2])}))
