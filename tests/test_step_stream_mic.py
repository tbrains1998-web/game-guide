"""Step, mic and window checks: Next / Back / the next-step key do nothing while an answer is being written
(the old answer is not moved or read, the window gets no step event); an answer that ends after a game switch
does not become the new game's step, overlay or voice; a real short question is not called "Didn't hear
anything"; the mic list only drops a name MME cut to 31 characters; button tooltips show the keys you set and
the README says a missing mic shows a message in the window (with the same text as the window); the same game
picked again while an answer is written (same name, a new GameStore object) still gets that answer as its step,
overlay and voice; an answer whose game was switched or whose chat was cleared is not drawn into the current chat,
the window is redrawn from the saved chat instead; messages name the keys you set.
guide.py is never imported (that would start the app): App methods and helpers are taken out with ast and run
on small stand-ins. No sound is played or recorded, temp folders only.
Run: python tests/test_step_stream_mic.py   (exit 0 = all PASS)"""
import ast
import asyncio
import difflib
import json
import re
import shutil
import sys
import tempfile
import types
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
GSRC = (ROOT / "guide.py").read_text(encoding="utf-8")
TREE = ast.parse(GSRC)
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
APP_CLASS = next(n for n in TREE.body if isinstance(n, ast.ClassDef) and n.name == "App")

fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""))
    if not ok:
        fails.append(name)


def run_safely(name, fn):
    try:
        fn()
    except Exception as e:
        check(name, False, f"{type(e).__name__}: {e}")


class FakeThreading:
    """Threads are kept in a list and run when the test says so."""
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


class FakeGame:
    def __init__(self, name, history=()):
        self.name, self._h, self.meta, self.dossier, self.notes = name, list(history), {}, "", ""
        self.last_map, self.last_map_age = None, None
        self.dir = TMP / name
        self.dir.mkdir(parents=True, exist_ok=True)

    def history(self):
        return list(self._h)

    def append(self, m):
        self._h.append(m)

    def save_meta(self):
        pass

    def map_icons(self):
        return ""

    def set_map_icons(self, legend):
        return False

    def replace_notes(self, notes, seen=None):
        pass


class Speaker:
    def __init__(self):
        self.said, self.gen = [], 0

    def stop(self):
        self.gen += 1
        return self.gen

    def say(self, text, voice, rate="+0%", gen=None):
        self.said.append(text)

    def prefetch(self, texts, voice, rate="+0%"):     # audio made ahead: nothing to make here
        pass


class Overlay:
    def __init__(self):
        self.shown, self.pos = [], []

    def show_answer(self, steps, marks, shots):
        self.shown.append([s["text"] for s in steps])

    def set_pos(self, p):
        self.pos.append(p)

    def set_status(self, t):
        pass

    def finished(self):
        pass

    def clear(self):
        pass


def answer(*texts):
    return {"role": "assistant", "content": "\n".join(texts),
            "steps": [{"text": t, "num": i + 1} for i, t in enumerate(texts)]}


def top_nodes(*names):
    """Top-level functions, classes and NAME = ... lines of guide.py."""
    out = []
    for n in TREE.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name in names:
            out.append(n)
        elif isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets):
            out.append(n)
    return out


def build_app(ns):
    for n in APP_CLASS.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name != "__init__":
            n2 = type(n)(**{**n.__dict__, "decorator_list": []})
            exec(compile(ast.fix_missing_locations(ast.Module([n2], [])), "guide.py", "exec"), ns)
    meths = {n.name: ns[n.name] for n in APP_CLASS.body
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name != "__init__"}
    meths["__getattr__"] = lambda self, a: (lambda *x, **k: None)   # other App methods: do nothing
    return type("App", (), meths)()


def split_steps(text):
    return [{"text": l, "num": i + 1} for i, l in enumerate(l for l in text.splitlines() if l.strip())]


def new_ns():
    logs = []
    ns = {"re": re, "json": json, "asyncio": asyncio, "np": np, "threading": FakeThreading, "time": __import__("time"),
          "difflib": difflib, "traceback": __import__("traceback"), "Path": Path, "log": logs.append,
          "CFG": {"voice_rate": "+0%", "mic_device": "", "brain_order": ["fake"]}, "BASE": TMP,
          "GameStore": lambda name: GAMES.setdefault(name, FakeGame(name)), "beep": lambda *a: None,
          "write_atomic": lambda p, t: Path(p).parent.mkdir(parents=True, exist_ok=True) or Path(p).write_text(t),
          "save_settings": lambda **k: None, "load_vocab": lambda g: "", "update_vocab": lambda g, t: None,
          "overlay": types.SimpleNamespace(split_steps=split_steps),
          "marks": types.SimpleNamespace(split_marks=lambda a, s: (a, [])),
          "mapnav": types.SimpleNamespace(MAX_LAST_MAP_AGE=600),
          "brains": types.SimpleNamespace(BRAINS={})}
    exec(compile(ast.Module(top_nodes("slugify", "MAP_Q_RE", "WHATSLEFT_RE", "NotesFilter", "strip_sources",
                                      "strip_preamble", "split_tag", "split_notes", "mic_list"), []),
                 "guide.py", "exec"), ns)
    app = build_app(ns)
    app.events, app.busy, app.speak, app.overlay, app.cancel = [], False, True, None, False
    app.emit = app.events.append
    app.speaker, app.voice, app.cur, app.game, app.candidate = Speaker(), "v", None, None, None
    app.games_map, app.games_map_path, app.pending_shots = {}, TMP / "games" / "games.json", []
    app.strong_shots, app.map_shots, app.old_map_shots = set(), set(), set()
    app.level, app.brain_warning, app.clients, app.forgets = "hint", None, set(), 0
    app.push_state = app.start_sense = app.ensure_dossier = lambda *a, **k: None
    return ns, app, logs


def toasts(app):
    return [e["text"] for e in app.events if e.get("type") == "toast"]


GAMES = {}
TMP = Path(tempfile.mkdtemp(prefix="gg_stream_"))
try:
    # ======================================================== next step while an answer is being written
    def s_step_while_busy():
        ns, app, _ = new_ns()
        app.overlay = Overlay()
        app.game = FakeGame("Busy", [answer("Old 1", "Old 2", "Old 3")])
        app.cur = {"steps": answer("Old 1", "Old 2", "Old 3")["steps"], "marks": [], "pos": 0, "shots": []}
        app.busy = True                         # a new answer is streaming into the window
        app.step(1)                             # the next-step key in game, or Next in the window
        FakeThreading.run_all()
        steps = [e for e in app.events if e.get("type") == "step"]
        check("while an answer is being written, Next sends no step event to the window", steps == [], steps)
        check("while an answer is being written, the old answer stays on its step", app.cur["pos"] == 0,
              app.cur["pos"])
        check("while an answer is being written, nothing is read aloud", app.speaker.said == [], app.speaker.said)
        check("while an answer is being written, the overlay does not move", app.overlay.pos == [], app.overlay.pos)
        check("while an answer is being written, a short message says to wait",
              any("Wait" in t for t in toasts(app)), toasts(app))
        app.busy = False
        app.events.clear()
        app.step(1)
        steps = [e for e in app.events if e.get("type") == "step"]
        check("after the answer is done, Next moves the step again", steps == [{"type": "step", "pos": 1}], steps)
    run_safely("next step while busy scenario", s_step_while_busy)

    def s_window_stepnav():
        fill = re.search(r"function fillBot\(d, m, streaming\) \{.*?\n\}", HTML, re.S).group(0)
        check("the window shows Next/Back buttons only on a finished answer",
              re.search(r'if \(!streaming\) body \+= `<div class="stepnav">', fill) is not None)
    run_safely("window step buttons scenario", s_window_stepnav)

    # ======================================================== game switch while an answer is being written
    def s_switch_during_answer():
        ns, app, _ = new_ns()
        app.overlay = Overlay()
        old = GAMES["OldGame"] = FakeGame("OldGame")
        new = GAMES["NewGame"] = FakeGame("NewGame", [{"role": "user", "content": "q"}, answer("New 1", "New 2")])
        app.game = old

        class Brain:
            def __init__(self, cfg):
                pass

            async def ask(self, req):
                yield {"type": "token", "text": "Old answer 1\nOld answer 2"}
                app.set_game("NewGame")          # the player switches game while the answer is written
                yield {"type": "token", "text": "\nOld answer 3"}
        ns["brains"].BRAINS["fake"] = Brain
        app.overlay.shown.clear()
        asyncio.run(app.ask("how do I open the gate"))
        FakeThreading.run_all()
        check("answer finished after a game switch: the old game keeps its answer",
              any(m.get("role") == "assistant" and "Old answer 3" in m["content"] for m in old.history()),
              old.history())
        cur = app.latest()
        check("answer finished after a game switch: the new game's latest answer is still its own",
              cur and cur["steps"][0]["text"] == "New 1", cur)
        check("answer finished after a game switch: the overlay does not show the old game's answer",
              not any("Old answer 1" in s for shown in app.overlay.shown for s in shown), app.overlay.shown)
        check("answer finished after a game switch: the old game's answer is not read aloud",
              not any("Old answer" in s for s in app.speaker.said), app.speaker.said)
        check("answer finished after a game switch: busy is cleared", app.busy is False)
        app.speaker.said.clear()
        app.step(1)
        FakeThreading.run_all()
        check("answer finished after a game switch: Next reads the new game's step 2",
              app.speaker.said == ["New 2."], app.speaker.said)
    run_safely("game switch while answering scenario", s_switch_during_answer)

    # ======================================================== a real short question vs a silent long press
    def s_short_speech():
        ns, app, logs = new_ns()
        app.whisper_lock = __import__("threading").Lock()
        app._load_whisper = lambda: types.SimpleNamespace(transcribe=lambda *a, **k: ([], None))
        speech = [(0.3 * np.sin(np.arange(16000 * 0.35) / 5)).astype(np.float32)]
        app._transcribe(speech, True, "Yeti", 0.45)     # held 0.45 s, 0.35 s of real sound came in
        check("a real short question (held 0.45 s, loud sound) is not called \"Didn't hear anything\"",
              not any("Didn't hear anything" in t for t in toasts(app)), toasts(app))
        check("a real short question still clears the status",
              [e for e in app.events if e.get("type") == "status"][-1:] == [{"type": "status", "text": ""}],
              app.events)
        app.events.clear()
        app._transcribe([], True, "Yeti", 1.0)          # held 1 s, no audio at all
        check("long press with no audio: the no-words toast", any("Didn't hear anything" in t for t in toasts(app)),
              toasts(app))
        app.events.clear()
        app._transcribe([np.zeros(16000 // 4, np.float32)], True, "Yeti", 0.5)   # held, but only silence
        check("long press with only silence: the no-words toast",
              any("Didn't hear anything" in t for t in toasts(app)), toasts(app))
        app.events.clear()
        app._transcribe([], True, "Yeti", 0.1)          # a short tap
        check("short tap: no toast", toasts(app) == [], toasts(app))
    run_safely("short speech scenario", s_short_speech)

    # ======================================================== mic list
    def s_mic_list():
        ns, _, _ = new_ns()
        apis = [{"name": "MME"}, {"name": "Windows DirectSound"}]

        def dev(name, api=0):
            return {"name": name, "max_input_channels": 1, "hostapi": api}
        cut = "Microphone (Yeti Stereo Microph"
        names = ns["mic_list"]([dev(cut), dev("Microphone (Yeti Stereo Microphone)", 1)], apis)
        check("mic list: an MME name cut to 31 characters is dropped when the full name is there",
              len(cut) == 31 and names == ["Microphone (Yeti Stereo Microphone)"], names)
        names = ns["mic_list"]([dev("Headset"), dev("Headset Microphone", 1)], apis)
        check("mic list: a short name that happens to start another name is kept",
              names == ["Headset", "Headset Microphone"], names)
    run_safely("mic list scenario", s_mic_list)

    # ======================================================== tooltips and README
    def s_tooltips():
        hard = [m.group(0)[:70] for m in re.finditer(r'<[^>]*\btitle="[^"]*\bF(?:4|6|7|8|10|11)\b[^"]*"[^>]*>', HTML)
                if "data-tk=" not in m.group(0)]
        check("button tooltips: no key typed in by hand (they follow your settings)", not hard, hard)
        check("applyState fills the keys in every data-tk tooltip",
              re.search(r'querySelectorAll\("\[data-tk\]"\)', HTML) is not None)
        for el, k in (("overlayBtn", "overlay"), ("cam", "shot"), ("readBtn", "read"), ("whereBtn", "where")):
            tag = re.search(r'<button id="%s"[^>]*>' % el, HTML).group(0)
            check(f"the {el} tooltip uses the live {k} key", f'data-tk="{k}"' in tag, tag)
        mic = re.search(r"- `mic_device`:.*?(?=\n- `)", README, re.S).group(0)
        check("README: a mic that is not found also shows a message in the window",
              re.search(r"not found[^.]*\bwindow\b", mic) is not None, mic)
    run_safely("tooltips scenario", s_tooltips)

    # ======================================================== same game picked again while answering
    def s_same_game_again():
        ns, app, _ = new_ns()
        disk = {}

        def fresh_store(name):    # like the real GameStore: a NEW object on every call, same history on disk
            g = FakeGame(name)
            g._h = disk.setdefault(name, [])
            return g
        ns["GameStore"] = fresh_store
        app.overlay = Overlay()
        app.game = fresh_store("Same")

        class Brain:
            def __init__(self, cfg):
                pass

            async def ask(self, req):
                yield {"type": "token", "text": "Same 1\nSame 2"}
                app.set_game("Same", "same.exe")      # the watcher finds the same game's exe while answering
        ns["brains"].BRAINS["fake"] = Brain
        asyncio.run(app.ask("how do I open the door"))
        FakeThreading.run_all()
        check("same game picked again while answering: the answer becomes the latest answer",
              bool(app.cur) and app.cur["steps"][0]["text"] == "Same 1", app.cur)
        check("same game picked again while answering: the overlay shows the answer",
              app.overlay.shown == [["Same 1", "Same 2"]], app.overlay.shown)
        check("same game picked again while answering: step 1 is read aloud",
              app.speaker.said == ["Same 1."], app.speaker.said)
    run_safely("same game picked again scenario", s_same_game_again)

    # ======================================================== window: game switch / new chat while answering
    def s_switch_before_first_token():
        ns, app, _ = new_ns()
        old = GAMES["OldGame2"] = FakeGame("OldGame2")
        GAMES["NewGame2"] = FakeGame("NewGame2", [{"role": "user", "content": "q"}, answer("New 1", "New 2")])
        app.game = old

        class Brain:
            def __init__(self, cfg):
                pass

            async def ask(self, req):
                app.set_game("NewGame2")             # switched before the first word came in
                yield {"type": "token", "text": "Old answer 1\nOld answer 2"}
        ns["brains"].BRAINS["fake"] = Brain
        asyncio.run(app.ask("how do I open the gate"))
        FakeThreading.run_all()
        drawn = [e for e in app.events if e.get("type") in ("token", "done", "reset")]
        check("game switched before the first word: the old answer is not drawn into the new game's chat",
              drawn == [], drawn)
        hist = [e for e in app.events if e.get("type") == "history"]
        check("game switched while answering: after the answer the window is redrawn with the new game's chat",
              len(hist) == 2 and [m["content"] for m in hist[-1]["items"]] == ["q", "New 1\nNew 2"], hist)
        check("game switched while answering: the old game keeps its answer",
              any(m.get("role") == "assistant" and "Old answer 2" in m["content"] for m in old.history()),
              old.history())
    run_safely("game switch before the first word scenario", s_switch_before_first_token)

    def s_new_chat_while_answering():
        ns, app, _ = new_ns()
        app.overlay = Overlay()
        g = GAMES["ChatGame"] = FakeGame("ChatGame", [{"role": "user", "content": "old q"}, answer("Older")])
        app.game = g

        class Brain:
            def __init__(self, cfg):
                pass

            async def ask(self, req):
                yield {"type": "token", "text": "Part 1"}
                g._h.clear()                          # New chat (the clear_chat route): saved chat moved away
                app.forget_answer()
                app.emit({"type": "history", "items": []})
                yield {"type": "token", "text": "\nPart 2"}
        ns["brains"].BRAINS["fake"] = Brain
        asyncio.run(app.ask("how do I open the gate"))
        FakeThreading.run_all()
        cleared = max(i for i, e in enumerate(app.events) if e.get("type") == "history" and e["items"] == [])
        after = [e for e in app.events[cleared:] if e.get("type") in ("token", "done", "reset")]
        check("new chat while answering: the rest of the answer is not drawn as a live answer", after == [], after)
        hist = [e for e in app.events if e.get("type") == "history"]
        check("new chat while answering: after the answer the window is redrawn from the saved chat",
              [m["content"] for m in hist[-1]["items"]] == ["Part 1\nPart 2"], hist[-1])
        check("new chat while answering: overlay and voice use the same answer the window shows",
              app.overlay.shown[-1:] == [["Part 1", "Part 2"]] and app.speaker.said == ["Part 1."],
              (app.overlay.shown, app.speaker.said))
        check("new chat while answering: the status line is cleared",
              [e for e in app.events if e.get("type") == "status"][-1:] == [{"type": "status", "text": ""}],
              [e for e in app.events if e.get("type") == "status"])
    run_safely("new chat while answering scenario", s_new_chat_while_answering)

    def s_window_history_resets_live():
        case = re.search(r'case "history":[^\n]*', HTML).group(0)
        check("window: a redrawn chat forgets the answer being written (live and liveText reset)",
              "live = null" in case and 'liveText = ""' in case, case)
    run_safely("window history reset scenario", s_window_history_resets_live)

    # ======================================================== messages name the keys you set
    def s_message_keys():
        ns, app, _ = new_ns()
        ns["CFG"].update(hotkey_where="f5", hotkey_screenshot="f12", hotkey_read="f9")
        ns["routes"] = types.SimpleNamespace(post=lambda path: (lambda f: f))
        ns["web"] = types.SimpleNamespace(json_response=lambda x: x)
        ns["APP"] = app
        exec(compile(ast.fix_missing_locations(ast.Module(top_nodes("api_whatsleft"), [])), "guide.py", "exec"), ns)
        app.game = FakeGame("Keys")
        asyncio.run(ns["api_whatsleft"](None))
        check("no map yet: the message names the where key and the screenshot key you set",
              any("F5 (or F12)" in t for t in toasts(app)), toasts(app))
        check("read aloud status: the stop key is the read key you set, not a typed-in F8",
              "F8 again to stop" not in GSRC and re.search(
                  r'Reading aloud\.\.\. \(\{CFG\[.hotkey_read.\]\.upper\(\)\} again to stop\)', GSRC) is not None)
        msgs = [m.replace("{want}", "...") for m in re.findall(r'"text": f"(Mic \'\{want\}\'[^"]*)"', GSRC)]
        mic = re.search(r"- `mic_device`:.*?(?=\n- `)", README, re.S).group(0)
        mic = re.sub(r"\s+", " ", mic)
        check("README: the mic messages are the same text the window shows",
              len(msgs) == 2 and all(m in mic for m in msgs), (msgs, mic))
    run_safely("message keys scenario", s_message_keys)
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print()
print("RESULT: " + ("ALL PASS" if not fails else f"FAIL {len(fails)}: {fails}"))
sys.exit(1 if fails else 0)
