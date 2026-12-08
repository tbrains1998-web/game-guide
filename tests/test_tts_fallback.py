"""Read-aloud voice order: online edge-tts first, then Kokoro (only when both model files exist), then the
built-in Windows (SAPI) voice. If every voice fails, say() raises RuntimeError("no voice worked: ...").
No network and no sound: the voices are fakes, and sounddevice's play/wait/stop are replaced while say() runs.
The one real call is _sapi_audio (Windows voice into memory, never played).
Run: python tests/test_tts_fallback.py   (exit 0 = all PASS)"""
import importlib.util
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import sounddevice

ROOT = Path(__file__).resolve().parent.parent
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""))
    if not ok:
        fails.append(name)


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# never play sound: say() imports sounddevice inside, so patching the module is enough
played = []
wait_gate = threading.Event()
wait_gate.set()
hold = threading.Event()                    # set = each fake playback lasts until sd.stop() (or 5 s)


def fake_play(audio, rate):
    played.append((len(audio), rate))
    if hold.is_set():
        wait_gate.clear()


sounddevice.play = fake_play
sounddevice.wait = lambda: wait_gate.wait(5)
sounddevice.stop = lambda: wait_gate.set()

sr = load(ROOT / "screenread.py", "screenread_under_test")
tmp = Path(tempfile.mkdtemp(prefix="gg_tts_"))
TONE = np.zeros(2400, dtype=np.float32)
LONG = " ".join(f"Sentence number {i} is here to make the text long enough for a few chunks." for i in range(12))


def speaker(models_dir, edge_ok=True, kokoro_ok=True, sapi_ok=True):
    """A Speaker whose voices are fakes that record which one was asked for each chunk."""
    logs, used = [], []
    s = sr.Speaker(lambda m: m.startswith("Speak:") or logs.append(m), str(models_dir))   # timing line: not a fallback

    def fake(name, ok):
        def f(*a):
            used.append(name)
            if not ok:
                raise OSError(f"{name} broke")
            return TONE
        return f
    s._edge_audio = fake("edge", edge_ok)
    s._kokoro_audio = fake("kokoro", kokoro_ok)
    s._sapi_audio = fake("sapi", sapi_ok)
    return s, logs, used


try:
    empty = tmp / "no_models"
    empty.mkdir()
    full = tmp / "models"
    full.mkdir()
    (full / "kokoro-v1.0.onnx").write_bytes(b"x")
    (full / "voices-v1.0.bin").write_bytes(b"x")

    # ------------------------------------------------------------ edge works -> only edge
    s, logs, used = speaker(empty)
    played.clear()
    s.say("Step one: go north.", "en-US-AndrewMultilingualNeural")
    check("edge OK: edge used", used == ["edge"], used)
    check("edge OK: audio played at 24 kHz", played == [(len(TONE), 24000)], played)
    check("edge OK: no fallback log", not logs, logs)

    # ------------------------------------------------------------ edge fails, no Kokoro files -> Windows voice
    s, logs, used = speaker(empty, edge_ok=False)
    played.clear()
    s.say("Step one: go north.", "v")
    check("edge fails, no Kokoro files: Kokoro not tried", "kokoro" not in used, used)
    check("edge fails, no Kokoro files: Windows voice used", used == ["edge", "sapi"], used)
    check("edge fails: audio still played", len(played) == 1, played)
    check("fallback logged once, naming the Windows voice",
          len(logs) == 1 and "Windows voice" in logs[0] and "edge" in logs[0].lower(), logs)

    # ------------------------------------------------------------ edge fails, Kokoro files exist -> Kokoro
    s, logs, used = speaker(full, edge_ok=False)
    s.say("Step one: go north.", "v")
    check("Kokoro files exist: Kokoro used after edge", used == ["edge", "kokoro"], used)
    check("Kokoro fallback logged", len(logs) == 1 and "Kokoro" in logs[0], logs)

    s, logs, used = speaker(full, edge_ok=False, kokoro_ok=False)
    s.say("Step one: go north.", "v")
    check("edge + Kokoro fail: Windows voice used", used == ["edge", "kokoro", "sapi"], used)

    # ------------------------------------------------------------ the chosen fallback stays for the rest of the say
    s, logs, used = speaker(empty, edge_ok=False)
    n = len(sr.chunk_text(LONG))
    s.say(LONG, "v")
    check("long text has several chunks", n >= 3, n)
    check("edge tried once, then Windows voice for every chunk", used == ["edge"] + ["sapi"] * n, used)
    check("only one fallback log line per say", len(logs) == 1, logs)

    # ------------------------------------------------------------ every voice fails -> RuntimeError
    s, logs, used = speaker(full, edge_ok=False, kokoro_ok=False, sapi_ok=False)
    err = None
    try:
        s.say("Step one.", "v")
    except RuntimeError as e:
        err = e
    check("all voices fail: RuntimeError", err is not None)
    check("error starts with 'no voice worked:' and holds the last error",
          err is not None and str(err).startswith("no voice worked:") and "sapi broke" in str(err), err)
    check("speaking flag cleared after the error", s.speaking is False)

    # ------------------------------------------------------------ stop() still cuts the Windows voice
    s, logs, used = speaker(empty, edge_ok=False)
    hold.set()
    played.clear()
    t = threading.Thread(target=s.say, args=(LONG, "v"), daemon=True)
    t.start()
    for _ in range(100):
        if played:
            break
        time.sleep(0.02)
    t0 = time.time()
    s.stop()
    t.join(3)
    check("stop() ends say() quickly on the Windows voice", not t.is_alive() and time.time() - t0 < 2,
          round(time.time() - t0, 2))
    check("stop() cut it after the first chunk", len(played) == 1, played)
    hold.clear()
    wait_gate.set()

    # ------------------------------------------------------------ voice_rate -> SAPI Rate (-10..10)
    rate = getattr(sr, "sapi_rate", None)
    check("sapi_rate exists", callable(rate))
    if callable(rate):
        cases = {"+0%": 0, "": 0, "junk": 0, "+10%": 1, "-10%": -1, "+50%": 4, "-50%": -6,
                 "+100%": 6, "+500%": 10, "-99%": -10}
        got = {k: rate(k) for k in cases}
        check("voice_rate maps to SAPI rate", got == cases, got)

    # ------------------------------------------------------------ the real Windows voice (into memory, not played)
    real = sr.Speaker(print, str(empty))
    box = {}

    def work():                            # say() synthesises in a worker thread, so test it the same way
        try:
            box["a"] = real._sapi_audio("Step two: open the chest.", "+0%")
        except Exception as e:
            box["e"] = e
    th = threading.Thread(target=work)
    th.start()
    th.join(30)
    a = box.get("a")
    check("_sapi_audio ran", a is not None, box.get("e"))
    if a is not None:
        secs = len(a) / 24000
        check("_sapi_audio gives float32 mono", a.dtype == np.float32 and a.ndim == 1, (a.dtype, a.shape))
        check("_sapi_audio length fits 24 kHz (1-5 s)", 1 < secs < 5, round(secs, 2))
        check("_sapi_audio is not silent", float(np.abs(a).max()) > 0.05, float(np.abs(a).max()))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print()
print("RESULT: " + ("ALL PASS" if not fails else f"FAIL {len(fails)}: {fails}"))
sys.exit(1 if fails else 0)
