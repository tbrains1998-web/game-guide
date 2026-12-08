"""Steps made ahead: while one step is read, the audio of the next steps is made in the background (same voice and
rate), so Next starts at once. Speaker side: prefetch() never plays sound and never blocks say(); say() of a
prefetched text makes no new audio; the audio store is keyed by (text, voice, rate) and has a size limit; tickets
(newest request wins) still work; a prefetch that fails is only logged and say() then makes the audio itself with
the usual voice order; each spoken text logs "Speak: <n> chars, sound after <x.xx> s (cached|made)".
guide.py side: reading a step of the latest answer also asks for the steps after it (at most 8, next step first),
with exactly the text say() would read, and asks for nothing when Read aloud is off.
No network and no sound: the voices are fakes that sleep, sounddevice is replaced. guide.py is never imported:
App methods are taken out with ast and run on small stand-ins.
Run: python tests/test_voice_prefetch.py   (exit 0 = all PASS)"""
import ast
import importlib.util
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import numpy as np
import sounddevice

ROOT = Path(__file__).resolve().parent.parent
GSRC = (ROOT / "guide.py").read_text(encoding="utf-8")
TREE = ast.parse(GSRC)
APP_CLASS = next(n for n in TREE.body if isinstance(n, ast.ClassDef) and n.name == "App")
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""))
    if not ok:
        fails.append(name)


def run_safely(name, fn):
    """A crash in one scenario is a FAIL for that scenario, not the end of the run."""
    try:
        fn()
    except Exception as e:
        check(name, False, f"{type(e).__name__}: {e}")


# never play sound: say() imports sounddevice inside, so patching the module is enough
played = []                      # (time, number of samples)
gate = threading.Event()
gate.set()
hold = threading.Event()         # set = each fake playback lasts until sd.stop() (or 5 s)


def fake_play(audio, rate):
    played.append((time.monotonic(), len(audio)))
    if hold.is_set():
        gate.clear()


sounddevice.play = fake_play
sounddevice.wait = lambda: gate.wait(5)
sounddevice.stop = lambda: gate.set()

spec = importlib.util.spec_from_file_location("screenread_prefetch", ROOT / "screenread.py")
sr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sr)
TMP = Path(tempfile.mkdtemp(prefix="gg_prefetch_"))
(TMP / "no_models").mkdir()
LONG = " ".join(f"Sentence number {i} is here to make the text long enough for a few chunks." for i in range(12))


def speaker(delay=0.3):
    """A Speaker whose voices are fakes; each call is recorded as (voice name, text, voice, rate).
    A text with 'slow' in it takes 0.8 s. broken = set of voice names that fail right now."""
    logs, calls, broken = [], [], set()
    s = sr.Speaker(logs.append, str(TMP / "no_models"))

    def fake(name):
        def f(text, voice="", rate=""):
            calls.append((name, text, voice, rate))
            time.sleep(0.8 if "slow" in text else delay)
            if name in broken:
                raise OSError(f"{name} broke")
            return np.full(2400 + len(text), 0.0, dtype=np.float32)
        return f
    s._edge_audio = fake("edge")
    s._kokoro_audio = fake("kokoro")
    sapi = fake("sapi")
    s._sapi_audio = lambda text, rate="+0%": sapi(text, "", rate)
    return s, logs, calls, broken


def wait_for(cond, secs=5.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def prefetched(s, n_calls, calls, secs=5.0):
    """Wait until the background worker made n_calls voices, then a little longer so it stores the last one."""
    ok = wait_for(lambda: len(calls) >= n_calls, secs)
    time.sleep(0.4)
    return ok


def timed_say(s, text, voice="v", rate="+0%", gen=None):
    played.clear()
    t0 = time.monotonic()
    s.say(text, voice, rate, gen=gen)
    return (played[0][0] - t0) if played else None


def speak_lines(logs):
    return [m for m in logs if m.startswith("Speak:")]


try:
    # ======================================================== Speaker: prefetch then say
    def s_hit():
        s, logs, calls, _ = speaker()
        if not hasattr(s, "prefetch"):
            check("Speaker has prefetch()", False)
            return
        played.clear()
        t0 = time.monotonic()
        s.prefetch(["Step 2: go left."], "v", "+0%")
        check("prefetch() returns at once (does not make the audio on the calling thread)",
              time.monotonic() - t0 < 0.1, round(time.monotonic() - t0, 3))
        prefetched(s, 1, calls)
        check("prefetch made the audio once, with the same voice and rate",
              calls == [("edge", "Step 2: go left.", "v", "+0%")], calls)
        check("prefetch never plays sound", played == [], played)
        n = len(calls)
        dt = timed_say(s, "Step 2: go left.", "v", "+0%")
        check("say() of a prefetched text makes no new audio", len(calls) == n, calls[n:])
        check("say() of a prefetched text starts at once (< 0.1 s)", dt is not None and dt < 0.1, dt)
        sl = speak_lines(logs)
        check("log line 'Speak: <n> chars, sound after <x.xx> s (cached)'",
              len(sl) == 1 and re.fullmatch(r"Speak: 16 chars, sound after \d+\.\d\d s \(cached\)", sl[0]), sl)

        # a long text has several chunks: all of them made ahead
        calls.clear()
        s.prefetch([LONG], "v", "+0%")
        n = len(sr.chunk_text(LONG))
        prefetched(s, n, calls, 10)
        check("long text: every chunk made ahead", len(calls) == n and n >= 3, (len(calls), n))
        calls.clear()
        timed_say(s, LONG, "v", "+0%")
        check("long text: say() makes no new audio for any chunk", calls == [], calls)
    run_safely("prefetch then say", s_hit)

    # ======================================================== cache miss, voice/rate are part of the key
    def s_miss_and_key():
        s, logs, calls, _ = speaker(0.2)
        if not hasattr(s, "prefetch"):
            check("Speaker has prefetch() (key test)", False)
            return
        dt = timed_say(s, "Never made ahead.", "v", "+0%")
        check("cache miss: say() still makes the audio and plays it", calls[-1][1:] == ("Never made ahead.", "v", "+0%")
              and dt is not None and dt >= 0.15, (calls, dt))   # 0.2 s fake; Windows timer steps are 15.6 ms
        sl = speak_lines(logs)
        check("cache miss logs '(made)'", sl and sl[-1].endswith("(made)") and "17 chars" in sl[-1], sl)

        s.prefetch(["Step 3: jump."], "v", "+0%")
        prefetched(s, 2, calls)
        n = len(calls)
        timed_say(s, "Step 3: jump.", "other-voice", "+0%")
        check("another voice does not reuse the old audio", len(calls) == n + 1 and calls[-1][2] == "other-voice",
              calls[n:])
        n = len(calls)
        timed_say(s, "Step 3: jump.", "v", "+20%")
        check("another rate does not reuse the old audio", len(calls) == n + 1 and calls[-1][3] == "+20%", calls[n:])
        n = len(calls)
        timed_say(s, "Step 3: jump.", "v", "+0%")
        check("same text, voice and rate: reused", len(calls) == n, calls[n:])
    run_safely("cache miss and key", s_miss_and_key)

    # ======================================================== bounded
    def s_bounded():
        s, logs, calls, _ = speaker(0.0)
        if not hasattr(s, "prefetch"):
            check("Speaker has prefetch() (bound test)", False)
            return
        texts = [f"Step {i}: do thing number {i}." for i in range(300)]
        s.prefetch(texts, "v", "+0%")
        prefetched(s, 300, calls, 10)
        store = getattr(s, "_cache", None)
        check("the audio store has a size limit (300 texts made, at most 64 kept)",
              store is not None and 0 < len(store) <= 64, store is not None and len(store))
        n = len(calls)
        timed_say(s, texts[-1], "v", "+0%")
        check("the newest text is still kept", len(calls) == n, calls[n:])
        n = len(calls)
        timed_say(s, texts[0], "v", "+0%")
        check("the oldest text was dropped (made again)", len(calls) == n + 1, calls[n:])
    run_safely("bounded", s_bounded)

    # ======================================================== prefetch never blocks say
    def s_not_blocking():
        s, logs, calls, _ = speaker(0.05)
        if not hasattr(s, "prefetch"):
            check("Speaker has prefetch() (blocking test)", False)
            return
        s.prefetch(["slow step one.", "slow step two."], "v", "+0%")
        wait_for(lambda: calls)
        dt = timed_say(s, "Quick other step.", "v", "+0%")
        check("say() of another text does not wait for the prefetch (< 0.5 s while it takes 1.6 s)",
              dt is not None and dt < 0.5, dt)

        # say() of the text being made right now: waits for it instead of making it a second time
        s.prefetch(["slow step three."], "v", "+0%")
        wait_for(lambda: any(c[1] == "slow step three." for c in calls), 5)
        timed_say(s, "slow step three.", "v", "+0%")
        n3 = sum(1 for c in calls if c[1] == "slow step three.")
        check("say() of a text being made ahead now plays it, made only once", played and n3 == 1, n3)
    run_safely("not blocking", s_not_blocking)

    # ======================================================== tickets and stop() still work
    def s_tickets():
        s, logs, calls, _ = speaker(0.0)
        if not hasattr(s, "prefetch"):
            check("Speaker has prefetch() (ticket test)", False)
            return
        s.prefetch(["old text.", "new text."], "v", "+0%")
        prefetched(s, 2, calls)
        old, new = s.stop(), s.stop()
        played.clear()
        s.say("new text.", "v", gen=new)
        n_new = len(played)
        s.say("old text.", "v", gen=old)
        check("newest ticket wins with made-ahead audio (older say stays quiet)", n_new == 1 and len(played) == 1,
              played)

        s.prefetch([LONG], "v", "+0%")
        prefetched(s, len(calls) + len(sr.chunk_text(LONG)), calls, 10)
        hold.set()
        played.clear()
        t = threading.Thread(target=s.say, args=(LONG, "v"), daemon=True)
        t.start()
        wait_for(lambda: played)
        t0 = time.monotonic()
        s.stop()
        t.join(3)
        check("stop() cuts a made-ahead say after its first chunk", not t.is_alive() and len(played) == 1
              and time.monotonic() - t0 < 2, played)
        hold.clear()
        gate.set()
    run_safely("tickets", s_tickets)

    # ======================================================== a failed prefetch is only logged
    def s_fail():
        s, logs, calls, broken = speaker(0.0)
        if not hasattr(s, "prefetch"):
            check("Speaker has prefetch() (failure test)", False)
            return
        broken.update({"edge", "sapi"})          # no Kokoro files here: every voice fails
        played.clear()
        s.prefetch(["Step 4: open the door."], "v", "+0%")
        prefetched(s, 1, calls)
        check("failed prefetch is logged", any("Step 4" in m or "ahead" in m.lower() or "prefetch" in m.lower()
                                               for m in logs if not m.startswith("Speak:")), logs)
        check("failed prefetch plays nothing", played == [], played)
        broken.clear()
        calls.clear()
        dt = timed_say(s, "Step 4: open the door.", "v", "+0%")
        check("after a failed prefetch, say() makes the audio itself (edge first) and plays it",
              calls and calls[0][0] == "edge" and dt is not None, calls)

        broken.add("edge")                       # edge down while saying: the usual voice order still works
        calls.clear()
        timed_say(s, "Step 5: climb.", "v", "+0%")
        check("say() keeps its voice order (edge, then Windows voice)", [c[0] for c in calls] == ["edge", "sapi"],
              calls)
        broken.clear()
        calls.clear()
        s.prefetch(["Step 6: rest."], "v", "+0%")
        prefetched(s, 1, calls)
        check("the worker still runs after a failure", [c[1] for c in calls] == ["Step 6: rest."], calls)
    run_safely("failure", s_fail)

    # ======================================================== only the first voice's audio is kept
    def s_fallback_not_kept():
        s, logs, calls, broken = speaker(0.0)
        broken.add("edge")                       # edge down while making ahead: the Windows voice makes it
        s.prefetch(["Step 7: swim."], "v", "+0%")
        prefetched(s, 1, calls)
        broken.clear()                           # edge works again
        calls.clear()
        timed_say(s, "Step 7: swim.", "v", "+0%")
        check("audio a fallback voice made ahead is not kept: say() uses edge once it works",
              [c[0] for c in calls] == ["edge"], calls)

        broken.add("edge")                       # the same for audio say() itself made with a fallback voice
        timed_say(s, "Step 8: dry off.", "v", "+0%")
        broken.clear()
        calls.clear()
        timed_say(s, "Step 8: dry off.", "v", "+0%")
        check("audio a fallback voice made in say() is not kept: the next say() uses edge",
              [c[0] for c in calls] == ["edge"], calls)
    run_safely("fallback not kept", s_fallback_not_kept)

    # ======================================================== the worker makes only the newest request
    def s_newest_only():
        s, logs, calls, _ = speaker(0.3)
        for k in range(1, 7):                    # six quick Next presses
            s.prefetch([f"job {k} a.", f"job {k} b."], "v", "+0%")
        wait_for(lambda: any(c[1] == "job 6 b." for c in calls), 5)
        time.sleep(0.4)
        made = [c[1] for c in calls]
        check("six quick requests: only the newest is made (plus the chunk already being made)",
              made[-2:] == ["job 6 a.", "job 6 b."] and set(made) <= {"job 1 a.", "job 6 a.", "job 6 b."}, made)

        calls.clear()
        s.prefetch(["late a.", "late b.", "late c."], "v", "+0%")
        wait_for(lambda: calls)
        s.stop()
        time.sleep(1.2)
        check("after stop() nothing more is made ahead", [c[1] for c in calls] == ["late a."], calls)
    run_safely("newest only", s_newest_only)

    # ======================================================== the worker survives anything
    def s_worker_survives():
        s, logs, calls, broken = speaker(0.0)

        def bad_log(m):
            if "ahead" in m:
                raise RuntimeError("log broke")
            logs.append(m)
        s.log = bad_log
        broken.update({"edge", "sapi"})
        s.prefetch(["Step 9: dive."], "v", "+0%")
        worker = s._worker
        prefetched(s, 1, calls)
        check("an error in the log call leaves the same worker thread alive",
              worker is not None and s._worker is worker and worker.is_alive(), (worker, s._worker))
        broken.clear()
        calls.clear()
        s.prefetch(["Step 10: swim back."], "v", "+0%")
        prefetched(s, 1, calls)
        check("an error in the log call does not stop later work ahead",
              [c[1] for c in calls] == ["Step 10: swim back."] and s._worker is worker, calls)

        s, logs, calls, _ = speaker(0.0)
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        s._worker = dead                         # a worker that died some other way
        s.prefetch(["Step 11: climb out."], "v", "+0%")
        prefetched(s, 1, calls)
        check("prefetch() starts a new worker when the old one is not alive",
              [c[1] for c in calls] == ["Step 11: climb out."], calls)
    run_safely("worker survives", s_worker_survives)

    # ======================================================== waiting for made-ahead audio ends at stop()
    def s_wait_stops():
        s, logs, calls, _ = speaker(3.0)        # a slow voice server
        s.prefetch(["Step 12: wait here."], "v", "+0%")
        wait_for(lambda: calls)
        played.clear()
        t = threading.Thread(target=s.say, args=("Step 12: wait here.", "v"), daemon=True)
        t.start()
        time.sleep(0.3)                          # say() now waits for the audio being made ahead
        t0 = time.monotonic()
        s.stop()
        t.join(2)
        dt = time.monotonic() - t0
        check("stop() during a wait for slow made-ahead audio ends say() quickly (< 0.5 s)",
              not t.is_alive() and dt < 0.5 and played == [], (round(dt, 2), played))
    run_safely("wait stops", s_wait_stops)

    # ======================================================== a replaced say() does not hold up the newest one
    def s_replaced_say():
        s, logs, calls, _ = speaker(1.0)        # a slow voice server: every chunk takes 1.0 s
        played.clear()
        a = threading.Thread(target=s.say, args=("Alpha step.", "v"), kwargs={"gen": s.stop()}, daemon=True)
        a.start()                                # guide.py way: ticket on this thread, say on its own thread
        time.sleep(0.1)                          # Next pressed again while Alpha is still being made
        tb = time.monotonic()
        b = threading.Thread(target=s.say, args=("Bravo step two.", "v"), kwargs={"gen": s.stop()}, daemon=True)
        b.start()
        b.join(5)
        a.join(5)
        lens = [n for _, n in played]
        dt = (played[0][0] - tb) if played else None
        check("a replaced say() does not make the newest wait for its synthesis (newest sound < 1.5 s, own synth 1.0 s)",
              dt is not None and dt < 1.5, round(dt, 2) if dt else dt)
        check("the replaced say() never plays, the newest plays once",
              lens == [2400 + len("Bravo step two.")], lens)
        check("speaking is off after both say() calls ended", not s.speaking and not a.is_alive() and not b.is_alive())
    run_safely("replaced say", s_replaced_say)

    # ======================================================== a failed edge in the worker ends that job
    def s_worker_edge_fails():
        s, logs, calls, broken = speaker(0.2)
        broken.add("edge")
        s.prefetch(["Step 12b: crawl.", "Step 12c: stand."], "v", "+0%")
        time.sleep(1.0)                          # time for edge, a fallback voice and the next chunk
        check("worker: edge failed, so no fallback voice and no next chunk are made in the background",
              calls == [("edge", "Step 12b: crawl.", "v", "+0%")], calls)

        s, logs, calls, broken = speaker(0.5)
        broken.add("edge")
        s.prefetch(["Step 13: run.", "Step 14: hide."], "v", "+0%")
        wait_for(lambda: calls)                  # the worker is making step 13 with edge now
        played.clear()
        t0 = time.monotonic()
        s.say("Step 13: run.", "v")              # waits on that chunk; must still get an answer
        dt = time.monotonic() - t0
        check("a say() waiting on the failed chunk still plays it soon, made with its own voice order (< 2.5 s)",
              len(played) == 1 and dt < 2.5 and [c[0] for c in calls] == ["edge", "edge", "sapi"], (round(dt, 2), calls))
        fb = [m for m in logs if "using" in m]
        check("only the say() logs a fallback line (none from the worker)", len(fb) == 1, logs)
        check("the worker logs its failure once", sum(1 for m in logs if "ahead failed" in m) == 1, logs)
    run_safely("worker edge fails", s_worker_edge_fails)

    # ======================================================== a long wait for made-ahead audio is allowed
    def s_wait_cap():
        s, logs, calls, _ = speaker(2.0)
        real = sr.time
        skew = [0.0]
        sr.time = types.SimpleNamespace(monotonic=lambda: real.monotonic() + skew[0], sleep=real.sleep)
        try:
            s.prefetch(["Step 15: wait long."], "v", "+0%")
            wait_for(lambda: calls)
            t = threading.Thread(target=s.say, args=("Step 15: wait long.", "v"), daemon=True)
            t.start()
            time.sleep(0.3)                      # say() waits for the worker's audio now
            skew[0] = 30.0                       # the clock says 30 s passed: still under the 45 s cap
            t.join(5)
        finally:
            sr.time = real
        n = sum(1 for c in calls if c[1] == "Step 15: wait long.")
        check("say() waits up to 45 s for audio being made ahead (30 s: still waits, makes it once)",
              not t.is_alive() and n == 1, n)
    run_safely("wait cap", s_wait_cap)

    # ======================================================== the offline voice loads once
    def s_kokoro_once():
        kdir = TMP / "kokoro_models"
        kdir.mkdir(exist_ok=True)
        for p in sr.kokoro_paths(kdir):
            p.write_bytes(b"x")
        made = []

        class FakeKokoro:
            def __init__(self, onnx, voices):
                made.append(onnx)
                time.sleep(0.3)

            def create(self, text, voice, speed, lang):
                return np.zeros(100, dtype=np.float32), 24000
        old = sys.modules.get("kokoro_onnx")
        sys.modules["kokoro_onnx"] = types.SimpleNamespace(Kokoro=FakeKokoro)
        try:
            s = sr.Speaker(lambda m: None, str(kdir))
            ts = [threading.Thread(target=s._kokoro_audio, args=("hi there.",), daemon=True) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(3)
            check("two threads at once load the offline voice only once", len(made) == 1, len(made))
        finally:
            if old is None:
                sys.modules.pop("kokoro_onnx", None)
            else:
                sys.modules["kokoro_onnx"] = old
    run_safely("kokoro once", s_kokoro_once)

    # ======================================================== sounddevice stand-in with a real stream's timing
    def stream_fakes(open_secs=0.0):
        """play() takes open_secs to open its stream; a stop() in that time only stops the stream before it
        (as sounddevice 0.5.6 does). A stream plays len/24000 s, wait() waits for the current one.
        Returns (fake functions, events list of (kind, thread name, time), event set when play() starts)."""
        cur = {"ev": None}
        events = []
        opening = threading.Event()

        def play(audio, rate):
            opening.set()
            time.sleep(open_secs)
            ev = threading.Event()
            cur["ev"] = ev
            events.append(("play", threading.current_thread().name, time.monotonic()))
            tm = threading.Timer(len(audio) / 24000, ev.set)
            tm.daemon = True
            tm.start()

        def stop():
            events.append(("stop", threading.current_thread().name, time.monotonic()))
            if cur["ev"]:
                cur["ev"].set()

        def wait():
            if cur["ev"]:
                cur["ev"].wait(20)
        return (play, wait, stop), events, opening

    def with_fakes(fakes, fn):
        old = sounddevice.play, sounddevice.wait, sounddevice.stop
        sounddevice.play, sounddevice.wait, sounddevice.stop = fakes
        try:
            fn()
        finally:
            sounddevice.play, sounddevice.wait, sounddevice.stop = old

    # ======================================================== a press while the sound stream is opening
    def s_stop_while_opening():
        s, logs, calls, _ = speaker()
        s._edge_audio = lambda t, v="", r="": np.zeros(24000 * 4, np.float32)   # 4 s of audio, made at once
        fakes, events, opening = stream_fakes(0.05)

        def run():
            a = threading.Thread(target=s.say, args=("Step 20: open.", "v"), kwargs={"gen": s.stop()}, daemon=True)
            a.start()
            opening.wait(2)                      # step 20's stream is opening now
            time.sleep(0.02)
            tb = time.monotonic()
            b = threading.Thread(target=s.say, args=("Step 21: close.", "v"), kwargs={"gen": s.stop()}, daemon=True)
            b.start()
            wait_for(lambda: sum(1 for e in events if e[0] == "play") >= 2, 6)
            plays = [e[2] for e in events if e[0] == "play"]
            dt = (plays[1] - tb) if len(plays) > 1 else None
            s.stop()
            a.join(6)
            b.join(6)
            check("a press while the sound stream opens still cuts it: newest sound < 1 s (4 s chunk)",
                  dt is not None and dt < 1.0, round(dt, 2) if dt is not None else plays)
        with_fakes(fakes, run)
    run_safely("stop while opening", s_stop_while_opening)

    # ======================================================== an older say() never cuts the newest one
    def s_old_say_late_cut():
        s, logs, calls, _ = speaker()
        s._edge_audio = lambda t, v="", r="": np.zeros(24000 * 3, np.float32)   # 3 s of audio, made at once
        fakes, events, _ = stream_fakes()

        class PausingLock:
            """The old say() is paused (as by a thread switch) right after each _gen_lock block."""
            def __init__(self):
                self.l = threading.Lock()

            def __enter__(self):
                self.l.acquire()

            def __exit__(self, *a):
                self.l.release()
                if threading.current_thread().name == "old":
                    time.sleep(0.3)
        s._gen_lock = PausingLock()

        def run():
            a = threading.Thread(target=s.say, args=("Step 22: old.", "v"), kwargs={"gen": s.stop()},
                                 name="old", daemon=True)
            a.start()
            time.sleep(0.05)                     # the old say passed its ticket check and is paused
            b = threading.Thread(target=s.say, args=("Step 23: new.", "v"), kwargs={"gen": s.stop()},
                                 name="new", daemon=True)
            b.start()
            wait_for(lambda: any(e[0] == "play" for e in events), 2)
            time.sleep(0.5)                      # the old say has resumed by now
            t_play = next((e[2] for e in events if e[0] == "play"), None)
            late = [round(e[2] - t_play, 2) for e in events
                    if t_play and e[0] == "stop" and e[1] == "old" and e[2] > t_play]
            s.stop()
            a.join(5)
            b.join(5)
            check("an older say() resuming late never cuts the newest sound (no sd.stop from it after the play)",
                  t_play is not None and late == [] and [e[1] for e in events if e[0] == "play"] == ["new"],
                  (late, [e[:2] for e in events]))
        with_fakes(fakes, run)
    run_safely("old say late cut", s_old_say_late_cut)

    # ======================================================== guide.py: which steps are made ahead
    class FakeThreading:
        pending = []

        class Thread:
            def __init__(self, target=None, args=(), kwargs=None, daemon=None):
                self.target, self.args, self.kwargs = target, args, kwargs or {}

            def start(self):
                FakeThreading.pending.append(self)

        @classmethod
        def run_all(cls):
            ts, cls.pending = cls.pending, []
            for t in ts:
                t.target(*t.args, **t.kwargs)

    class FakeSpeaker:
        def __init__(self):
            self.said, self.ahead, self.gen, self.speaking = [], [], 0, False

        def stop(self):
            self.gen += 1
            return self.gen

        def say(self, text, voice, rate="+0%", gen=None):
            self.said.append((text, voice, rate))

        def prefetch(self, texts, voice, rate="+0%"):
            self.ahead.append((list(texts), voice, rate))

    def build_app():
        ns = {"re": re, "json": json, "threading": FakeThreading, "time": time, "Path": Path, "log": lambda m: None,
              "CFG": {"voice_rate": "+10%"}}
        for n in APP_CLASS.body:
            if isinstance(n, ast.FunctionDef) and n.name != "__init__":
                n2 = ast.FunctionDef(**{**n.__dict__, "decorator_list": []})
                try:
                    exec(compile(ast.fix_missing_locations(ast.Module([n2], [])), "guide.py", "exec"), ns)
                except NameError:                # a type hint names a guide.py class: not needed here
                    pass
        meths = {n.name: ns[n.name] for n in APP_CLASS.body if isinstance(n, ast.FunctionDef) and n.name in ns}
        meths["__getattr__"] = lambda self, a: (lambda *x, **k: None)
        app = type("App", (), meths)()
        app.events, app.busy, app.speak, app.overlay, app.game, app.forgets = [], False, True, None, None, 0
        app.emit = app.events.append
        app.speaker, app.voice = FakeSpeaker(), "en-GB-RyanNeural"
        steps = ["1. Go **north** to the [gate](https://x.y) [3].", "- Talk to the guard", "3) Open the chest.",
                 "Rest at the fire.", "Fight the boss."]
        app.cur = {"steps": [{"text": t, "num": i + 1} for i, t in enumerate(steps)], "marks": [], "pos": 0,
                   "shots": []}
        return app

    def s_guide():
        app = build_app()
        app.say_shown_step()                     # the answer is done: step 1 is read (ask's done path)
        FakeThreading.run_all()
        check("answer done: all remaining steps are made ahead (4 of 5)",
              len(app.speaker.ahead) == 1 and len(app.speaker.ahead[0][0]) == 4, app.speaker.ahead)
        check("made ahead with the same voice and rate as say()",
              app.speaker.ahead and app.speaker.ahead[-1][1:] == ("en-GB-RyanNeural", "+10%"), app.speaker.ahead)
        first = app.speaker.ahead[-1][0] if app.speaker.ahead else []
        for _ in range(4):                       # Next to the last step
            app.step(1)
            FakeThreading.run_all()
        said = [t for t, _, _ in app.speaker.said]
        check("the text made ahead is exactly the text say() reads for steps 2 to 5, next step first",
              first == said[1:5], (first, said))
        check("each step move makes all steps after it ahead, in step order",
              [a[0] for a in app.speaker.ahead[1:]] == [said[2:5], said[3:5], said[4:5]], app.speaker.ahead)

        app = build_app()
        app.cur["steps"] = [{"text": f"Do thing {i}.", "num": i} for i in range(1, 13)]
        app.say_shown_step()
        FakeThreading.run_all()
        check("a long answer: at most 8 steps are made ahead, from the next step on",
              len(app.speaker.ahead) == 1 and app.speaker.ahead[0][0] == [f"Do thing {i}." for i in range(2, 10)],
              app.speaker.ahead)

        app = build_app()
        app.speak = False                        # Read aloud off
        app.step(1)
        FakeThreading.run_all()
        app.say_shown_step()
        FakeThreading.run_all()
        check("Read aloud off: nothing is made ahead", app.speaker.ahead == [], app.speaker.ahead)

        ask = next(n for n in APP_CLASS.body if getattr(n, "name", "") == "ask")
        check("ask's done path reads (and so makes ahead) through say_shown_step",
              "self.say_shown_step()" in ast.get_source_segment(GSRC, ask))
    run_safely("guide side", s_guide)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print("RESULT: " + ("ALL PASS" if not fails else f"{len(fails)} FAIL"))
sys.exit(1 if fails else 0)
