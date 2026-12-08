"""Mic picker and speech checks: the chosen microphone is found by name (MME first, then DirectSound), the mic
list has no duplicates, speech-to-text never leaves "Listening..." / "Transcribing..." on screen, and every
read-aloud path shows an error in the window instead of failing silently.
guide.py is never imported (that would start the app): functions are taken out with ast, other checks read the
source. No sound is played or recorded, no temp folders are needed.
Run: python tests/test_mic_and_steps.py   (exit 0 = all PASS)"""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GSRC = (ROOT / "guide.py").read_text(encoding="utf-8")
TREE = ast.parse(GSRC)
HTML = (ROOT / "web" / "index.html").read_text(encoding="utf-8")

fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  ({info})" if info else ""))
    if not ok:
        fails.append(name)


def guide_func(name):
    """One plain top-level function from guide.py, without importing guide.py."""
    node = next((n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name), None)
    if node is None:
        return None
    ns = {"re": re}
    exec(compile(ast.Module([node], []), "guide.py", "exec"), ns)
    return ns[name]


def app_method(name):
    cls = next(n for n in TREE.body if isinstance(n, ast.ClassDef) and n.name == "App")
    return next((n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name), None)


def is_status_clear(node):
    """self.emit({"type": "status", "text": ""})"""
    if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "attr", "") == "emit" and node.value.args
            and isinstance(node.value.args[0], ast.Dict)):
        return False
    d = {k.value: v.value for k, v in zip(node.value.args[0].keys, node.value.args[0].values)
         if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)}
    return d.get("type") == "status" and d.get("text") == ""


def emits_toast(node):
    return any(isinstance(c, ast.Dict) and any(isinstance(k, ast.Constant) and k.value == "type"
                                               and isinstance(v, ast.Constant) and v.value == "toast"
                                               for k, v in zip(c.keys, c.values))
               for c in ast.walk(node))


# Devices as sounddevice.query_devices() gives them on a typical Windows PC (shortened).
HOSTAPIS = [{"name": "MME"}, {"name": "Windows DirectSound"}, {"name": "Windows WASAPI"}, {"name": "Windows WDM-KS"}]
DEVICES = [
    {"name": "Microsoft Sound Mapper - Input", "max_input_channels": 2, "hostapi": 0},   # 0
    {"name": "Microfoon (HyperX Cloud Alpha W", "max_input_channels": 1, "hostapi": 0},  # 1
    {"name": "Microphone (Yeti Stereo Microph", "max_input_channels": 2, "hostapi": 0},  # 2
    {"name": "Speakers (Yeti Stereo Microphone)", "max_input_channels": 0, "hostapi": 0},  # 3 output only
    {"name": "Primary Sound Capture Driver", "max_input_channels": 2, "hostapi": 1},     # 4
    {"name": "Microfoon (HyperX Cloud Alpha Wireless)", "max_input_channels": 1, "hostapi": 1},  # 5
    {"name": "Microphone (Yeti Stereo Microphone)", "max_input_channels": 2, "hostapi": 1},  # 6
    {"name": "Microphone (Yeti Stereo Microphone)", "max_input_channels": 2, "hostapi": 2},  # 7 WASAPI
    {"name": "Microphone (Razer Kiyo X)", "max_input_channels": 1, "hostapi": 2},  # 8 WASAPI only
]

# ------------------------------------------------------------ pick_mic
pick_mic = guide_func("pick_mic")
check("guide.py has a top-level pick_mic()", pick_mic is not None)
if pick_mic:
    check("short name, any case -> the MME device", pick_mic(DEVICES, HOSTAPIS, "yeti STEREO") == 2)
    check("full name (longer than MME's 31 chars) -> DirectSound", pick_mic(DEVICES, HOSTAPIS,
                                                                            "Microphone (Yeti Stereo Microphone)") == 6)
    check("output-only device is skipped", pick_mic(DEVICES, HOSTAPIS, "Speakers") is None)
    check("only on WASAPI -> still found", pick_mic(DEVICES, HOSTAPIS, "kiyo") == 8)
    check("empty want -> None (Windows default)", pick_mic(DEVICES, HOSTAPIS, "") is None)
    check("blank want -> None", pick_mic(DEVICES, HOSTAPIS, "   ") is None)
    check("no match -> None", pick_mic(DEVICES, HOSTAPIS, "Blue Snowball") is None)

# ------------------------------------------------------------ mic list for the picker
mic_list = guide_func("mic_list")
check("guide.py has a top-level mic_list()", mic_list is not None)
if mic_list:
    got = mic_list(DEVICES, HOSTAPIS)
    check("mic list: one entry per mic, full names, no mappers, no WASAPI-only extras",
          got == ["Microfoon (HyperX Cloud Alpha Wireless)", "Microphone (Yeti Stereo Microphone)"], got)

# ------------------------------------------------------------ config + state + settings route
defaults = next(ast.literal_eval(n.value) for n in TREE.body if isinstance(n, ast.Assign)
                and any(getattr(t, "id", "") == "DEFAULTS" for t in n.targets))
check('DEFAULTS has "mic_device": ""', defaults.get("mic_device") == "")
state = app_method("state")
state_keys = {k.value for n in ast.walk(state) if isinstance(n, ast.Dict) for k in n.keys
              if isinstance(k, ast.Constant)}
check("state() sends mics and mic_device", {"mics", "mic_device"} <= state_keys)
check("/api/set saves mic_device", re.search(r'save_settings\(mic_device=', GSRC) is not None)
check("mic_start opens the stream with device=", re.search(r"InputStream\(device=", GSRC) is not None)
check("mic_start uses pick_mic", "pick_mic(" in ast.get_source_segment(GSRC, app_method("mic_start")))

# ------------------------------------------------------------ _transcribe never leaves a status hanging
tr = app_method("_transcribe")
bad = []
for block_owner in ast.walk(tr):
    for field in ("body", "orelse", "finalbody"):
        block = getattr(block_owner, field, None)
        if not isinstance(block, list):
            continue
        for i, st in enumerate(block):
            if isinstance(st, ast.Return) and not any(is_status_clear(s) for s in block[:i]):
                bad.append(f"return at line {st.lineno}")
for h in (n for n in ast.walk(tr) if isinstance(n, ast.ExceptHandler)):
    if not any(is_status_clear(s) for s in h.body):
        bad.append(f"except at line {h.lineno}")
check("every return / except in _transcribe clears the status first", not bad, ", ".join(bad))
trsrc = ast.get_source_segment(GSRC, tr)
check("_transcribe logs 'Mic: <name> peak <x.xxxx> <secs>s'", re.search(r'log\(f"Mic: \{[^}]+\} peak \{[^}]+:\.4f\}', trsrc)
      is not None)
check("no words -> toast \"Didn't hear anything - check your mic (<name>, level <0.000>)\"",
      re.search(r"Didn't hear anything - check your mic \(\{[^}]+\}, level \{[^}]+:\.3f\}\)", trsrc) is not None)

# ------------------------------------------------------------ read-aloud errors reach the window
speak_text = app_method("speak_text")
check("App.speak_text exists", speak_text is not None)
if speak_text:
    hs = [h for h in ast.walk(speak_text) if isinstance(h, ast.ExceptHandler)]
    check("App.speak_text except emits a toast", hs and all(emits_toast(h) for h in hs))
    check("toast text is 'Read aloud failed: <reason>'", 'Read aloud failed: {' in ast.get_source_segment(GSRC, speak_text))
check("App.say speaks through speak_text", "self.speak_text(" in ast.get_source_segment(GSRC, app_method("say")))
raw = [n.lineno for n in ast.walk(TREE) if isinstance(n, ast.Attribute) and n.attr == "say"
       and isinstance(n.value, ast.Attribute) and n.value.attr == "speaker"]
inside = set(range(speak_text.lineno, speak_text.end_lineno + 1)) if speak_text else set()
check("speaker.say is only called inside speak_text (no unguarded callers)",
      [ln for ln in raw if ln not in inside] == [], [ln for ln in raw if ln not in inside])

# ------------------------------------------------------------ only the shown step is read
check("no early read while streaming (it could differ from step 1)", "first_step_re" not in GSRC)
apiset = next(n for n in TREE.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "api_set")
ssrc = ast.get_source_segment(GSRC, apiset)
m = re.search(r'if "speak" in d:(.*?)\n    if ', ssrc, re.S)
check("turning Read aloud on reads the shown step, off stops it",
      m is not None and "say_shown_step()" in m.group(1) and "speaker.stop()" in m.group(1), m and m.group(1))
check("App.step reads the shown step", "say_shown_step()" in ast.get_source_segment(GSRC, app_method("step")))

# ------------------------------------------------------------ window
check("window has a mic picker with a Windows default option",
      re.search(r'<select id="micSel">\s*<option value="">Windows default</option>', HTML) is not None)
check("mic picker posts mic_device", re.search(r'post\("/api/set", \{mic_device:', HTML) is not None)
check("applyState clears Listening when recording stops", re.search(r"else if \(wasRec\) setStatus\(\"\"\)", HTML)
      is not None)
check("help text no longer says F7 always speaks", "always speaks" not in HTML)

print("RESULT: " + ("ALL PASS" if not fails else f"{len(fails)} FAIL"))
sys.exit(1 if fails else 0)
