"""Step, voice and mic checks: the step that is read aloud is always the step shown for the latest
answer (after a game switch, a new chat, a window reload, an app restart, and not while an answer is being
written); the newest read-aloud request wins even when its worker thread starts last; a voice question with no
game picked does not leave "Transcribing..." on screen; a long press with no sound says so; a missing mic is
shown; the mic name goes with its recording; the help text shows the keys you set.
guide.py is never imported (that would start the app): App methods and routes are taken out with ast and run on
small stand-ins. No sound is played or recorded (sounddevice is replaced), temp folders only.
Run: python tests/test_step_voice_mic.py   (exit 0 = all PASS)"""
import ast
import asyncio
import importlib.util
import json
import re
import shutil
import sys
import tempfile
import types
from pathlib import Path

import numpy as np
import sounddevice

ROOT = Path(__file__).resolve().parent.parent
GSRC = (ROOT / "guide.py").read_text(encoding="utf-8")
TREE = ast.parse(GSRC)
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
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


# ------------------------------------------------------------ stand-ins
class FakeThreading:
    """threading for the methods under test: threads are kept in a list and run when the test says so."""
    pending = []

    class Thread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target, self.args, self.kwargs = target, args, kwargs or {}

        def start(self):
            FakeThreading.pending.append(self)

    @classmethod
    def run_all(cls, reverse=False):
        ts, cls.pending = cls.pending, []
        for t in (reversed(ts) if reverse else ts):
            t.target(*t.args, **t.kwargs)


class FakeClock:
    now = 1000.0

    @classmethod
    def time(cls):
        return cls.now


class FakeGame:
    def __init__(self, name, history=()):
        self.name, self._h, self.meta, self.dossier = name, list(history), {}, ""
        self.dir = TMP / name
        self.dir.mkdir(parents=True, exist_ok=True)

    def history(self):
        return list(self._h)

    def save_meta(self):
        pass


GAMES = {}      # name -> FakeGame that GameStore(name) gives back


def answer(*texts):
    return {"role": "assistant", "content": "\n".join(texts), "steps": [{"text": t, "num": i + 1}
                                                                       for i, t in enumerate(texts)]}


def guide_top(name):
    return next(n for n in TREE.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)


def build_app(ns):
    """An App with every method from guide.py (compiled into ns, so they see the stand-ins), no __init__."""
    for n in APP_CLASS.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name != "__init__":
            n2 = ast.FunctionDef(**{**n.__dict__, "decorator_list": []}) if isinstance(n, ast.FunctionDef) \
                else ast.AsyncFunctionDef(**{**n.__dict__, "decorator_list": []})
            exec(compile(ast.fix_missing_locations(ast.Module([n2], [])), "guide.py", "exec"), ns)
    meths = {n.name: ns[n.name] for n in APP_CLASS.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name != "__init__"}
    meths["__getattr__"] = lambda self, a: (lambda *x, **k: None)   # other App methods: do nothing
    return type("App", (), meths)()


def route(ns, name):
    """A route function from guide.py without its @routes decorator."""
    n = guide_top(name)
    n2 = ast.AsyncFunctionDef(**{**n.__dict__, "decorator_list": []})
    exec(compile(ast.fix_missing_locations(ast.Module([n2], [])), "guide.py", "exec"), ns)
    return ns[name]


class Speaker:
    """Records what would be read; stop() hands out tickets like screenread.Speaker."""
    def __init__(self):
        self.said, self.gen, self.speaking = [], 0, False

    def stop(self):
        self.gen += 1
        return self.gen

    def say(self, text, voice, rate="+0%", gen=None):
        self.said.append(text)

    def prefetch(self, texts, voice, rate="+0%"):     # audio made ahead: nothing to make here
        pass


def new_ns(app_holder=None):
    logs = []
    ns = {"re": re, "json": json, "asyncio": asyncio, "np": np, "threading": FakeThreading, "time": FakeClock,
          "traceback": __import__("traceback"), "datetime": __import__("datetime").datetime, "Path": Path,
          "log": logs.append, "CFG": {"voice_rate": "+0%", "mic_device": ""}, "BASE": TMP,
          "GameStore": lambda name: GAMES.setdefault(name, FakeGame(name)),
          "write_atomic": lambda p, t: Path(p).write_text(t, encoding="utf-8"),
          "beep": lambda *a: None, "save_settings": lambda **k: None, "window_gone": lambda: None,
          "load_vocab": lambda g: "", "web": types.SimpleNamespace(json_response=lambda x: x)}
    exec(compile(ast.Module([guide_top("pick_mic")], []), "guide.py", "exec"), ns)
    app = build_app(ns)
    app.events, app.loop, app.busy, app.speak, app.overlay = [], None, False, True, None
    app.emit = app.events.append
    app.speaker, app.voice, app.cur, app.game, app.candidate = Speaker(), "v", None, None, None
    app.games_map, app.games_map_path, app.pending_shots = {}, TMP / "games" / "games.json", []
    app.clients, app.forgets = set(), 0
    app.push_state = app.start_sense = app.ensure_dossier = lambda *a, **k: None
    ns["APP"] = app
    return ns, app, logs


def read_now(app):
    """What the voice reads right now for Read-aloud-ON (say_shown_step), "" when nothing."""
    app.speaker.said.clear()
    app.say_shown_step()
    FakeThreading.run_all()
    return app.speaker.said[-1] if app.speaker.said else ""


def page_pos(events):
    """The step the window shows for its latest answer after these events: a history event resets it to 0,
    a later step event moves it."""
    pos = None
    for ev in events:
        if ev.get("type") == "history":
            pos = 0
        elif ev.get("type") == "step" and pos is not None:
            pos = ev["pos"]
    return pos


def server_pos(app):
    return app.cur["pos"] if app.cur else 0


TMP = Path(tempfile.mkdtemp(prefix="gg_fix1_"))
try:
    # ======================================================== restart -> Next / F7 still work
    def s_restart():
        ns, app, _ = new_ns()
        app.game = FakeGame("Restarted", [{"role": "user", "content": "q"}, answer("Go north.", "Open the door.",
                                                                                   "Take the key.")])
        app.speak = False
        app.step(delta=1)                       # app.cur is None, as right after a restart
        steps = [e for e in app.events if e.get("type") == "step"]
        check("after a restart, Next on the latest answer moves to step 2", steps == [{"type": "step", "pos": 1}],
              steps)
        app.speak = True
        check("after a restart, Read aloud reads the shown step 2", read_now(app) == "Open the door.",
              app.speaker.said)
    run_safely("restart scenario", s_restart)

    # ======================================================== game switch
    def s_game_switch():
        ns, app, _ = new_ns()
        app.game = FakeGame("Old")
        app.cur = {"steps": answer("Old 1", "Old 2", "Old 3")["steps"], "marks": [], "pos": 2, "shots": []}
        GAMES["New"] = FakeGame("New", [answer("New 1", "New 2")])
        app.set_game("New")
        check("after a game switch, Read aloud reads the new game's shown step", read_now(app).startswith("New 1"),
              app.speaker.said)
        app.events.clear()
        app.speak = False
        app.step(delta=1)
        steps = [e for e in app.events if e.get("type") == "step"]
        check("after a game switch, Next moves the new game's answer to step 2",
              steps == [{"type": "step", "pos": 1}] and app.cur and app.cur["steps"][1]["text"] == "New 2",
              (steps, app.cur))
    run_safely("game switch scenario", s_game_switch)

    def s_same_game_again():
        ns, app, _ = new_ns()
        GAMES["Same"] = FakeGame("Same", [answer("S1", "S2", "S3")])
        app.game = GAMES["Same"]
        app.cur = {"steps": answer("S1", "S2", "S3")["steps"], "marks": [], "pos": 2, "shots": []}
        app.set_game("Same", "same.exe")        # picked again from the window list: history is sent again
        check("same game picked again: window and server show the same step",
              page_pos(app.events) == server_pos(app), (page_pos(app.events), server_pos(app)))
    run_safely("same game scenario", s_same_game_again)

    # ======================================================== new chat, and Read aloud ON while writing
    def s_api_set():
        ns, app, _ = new_ns()
        api_set = route(ns, "api_set")
        app.game = FakeGame("Chat", [answer("Chat 1", "Chat 2")])
        app.cur = {"steps": answer("Chat 1", "Chat 2")["steps"], "marks": [], "pos": 1, "shots": []}

        def post(d):
            return asyncio.run(api_set(types.SimpleNamespace(json=lambda: _aw(d))))
        app.game._h = []                        # the new chat moved history.jsonl away
        post({"clear_chat": True})
        app.speaker.said.clear()
        post({"speak": True})
        FakeThreading.run_all()
        check("after New chat, Read aloud ON reads nothing (no answer shown)", app.speaker.said == [],
              app.speaker.said)

        app.cur = {"steps": answer("Prev 1", "Prev 2")["steps"], "marks": [], "pos": 1, "shots": []}
        app.busy = True                         # a new answer is being written; the window shows it, not P2
        app.speaker.said.clear()
        post({"speak": True})
        FakeThreading.run_all()
        check("Read aloud ON while an answer is being written reads nothing", app.speaker.said == [],
              app.speaker.said)

    async def _aw(d):
        return d
    run_safely("api_set scenario", s_api_set)

    # ======================================================== window reload
    def s_reload():
        ns, app, _ = new_ns()
        events = route(ns, "events")
        app.game = FakeGame("Reload", [answer("Reload 1", "Reload 2", "Reload 3")])
        app.cur = {"steps": answer("Reload 1", "Reload 2", "Reload 3")["steps"], "marks": [], "pos": 2, "shots": []}
        app.state = lambda: {"type": "state"}
        sent = []

        class Resp:
            def __init__(self, **k):
                pass

            async def prepare(self, req):
                pass

            async def write(self, b):
                s = b.decode()
                if "__end" in s or s.startswith(":"):
                    raise ConnectionResetError
                sent.append(json.loads(s[len("data: "):]))

        class Clients(set):
            def add(self, q):
                q.put_nowait({"type": "__end"})
                super().add(q)
        app.clients = Clients()
        ns["web"] = types.SimpleNamespace(StreamResponse=Resp, json_response=lambda x: x)
        asyncio.run(events(None))
        check("window reload: window and server show the same step", page_pos(sent) == server_pos(app),
              (page_pos(sent), server_pos(app), sent[1:]))
    run_safely("reload scenario", s_reload)

    # ======================================================== voice question, no game picked
    def s_no_game():
        ns, app, _ = new_ns()
        app.game = None
        asyncio.run(app.ask("where do I go", source="voice"))
        st = [e for e in app.events if e.get("type") == "status"]
        check('no game picked: the status ("Transcribing...") is cleared', st and st[-1]["text"] == "", app.events)
    run_safely("no game scenario", s_no_game)

    # ======================================================== newest read-aloud request wins
    played = []
    sounddevice.play = lambda a, r: played.append(len(a))
    sounddevice.wait = lambda: None
    sounddevice.stop = lambda: None
    spec = importlib.util.spec_from_file_location("screenread_fix1", ROOT / "screenread.py")
    sr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sr)

    def s_voice():
        ns, app, _ = new_ns()
        read = []
        sp = sr.Speaker(lambda m: None, str(TMP / "no_models"))
        sp._edge_audio = lambda text, voice, rate: (read.append(text), np.zeros(240, np.float32))[1]
        app.speaker = sp
        app.cur = {"steps": answer("Step A", "Step B", "Step C")["steps"], "marks": [], "pos": 0, "shots": []}
        app.step(delta=1)                       # Next ...
        app.step(delta=1)                       # ... Next: step 3 is shown
        FakeThreading.run_all(reverse=True)     # the second worker thread happens to start first
        check("fast Next/Next: only the shown step 3 is read (the older request stays quiet)",
              read and "Step C" in read[-1] and not any("Step B" in t for t in read), read)
        read.clear()
        app.cur["pos"] = 1
        app.step(delta=5)                       # past the end: "That was the last step."
        app.step(delta=-1)                      # Back right after: step 1 shown
        FakeThreading.run_all(reverse=True)
        check("'last step' then Back: the older 'That was the last step.' stays quiet",
              read and not any("last step" in t for t in read), read)
    run_safely("fast Next scenario", s_voice)

    def s_voice_speaker():
        sp = sr.Speaker(lambda m: None, str(TMP / "no_models"))
        read = []
        sp._edge_audio = lambda text, voice, rate: (read.append(text), np.zeros(240, np.float32))[1]
        old, new = sp.stop(), sp.stop()
        sp.say("new text", "v", gen=new)
        sp.say("old text", "v", gen=old)
        check("Speaker.say(gen=older ticket) does not speak", read == ["new text"], read)
        read.clear()
        sp.say("plain", "v")
        check("Speaker.say without a ticket still speaks", read == ["plain"], read)
    run_safely("Speaker ticket scenario", s_voice_speaker)

    # ======================================================== mic start / stop / transcribe
    DEVICES = [{"name": "Microsoft Sound Mapper - Input", "max_input_channels": 2, "hostapi": 0},
               {"name": "Microfoon (HyperX Cloud Alpha W", "max_input_channels": 1, "hostapi": 0},
               {"name": "Microphone (Yeti Stereo Microph", "max_input_channels": 2, "hostapi": 0}]
    broken = set()

    class FakeStream:
        def __init__(self, device=None, callback=None, **k):
            self.device = device

        def start(self):
            if self.device in broken:
                raise OSError("device busy")

        def stop(self):
            pass

        def close(self):
            pass

    def query_devices(dev=None, kind=None):
        if kind is None:
            return DEVICES
        return DEVICES[0 if dev is None else dev]
    sys.modules["sounddevice"] = types.SimpleNamespace(InputStream=FakeStream, query_devices=query_devices,
                                                       query_hostapis=lambda: [{"name": "MME"}])

    def mic_app():
        ns, app, logs = new_ns()
        app.recording, app.whisper, app.chunks, app.stream, app.mic_name = False, object(), [], None, "x"
        return ns, app, logs

    def toasts(app):
        return [e["text"] for e in app.events if e.get("type") == "toast"]

    def s_long_press():
        ns, app, _ = mic_app()
        app.mic_start()
        FakeClock.now += 1.0                    # held 1 s, no audio arrived
        app.mic_stop()
        FakeThreading.run_all()
        t = toasts(app)
        check("long press, no audio: the no-words toast with level 0.000",
              any("Didn't hear anything" in x and "level 0.000" in x for x in t), app.events)
        app.events.clear()
        app.mic_start()
        FakeClock.now += 0.1                    # a short tap
        app.mic_stop()
        FakeThreading.run_all()
        check("short tap: still no toast", toasts(app) == [], app.events)
    run_safely("long press scenario", s_long_press)

    def s_missing_mic():
        ns, app, logs = mic_app()
        ns["CFG"]["mic_device"] = "Blue Snowball"
        app.mic_start()
        check("wanted mic not found: toast \"Mic 'Blue Snowball' not found, using Windows default\"",
              "Mic 'Blue Snowball' not found, using Windows default" in toasts(app), (toasts(app), logs))
        check("the log line is still there", any("not found" in l for l in logs), logs)
        app.mic_stop(send=False)
        FakeThreading.pending.clear()
        app.events.clear()
        ns["CFG"]["mic_device"] = "yeti"
        broken.add(2)
        app.mic_start()
        broken.clear()
        check("wanted mic fails to open: a toast says the Windows default is used",
              any("yeti" in x and "Windows default" in x for x in toasts(app)), (toasts(app), logs))
        app.mic_stop(send=False)
        FakeThreading.pending.clear()
    run_safely("missing mic scenario", s_missing_mic)

    def s_mic_name():
        ns, app, logs = mic_app()
        ns["CFG"]["mic_device"] = "yeti"
        app.mic_start()
        FakeClock.now += 1.0
        app.mic_stop()                          # its transcribe thread has not run yet ...
        ns["CFG"]["mic_device"] = "hyperx"
        app.mic_start()                         # ... when the next recording starts on another mic
        FakeThreading.run_all()
        first = next((l for l in logs if l.startswith("Mic: ")), "")
        check("the transcribe of a recording names the mic it was made with", "Yeti" in first, logs)
    run_safely("mic name scenario", s_mic_name)

    # ======================================================== help text keys
    keys = re.search(r'<div id="keys".*?\n</div>\n', HTML, re.S).group(0)
    live = re.sub(r'<kbd[^>]*\bid="[^"]+"[^>]*>F\d+</kbd>|<[^>]*\bdata-k="[^"]+"[^>]*>F\d+</[a-z]+>', "", keys)
    fixed = sorted(set(re.findall(r"\bF(?:4|6|7|8|10|11)\b", live)))
    check("shortcut help: no key name typed in by hand (they follow your settings)", not fixed, fixed)
    check("the Read aloud help line uses the live next key", re.search(
        r'Read aloud</td><td>[^<]*<[^>]*data-k="next"', keys) is not None)
    check("the screenshot note uses the live screenshot key", "press F11 again" not in HTML)
    check("applyState fills every data-k key", re.search(r'querySelectorAll\("\[data-k\]"\)', HTML) is not None)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print()
print("RESULT: " + ("ALL PASS" if not fails else f"FAIL {len(fails)}: {fails}"))
sys.exit(1 if fails else 0)
