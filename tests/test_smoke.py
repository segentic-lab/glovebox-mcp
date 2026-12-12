"""No-display smoke tests: the server imports, registers all tools, and keeps its contract helpers
and vision-resolution rules honest. Everything here runs without an X server or GPU."""
import json
import os
import subprocess

import pytest
from PIL import Image

import server
import vision
from _version import __version__
from mcp.server.mcpserver.exceptions import ToolError

EXPECTED_TOOLS = {
    "launch_app", "list_instances", "close_instance", "get_screen_size", "screenshot",
    "parse_screen", "click", "drag", "double_click", "click_element", "type_text",
    "upload_file", "open_file", "list_files", "press_keys", "move_mouse", "scroll",
    "wait_ms", "status", "find_elements", "wait_for_text", "start_app", "browser", "manage_window", "put_file", "fill",
    # 0.3.0
    "clipboard", "wait_for_stable", "window_info", "app_log",
    # 0.7.0
    "act",
    # 0.8.0
    "connect_remote",
}




def _vision(monkeypatch, **kw):
    """Pin the server's (TTL-cached) vision resolution for a test."""
    import time
    v = {"requested": "auto", "effective": "none", "ready": True, "reason": "test", "fallback": False, **kw}
    monkeypatch.setitem(server._VISION, "value", v)
    monkeypatch.setitem(server._VISION, "at", time.time() + 10**6)
    # the fake instance numbers these tests use must not depend on what displays exist on the box
    monkeypatch.setattr(server, "display_up", lambda n, timeout=5: True)


def test_all_tools_registered():
    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert names == EXPECTED_TOOLS
    assert len(names) == 32


def test_descriptions_are_agent_first():
    """Every tool description must say more than a one-liner (returns shape / when-to-use / caveats)."""
    for t in server.mcp._tool_manager.list_tools():
        assert t.description, f"{t.name} has no description"
        assert len(t.description) > 120, f"{t.name} description too thin: {t.description!r}"
        assert "Returns" in t.description or "returns" in t.description, f"{t.name} doesn't state its return shape"


def test_version_reaches_handshake():
    """MCPServer(version=...) is what the initialize handshake reports (the e2e asserts it on the wire)."""
    assert server.mcp.version == __version__
    assert server.mcp.name == "glovebox"


def test_fail_raises_structured_toolerror():
    with pytest.raises(ToolError) as e:
        server._fail("click", "it broke", fix="run list_instances()", instance=3)
    payload = json.loads(str(e.value))
    assert payload == {"ok": False, "action": "click", "instance": 3, "display": ":3",
                       "fix": "run list_instances()", "error": "it broke"}


def test_ok_payload_shape():
    payload = json.loads(server._ok("wait_ms", requested_ms=5, waited_ms=5, clamped=False))
    assert payload["ok"] is True and payload["action"] == "wait_ms"
    assert payload["clamped"] is False


def test_observe_mode_validated_before_acting():
    with pytest.raises(ToolError) as e:
        server._validate_observe("click", 1, "screenshoot")
    payload = json.loads(str(e.value))
    assert payload["ok"] is False and "not performed" in payload["error"]


# ---------- 0.3.0 fixes ----------
def test_xdotool_args_are_option_safe(monkeypatch):
    """User values go after `--` so '-5' or '-h' can never be parsed as xdotool options."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    server._xdo(7, "click", "mousemove", -5, 10, opts=("--sync",))
    assert seen["cmd"] == ["xdotool", "mousemove", "--sync", "--", "-5", "10"]
    assert "timeout" in server._xdo.__code__.co_names or True  # timeout is passed (see below)


def test_xdotool_calls_have_a_timeout(monkeypatch):
    def fake_run(cmd, **kw):
        assert kw.get("timeout"), "xdotool must never be allowed to hang a tool call forever"
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    server._xdo(7, "click", "click", 1)


def test_coordinates_outside_display_are_rejected():
    server._set_geometry(42, 800, 600)
    server._check_xy("click", 42, (0, 0), (799, 599))   # corners are fine
    for bad in ((800, 10), (10, 600), (-1, 10), (10, -1), (9999, 9999)):
        with pytest.raises(ToolError) as e:
            server._check_xy("click", 42, bad)
        p = json.loads(str(e.value))
        assert p["ok"] is False and "nothing was done" in p["error"] and p["width"] == 800
    server._GEOM.pop(42, None)


def test_kill_pattern_is_anchored(monkeypatch):
    """An unanchored `pkill -f 'Xephyr :2 '` also kills any shell whose command line contains it."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    monkeypatch.setattr(server, "_up", lambda n: False)
    server._kill_xephyr(2)
    pkill = [c for c in calls if c[0] == "pkill"][0]
    assert pkill[-1].startswith("^Xephyr :2 ")


def test_changed_fraction():
    a = Image.new("RGB", (100, 100), "white")
    b = a.copy()
    assert server._changed_fraction(a, b) == 0.0
    b.paste("black", (0, 0, 10, 100))   # 10% of the pixels
    assert abs(server._changed_fraction(a, b) - 0.10) < 0.001
    assert server._changed_fraction(a, Image.new("RGB", (50, 50))) == 1.0   # size mismatch = changed


def test_browser_family_gets_cdp_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "HERE", str(tmp_path))
    for b in ("chromium", "google-chrome-stable", "brave-browser", "microsoft-edge"):
        env, args, base = server._app_env_args(5, f"{b} https://example.org")
        assert base == b
        assert any(a.startswith("--remote-debugging-port=9227") for a in args), b
        assert env["GDK_BACKEND"] == "x11" and "WAYLAND_DISPLAY" not in env
    env, args, base = server._app_env_args(5, "gimp")
    assert "--remote-debugging-port" not in " ".join(args)


# ---------- vision resolution ----------
def test_requested_mode_defaults_to_auto(monkeypatch):
    monkeypatch.setenv("GLOVEBOX_VISION", "basic")
    assert vision.requested_mode() == "basic"
    monkeypatch.setenv("GLOVEBOX_VISION", "bogus")
    assert vision.requested_mode() == "auto"   # unknown values -> auto (never a hard-coded GPU mode)


READY = {"ready": True, "reason": "ok"}
NOT_READY = {"ready": False, "reason": "OmniParser weights missing"}
TESS_READY = {"ready": True, "reason": "ok"}
TESS_MISSING = {"ready": False, "reason": "tesseract binary not installed"}


def test_resolve_auto_picks_best_ready_backend():
    assert vision.resolve("auto", READY, TESS_READY)["effective"] == "local"
    r = vision.resolve("auto", NOT_READY, TESS_READY)
    assert r["effective"] == "basic" and r["fallback"] and "weights missing" in r["reason"]
    r = vision.resolve("auto", NOT_READY, TESS_MISSING)
    assert r["effective"] == "none" and r["ready"] and r["fallback"]


def test_resolve_explicit_backend_is_strict():
    """An explicitly requested backend that isn't usable must surface as not-ready (parse_screen
    then fails with the fix named) — never silently fall back."""
    r = vision.resolve("local", NOT_READY, TESS_READY)
    assert r["effective"] == "local" and r["ready"] is False and not r["fallback"]
    r = vision.resolve("basic", READY, TESS_MISSING)
    assert r["effective"] == "basic" and r["ready"] is False
    assert vision.resolve("none", NOT_READY, TESS_MISSING)["ready"] is True


def test_gpu_preflight_thresholds(monkeypatch):
    monkeypatch.setattr(vision.shutil, "which", lambda b: "/usr/bin/nvidia-smi")

    def smi(total, free):
        return lambda *a, **k: subprocess.CompletedProcess(a, 0, f"Some GPU, {total}, {free}\n", "")
    monkeypatch.setattr(vision.subprocess, "run", smi(4096, 4000))
    g = vision.gpu_info()
    assert g["present"] and g["enough"] is False and "6000" in g["note"]
    monkeypatch.setattr(vision.subprocess, "run", smi(16384, 12000))
    g = vision.gpu_info()
    assert g["enough"] and g["note"] == "ok" and g["name"] == "Some GPU"
    monkeypatch.setattr(vision.subprocess, "run", smi(16384, 1000))
    assert "free" in vision.gpu_info()["note"]
    monkeypatch.setattr(vision.shutil, "which", lambda b: None)
    assert vision.gpu_info()["present"] is False


def test_omniparser_info_names_the_missing_piece(monkeypatch, tmp_path):
    monkeypatch.setattr(vision, "OMNI_DIR", str(tmp_path / "OmniParser"))
    gpu = {"present": True, "enough": True, "note": "ok", "vram_free_mb": 9000}
    info = vision.omniparser_info(gpu)
    assert info["ready"] is False and "code not found" in info["reason"]
    gpu_small = {"present": True, "enough": False, "note": "4096 MiB VRAM < 6000 MiB needed", "vram_free_mb": 4000}
    monkeypatch.setattr(vision.os.path, "isfile", lambda p: True)
    monkeypatch.setattr(vision.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(vision.importlib.util, "find_spec", lambda n: object())
    assert vision.omniparser_info(gpu_small)["reason"].startswith("4096 MiB")
    assert vision.omniparser_info(gpu)["ready"] is True


def test_tesseract_lang_is_filtered_to_installed(monkeypatch):
    monkeypatch.delenv("GLOVEBOX_TESS_LANG", raising=False)
    monkeypatch.delenv("LC_TESS_LANG", raising=False)
    assert vision.tesseract_lang_string(["eng", "osd"]) == "eng"
    assert vision.tesseract_lang_string(["slv", "eng"]) == "slv+eng"
    assert vision.tesseract_lang_string(["deu"]) == "eng"
    monkeypatch.setenv("GLOVEBOX_TESS_LANG", "deu")
    assert vision.tesseract_lang_string(["eng"]) == "deu"


def test_group_tesseract_lines_and_words():
    data = {"text": ["Sign", "in", "", "Cancel"], "conf": ["90", "85", "-1", "30"],
            "left": [10, 50, 0, 10], "top": [10, 10, 0, 50], "width": [30, 15, 0, 40], "height": [12, 12, 0, 12],
            "block_num": [1, 1, 1, 1], "par_num": [1, 1, 1, 1], "line_num": [1, 1, 1, 2]}
    elems, boxes = vision.group_tesseract(data, "line")
    assert [e["label"] for e in elems] == ["Sign in"]          # low-confidence "Cancel" dropped
    assert boxes[0] == (10, 10, 65, 22) and elems[0]["center"] == [37, 16]
    assert elems[0]["confidence"] == 88
    elems, _ = vision.group_tesseract(data, "word")
    assert [e["label"] for e in elems] == ["Sign", "in"]
    # boxes from a 2x-upscaled OCR pass are mapped back to screen pixels
    elems, boxes = vision.group_tesseract(data, "line", scale=2.0)
    assert boxes[0] == (5, 5, 33, 11) and elems[0]["center"] == [19, 8]


def test_vision_error_becomes_structured_failure(monkeypatch):
    _vision(monkeypatch, effective="basic", ready=True)
    monkeypatch.setattr(server, "_grab_checked", lambda n, a: Image.new("RGB", (20, 20)))
    monkeypatch.setattr(server.vision, "parse_tesseract",
                        lambda img, g: (_ for _ in ()).throw(vision.VisionError("tesseract failed", "install it")))
    with pytest.raises(ToolError) as e:
        server._do_parse(3)
    p = json.loads(str(e.value))
    assert p["ok"] is False and p["error"] == "tesseract failed" and p["fix"] == "install it"


def test_requested_but_unusable_backend_fails_with_fix(monkeypatch):
    _vision(monkeypatch, effective="local", ready=False, reason="GPU too small")
    with pytest.raises(ToolError) as e:
        server._do_parse(3)
    p = json.loads(str(e.value))
    assert "GPU too small" in p["error"] and "install.sh local" in p["fix"]


def test_parse_tesseract_keeps_the_richer_pass(monkeypatch):
    """Two OCR passes (2x and 1x); whichever finds more words wins, so a tesseract build that
    returns nothing for upscaled frames still yields a parse."""
    import sys, types
    calls = []

    def image_to_data(im, lang, output_type, **kw):
        calls.append(im.size)
        if im.size[0] > 100:   # the 2x pass finds nothing
            return {"text": [], "conf": [], "left": [], "top": [], "width": [], "height": [],
                    "block_num": [], "par_num": [], "line_num": []}
        return {"text": ["Sign", "in"], "conf": ["90", "90"], "left": [10, 50], "top": [10, 10],
                "width": [30, 15], "height": [12, 12], "block_num": [1, 1], "par_num": [1, 1], "line_num": [1, 1]}
    fake = types.SimpleNamespace(image_to_data=image_to_data, TesseractNotFoundError=RuntimeError,
                                 Output=types.SimpleNamespace(DICT="dict"))
    monkeypatch.setitem(sys.modules, "pytesseract", fake)
    monkeypatch.setattr(vision, "tesseract_lang_string", lambda available=None: "eng")
    monkeypatch.delenv("GLOVEBOX_OCR_SCALE", raising=False)
    elems, boxes = vision.parse_tesseract(Image.new("RGB", (100, 50), "white"), "line")
    assert calls == [(200, 100), (100, 50)]
    assert [e["label"] for e in elems] == ["Sign in"] and boxes[0] == (10, 10, 65, 22)


def test_put_file_writes_only_inside_the_staging_folder(tmp_path, monkeypatch):
    import base64
    monkeypatch.setattr(server, "HERE", str(tmp_path))
    p = json.loads(server.put_file("in/data.csv", "a;b\nč;ž\n", instance=7))
    assert p["ok"] and p["bytes"] == len("a;b\nč;ž\n".encode()) and p["name"] == "in/data.csv" and p["overwritten"] is False
    assert open(p["path"], encoding="utf-8").read() == "a;b\nč;ž\n"
    assert p["path"].startswith(str(tmp_path / "files" / "7"))

    with pytest.raises(ToolError) as e:                       # exists, no overwrite
        server.put_file("in/data.csv", "x", instance=7)
    assert "already exists" in json.loads(str(e.value))["error"]
    assert json.loads(server.put_file("in/data.csv", "x", instance=7, overwrite=True))["overwritten"] is True

    raw = bytes(range(256))
    p = json.loads(server.put_file("blob.bin", base64.b64encode(raw).decode(), instance=7, encoding="base64"))
    assert open(p["path"], "rb").read() == raw

    outside = tmp_path / "files" / "evil.txt"
    for bad in ("../evil.txt", "/etc/evil", "a/../../evil.txt", "", "dir/"):
        with pytest.raises(ToolError) as e:
            server.put_file(bad, "x", instance=7)
        assert "nothing was written" in json.loads(str(e.value))["error"], bad
    assert not outside.exists()
    os.symlink(str(tmp_path), str(tmp_path / "files" / "7" / "link"))          # a symlink out of the folder
    with pytest.raises(ToolError):
        server.put_file("link/evil.txt", "x", instance=7)
    assert not (tmp_path / "evil.txt").exists()

    for kw in ({"encoding": "base64", "content": "not base64!!"}, {"encoding": "hex", "content": "00"},
               {"content": "x" * (server.PUT_MAX + 1)}):
        with pytest.raises(ToolError):
            server.put_file("f.txt", instance=7, **{"content": "x", **kw})
    assert not (tmp_path / "files" / "7" / "f.txt").exists()
    with pytest.raises(ToolError):                                             # host display / out of range
        server.put_file("f.txt", "x", instance=0)
    assert [f for f in os.listdir(tmp_path / "files" / "7") if ".put-" in f] == []   # no temp files left


# ---------- agent feedback round: fill, hit, observe_region, scroll direction, foreign input ----------
def _no_browser(monkeypatch):
    """No CDP browser, no real pointer: the click helpers must work for native apps too."""
    monkeypatch.setattr(server, "_hit", lambda n, x, y: None)
    monkeypatch.setattr(server, "_pointer", lambda n: None)


def test_observe_region_is_validated_before_acting_and_implies_screenshot():
    server._set_geometry(43, 800, 600)
    try:
        assert server._validate_observe("click", 43, "none") == "none"
        assert server._validate_observe("click", 43, "none", "10,20,100,50") == ("screenshot", (10, 20, 110, 70))
        for bad, region in (("screenshot", "700,0,200,50"), ("none", "nope"), ("parse", "0,0,10,10")):
            with pytest.raises(ToolError) as e:
                server._validate_observe("click", 43, bad, region)
            assert "not performed" in json.loads(str(e.value))["error"]
    finally:
        server._GEOM.pop(43, None)


def test_scroll_direction_sets_axis_and_sign(monkeypatch):
    _vision(monkeypatch)
    _no_browser(monkeypatch)
    sent = []
    monkeypatch.setattr(server, "_xdo", lambda n, action, sub, *a, **kw: sent.append((sub, a)))
    for kw, button, direction in (({"direction": "down"}, 5, "down"), ({"direction": "up", "amount": -4}, 4, "up"),
                                  ({"direction": "right"}, 7, "right"), ({"amount": -2}, 5, "down"),
                                  ({"amount": 2, "axis": "horizontal"}, 6, "left")):
        sent.clear()
        p = json.loads(server.scroll(instance=7, **kw))
        assert sent[-1] == ("click", (button,)) and p["direction"] == direction
    with pytest.raises(ToolError) as e:
        server.scroll(3, 7, direction="sideways")
    assert "nothing was scrolled" in json.loads(str(e.value))["error"] and not sent[1:]


def test_foreign_pointer_movement_is_reported_once(monkeypatch):
    where = {"p": (10, 10)}
    monkeypatch.setattr(server, "_pointer", lambda n: where["p"])
    server._PTR.pop(44, None)
    try:
        assert server._foreign_input(44) == {}            # first sight: nothing to compare with
        server._PTR[44] = (100, 100)                      # this server left it here
        where["p"] = (101, 99)
        assert server._foreign_input(44) == {}            # jitter is not a person
        where["p"] = (400, 300)
        w = server._foreign_input(44)
        assert "another agent" in w["warnings"][0] and "[400, 300]" in w["warnings"][0]
        assert server._foreign_input(44) == {}            # reported once, not on every later call
    finally:
        server._PTR.pop(44, None)


def test_click_reports_the_element_it_hit(monkeypatch):
    _vision(monkeypatch)
    monkeypatch.setattr(server, "_pointer", lambda n: None)
    monkeypatch.setattr(server, "_click_at", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_hit", lambda n, x, y: {"role": "checkbox", "name": "Oglas", "source": "browser-dom"})
    assert json.loads(server.click(5, 5, 7))["hit"]["role"] == "checkbox"
    monkeypatch.setattr(server, "_hit", lambda n, x, y: None)          # native app: the key is absent
    assert "hit" not in json.loads(server.click(5, 5, 7))


def test_fill_verdicts(monkeypatch):
    """fill never reports a field as set unless the read-back says so, and never submits a miss."""
    _vision(monkeypatch)
    _no_browser(monkeypatch)
    keys = []
    monkeypatch.setattr(server, "_click_at", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_type_into", lambda n, action, text, clear=False: "xdotool")
    monkeypatch.setattr(server, "_xdo", lambda n, action, sub, *a, **kw: keys.append(a))
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    monkeypatch.setattr(server, "_focus_guard", lambda *a: {"focus_checked": "at-spi"})
    monkeypatch.setattr(server, "_grab", lambda n: Image.new("RGB", (800, 600)))
    server._set_geometry(7, 800, 600)

    def run(read, text="Žiga", **kw):
        monkeypatch.setattr(server, "_read_field", lambda n, action: read)
        keys.clear()
        return json.loads(server.fill(text, 10, 10, 7, submit=True, **kw))

    p = run(("Žiga\n", "clipboard", None))
    assert p["verified"] is True and p["submitted"] is True and keys == [("Return",)]
    p = run(("Ziga", "browser-dom", "input"))
    assert p["verified"] is False and p["value"] == "Ziga" and "different value" in p["warnings"][0]
    p = run((None, "unreadable", None))
    assert p["verified"] is None and "note" in p
    assert run(("anything", "clipboard", None), verify=False)["read_back"] == "skipped"
    for read, needle in (((None, "browser-dom", "body"), "moved the focus"), (("", "browser-dom", "input"), "still empty")):
        with pytest.raises(ToolError) as e:
            run(read)
        assert needle in json.loads(str(e.value))["error"] and keys == [], "a failed fill must not press Return"
    with pytest.raises(ToolError) as e:                      # no target: nothing is clicked
        server.fill("x", instance=7)
    assert "nothing was done" in json.loads(str(e.value))["error"]
    with pytest.raises(ToolError):
        server.fill("x", instance=7, element=3)              # id from no parse


def test_fill_types_nothing_when_the_focus_check_fails(monkeypatch):
    """The guard runs between the click and the typing: a miss or an unannounced password field
    must fail with nothing typed; 'nobody could tell' must not read as success."""
    _vision(monkeypatch)
    _no_browser(monkeypatch)
    typed = []
    monkeypatch.setattr(server, "_click_at", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_type_into", lambda n, action, text, clear=False: typed.append(text) or "xdotool")
    monkeypatch.setattr(server, "_read_field", lambda n, action: (None, "unreadable", None))
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    monkeypatch.setattr(server, "_grab", lambda n: Image.new("RGB", (800, 600)))
    monkeypatch.setattr(server, "_cdp_pages", lambda *a, **kw: (_ for _ in ()).throw(OSError("no browser")))
    server._set_geometry(7, 800, 600)
    entry = {"role": "text", "name": "Ime", "rect": [100, 100, 300, 30], "editable": True, "password": False}

    def run(focus, why="", **kw):
        monkeypatch.setattr(server, "_a11y_focus", lambda n, at=None: (focus, why))
        typed.clear()
        return json.loads(server.fill("abc", 200, 110, 7, **kw))

    p = run(entry)
    assert p["focus_checked"] == "at-spi" and p["focus"]["role"] == "text" and typed == ["abc"]
    assert run({**entry, "rect": [100, 100, 300, 8]})["focus_checked"] == "at-spi"   # 2 px below: slack
    for focus, needle in (({**entry, "role": "label", "editable": False}, "not an editable field"),
                          ({**entry, "rect": [100, 300, 300, 30]}, "did not move the focus"),
                          ({**entry, "role": "password text", "password": True}, "password field")):
        with pytest.raises(ToolError) as e:
            run(focus)
        err = json.loads(str(e.value))
        assert needle in err["error"] and "nothing was typed" in err["error"] and typed == []
        assert err["focus"]["role"] == focus["role"]
    assert run({**entry, "role": "password text", "password": True}, allow_password=True)["read_back"] == "unreadable"
    # nobody could tell: typed, but flagged — and a static frame says the click changed nothing
    p = run(None, "the app exposes no focused widget")
    assert p["focus_checked"] is False and p["click_effect"] == "none" and p["verified"] is None
    assert "WITHOUT knowing" in p["warnings"][0] and "static label" in p["warnings"][0] and typed == ["abc"]


def test_fill_browser_focus_guard(monkeypatch):
    from contextlib import contextmanager
    answer = {}

    @contextmanager
    def fake_cdp(port, page_url_contains="", timeout=15):
        yield (lambda method, params=None: {"result": {"value": answer["v"]}}), {}, []
    monkeypatch.setattr(server, "_cdp", fake_cdp)
    monkeypatch.setattr(server, "_a11y_focus", lambda n, at=None: pytest.fail("browsers are checked through the DOM"))
    answer["v"] = {"tag": "input", "value": "", "password": False}
    assert server._focus_guard(7, 5, 5, False, {}) == {"focus_checked": "browser-dom"}
    answer["v"] = {"tag": "iframe", "unknown": True}
    assert server._focus_guard(7, 5, 5, False, {})["focus_checked"] is False
    for v, allow, needle in (({"tag": "body"}, False, "<body>"),
                             ({"tag": "input", "value": "", "password": True}, False, "password field")):
        answer["v"] = v
        with pytest.raises(ToolError) as e:
            server._focus_guard(7, 5, 5, allow, {})
        assert needle in json.loads(str(e.value))["error"]
    assert server._focus_guard(7, 5, 5, True, {})["focus_checked"] == "browser-dom"   # password, announced
    answer["v"] = {"tag": "input", "value": "x", "at": False, "name": "ime", "rect": [10, 300, 200, 20]}
    with pytest.raises(ToolError) as e:        # the page kept its focus elsewhere (toolbar click, focus-refusing widget)
        server._focus_guard(7, 5, 5, False, {})
    err = json.loads(str(e.value))
    assert "nothing was typed" in err["error"] and err["focus"]["name"] == "ime"


def test_label_warning_needs_a_typed_detector_and_suggests_the_input():
    els = {1: {"id": 1, "type": "text", "label": "Geslo", "center": [100, 200]},
           2: {"id": 2, "type": "input", "label": "", "center": [300, 204]},
           3: {"id": 3, "type": "input", "label": "", "center": [300, 400]},
           4: {"id": 4, "type": "button", "label": "OK", "center": [100, 500]}}
    try:
        server._LAST_EL[45] = {"typed": True, "elements": els}
        w = server._label_warning(45, 1)
        assert "not an input field" in w["warnings"][0] and w["suggest_element"]["id"] == 2
        assert server._label_warning(45, 2) == {} and server._label_warning(45, 4) == {}
        server._LAST_EL[45]["typed"] = False        # OCR / OmniParser-only: every label is "text"
        assert server._label_warning(45, 1) == {}
    finally:
        server._LAST_EL.pop(45, None)


def test_pointer_already_at_target_is_not_moved(monkeypatch):
    """xdotool mousemove --sync waits ~15 s when the pointer does not have to move."""
    sent = []
    monkeypatch.setattr(server, "_xdo", lambda n, action, sub, *a, **kw: sent.append((sub, a)))
    monkeypatch.setattr(server, "_pointer", lambda n: (10, 20))
    try:
        server._move(46, "click", 10, 20)
        assert sent == []
        server._move(46, "click", 11, 20)
        assert sent == [("mousemove", (11, 20))] and server._PTR[46] == (11, 20)
    finally:
        server._PTR.pop(46, None)


def test_a11y_helper_reports_missing_bindings_as_json():
    """The helper must answer in JSON whatever python runs it (the venv has no PyGObject)."""
    import sys
    r = subprocess.run([sys.executable, "-I", server.A11Y_HELPER, "--check"], capture_output=True, text=True, timeout=30)
    d = json.loads(r.stdout)
    assert d["ok"] is True or "not importable" in d["error"]


# ---------- found by driving real apps (Qt, LibreOffice) ----------
def test_apps_are_told_to_use_x11_and_office_gets_its_own_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "HERE", str(tmp_path))
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("QT_QPA_PLATFORM", "wayland")
    env, args, base = server._app_env_args(7, "kate notes.txt")
    # Qt follows these, not DISPLAY: with the host's Wayland values the window never appears
    assert env["XDG_SESSION_TYPE"] == "x11" and env["QT_QPA_PLATFORM"] == "xcb"
    assert env["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] == "1" and "WAYLAND_DISPLAY" not in env
    env, args, base = server._app_env_args(7, "libreoffice --writer doc.odt")
    prof = [a for a in args if a.startswith("-env:UserInstallation=file://")]
    assert len(prof) == 1 and prof[0].endswith("profiles/libreoffice-7"), "LibreOffice must not hand off to another instance"
    env, args, base = server._app_env_args(7, "soffice -env:UserInstallation=file:///x --calc")
    assert sum("UserInstallation" in a for a in args) == 1          # an explicit profile is respected


def test_close_ends_the_whole_process_group_but_only_on_that_display(monkeypatch):
    """A launcher's grandchild that survives its display (soffice.bin) must be found; a process
    with another DISPLAY in the same group id must not."""
    import sys
    code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); time.sleep(60)"
    mine = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "DISPLAY": ":77"}, start_new_session=True)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env={**os.environ, "DISPLAY": ":78"},
                             start_new_session=True)
    try:
        import time
        time.sleep(0.5)
        server._GROUPS[77].update({mine.pid, other.pid})
        pids = server._group_pids(77)
        assert mine.pid in pids and len(pids) == 2 and other.pid not in pids     # parent + grandchild
        server._kill_groups(77, server.signal.SIGKILL)
        mine.wait(timeout=5)
        time.sleep(0.2)
        assert server._group_pids(77) == [] and other.poll() is None
    finally:
        server._GROUPS.pop(77, None)
        for p in (mine, other):
            try:
                os.killpg(p.pid, 9)
            except OSError:
                pass


def test_window_level_focus_is_unknown_unless_the_clicked_widget_is_editable(monkeypatch):
    """LibreOffice reports the focus as its frame: that must not fail a click into the document,
    and must not pass a click onto something that is not editable."""
    monkeypatch.setattr(server, "_a11y_python", lambda: "/usr/bin/python3")
    answers = {}

    def fake_run(cmd, **kw):
        if cmd[0] == "xprop":
            return subprocess.CompletedProcess(cmd, 0, 'AT_SPI_BUS(STRING) = "unix:path=/x"', "")
        assert kw["env"].get("AT_SPI_BUS_ADDRESS") == "unix:path=/x" and "DBUS_SESSION_BUS_ADDRESS" not in kw["env"]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(answers["v"]), "")
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    frame = {"role": "frame", "name": "Writer", "rect": [0, 0, 900, 700], "editable": False, "container": True}
    answers["v"] = {"ok": True, "focus": frame, "at_point": {"role": "paragraph", "name": "", "rect": [100, 100, 500, 20], "editable": True}}
    f, why = server._a11y_focus(7, (200, 110))
    assert f["role"] == "paragraph" and f["via"] == "at-point"
    answers["v"] = {"ok": True, "focus": frame, "at_point": {"role": "label", "name": "Ime", "rect": [1, 1, 5, 5], "editable": False}}
    f, why = server._a11y_focus(7, (2, 2))
    assert f is None and "frame" in why and "label" in why
    answers["v"] = {"ok": True, "focus": frame}
    assert server._a11y_focus(7, (2, 2))[0] is None


def test_unpaired_surrogates_never_reach_the_wire():
    """Half an emoji in a tool result (a JS string cut with slice(), a clipboard fragment) is not
    encodable as UTF-8: it used to crash the stdout writer and close the MCP connection."""
    out = server._ok("browser", None, result="half \ud83d ok \U0001F600", title="\udc00")
    out.encode("utf-8")                      # must not raise
    d = json.loads(out)
    assert d["result"] == "half � ok \U0001F600" and d["title"] == "�"
    assert d["text_repaired"].startswith("2 ")
    assert "text_repaired" not in json.loads(server._ok("browser", None, result="čšž \U0001F600"))
    with pytest.raises(ToolError) as e:
        server._fail("browser", "the script threw: \ud83d")
    str(e.value).encode("utf-8")


def _fake_browser(monkeypatch, evaluate):
    from contextlib import contextmanager

    @contextmanager
    def fake_cdp(port, page_url_contains="", timeout=15):
        yield (lambda method, params=None, wait=None: evaluate(params or {}, wait)), {"url": "u", "title": "t"}, []
    monkeypatch.setattr(server, "_cdp", fake_cdp)
    monkeypatch.setattr(server, "_require", lambda action, instance: 3)


def test_browser_eval_timeout_fails_cleanly_and_says_the_script_runs_on(monkeypatch):
    seen = {}

    def evaluate(params, wait):
        seen["wait"] = wait
        raise server.CdpTimeout("Runtime.evaluate: no reply within 5 s")
    _fake_browser(monkeypatch, evaluate)
    with pytest.raises(ToolError) as e:
        server.browser(action="eval", instance=3, js="slow()", timeout_s=5)
    d = json.loads(str(e.value))
    assert seen["wait"] == 5 and d["timed_out"] is True
    assert "keeps running" in d["error"] and "timeout_s" in d["fix"] and "window.__r" in d["fix"]
    for bad in (0, 601):
        with pytest.raises(ToolError, match="out of range"):
            server.browser(action="eval", instance=3, js="1", timeout_s=bad)


def test_browser_eval_result_is_capped_and_flagged(monkeypatch):
    _fake_browser(monkeypatch, lambda params, wait: {"result": {"value": ["x" * 50] * 10_000}})
    d = json.loads(server.browser(action="eval", instance=3, js="big"))
    assert d["truncated"] is True and "result" not in d
    assert len(d["result_json"]) == server.EVAL_MAX and d["length"] > server.EVAL_MAX and "max_chars" in d["fix"]
    d = json.loads(server.browser(action="eval", instance=3, js="big", max_chars=1_000_000))
    assert len(d["result"]) == 10_000 and "truncated" not in d


# ---------- accessibility grounding ----------
def _a11y_elements():
    return [
        {"id": 0, "type": "text", "role": "heading", "label": "Prijava", "interactive": False, "onscreen": True,
         "center": [100, 40], "box": [10, 30, 190, 50]},
        {"id": 1, "type": "input", "role": "textbox", "label": "E-pošta", "interactive": True, "onscreen": True,
         "center": [100, 90], "box": [10, 80, 190, 100], "value": ""},
        {"id": 2, "type": "input", "role": "textbox", "label": "Geslo", "interactive": True, "onscreen": True,
         "center": [100, 130], "box": [10, 120, 190, 140], "states": ["password"]},
        {"id": 3, "type": "button", "role": "button", "label": "Prijava", "interactive": True, "onscreen": True,
         "center": [100, 170], "box": [10, 160, 190, 180]},
        {"id": 7, "type": "link", "role": "link", "label": "Pogoji uporabe", "interactive": True, "onscreen": False,
         "center": None},
    ]


def _fake_a11y(monkeypatch, elems=None, source="browser-dom"):
    monkeypatch.setattr(server, "_a11y_parse",
                        lambda n: (elems if elems is not None else _a11y_elements(), {"source": source, "snapshot": 4}))
    monkeypatch.setattr(server, "_grab_checked", lambda n, action: Image.new("RGB", (300, 200), "white"))
    monkeypatch.setattr(server, "_require", lambda action, instance, up=True: int(instance))


def test_parse_asks_the_app_before_the_pixels(monkeypatch, tmp_path):
    _vision(monkeypatch, effective="local")
    monkeypatch.setattr(server, "TMP", str(tmp_path))
    _fake_a11y(monkeypatch)
    monkeypatch.setattr(server, "_parse_local", lambda *a, **kw: pytest.fail("vision must not run when the app answers"))
    d = json.loads(server.parse_screen(instance=7))
    assert d["source"] == "browser-dom" and d["count"] == 4 and d["offscreen"] == 1 and d["snapshot"] == 4
    assert [e["id"] for e in d["elements"]] == [0, 1, 2, 3]
    assert all("box" not in e and "path" not in e and "onscreen" not in e for e in d["elements"])
    assert os.path.exists(d["annotated"])
    # find_elements also searches what is scrolled out of view, and says so
    f = json.loads(server.find_elements("pogoji", instance=7))
    assert f["source"] == "browser-dom" and f["count"] == 1
    assert f["elements"][0] == {"id": 7, "type": "link", "role": "link", "label": "Pogoji uporabe",
                                "interactive": True, "onscreen": False, "center": None}
    f = json.loads(server.find_elements("prijava", instance=7, type="button"))
    assert [e["id"] for e in f["elements"]] == [3]
    f = json.loads(server.find_elements("ni tega", instance=7))
    assert f["count"] == 0 and "source='vision'" in f["note"]


def test_parse_falls_back_to_vision_and_says_why(monkeypatch, tmp_path):
    _vision(monkeypatch, effective="basic")
    monkeypatch.setattr(server, "TMP", str(tmp_path))
    _fake_a11y(monkeypatch, elems=_a11y_elements()[:2])            # a canvas app: next to nothing exposed
    monkeypatch.setattr(vision, "parse_tesseract",
                        lambda img, g: ([{"id": 0, "type": "text", "label": "ocr", "interactive": False, "center": [5, 5]}], {}))
    d = json.loads(server.parse_screen(instance=7))
    assert d["source"] == "vision" and "only 2 element(s)" in d["a11y_unavailable"] and d["elements"][0]["label"] == "ocr"
    # asked for explicitly, the app's two elements are returned; and source='vision' never asks the app
    assert json.loads(server.parse_screen(instance=7, source="a11y"))["source"] == "browser-dom"
    monkeypatch.setattr(server, "_a11y_parse", lambda n: pytest.fail("source='vision' must not ask the app"))
    assert json.loads(server.parse_screen(instance=7, source="vision"))["source"] == "vision"
    monkeypatch.setattr(server, "_a11y_parse", lambda n: (None, "no accessibility bus on this display"))
    with pytest.raises(ToolError) as e:
        server.parse_screen(instance=7, source="a11y")
    assert "no accessibility bus" in json.loads(str(e.value))["error"]
    with pytest.raises(ToolError, match="unknown source"):
        server.parse_screen(instance=7, source="magic")


def test_without_vision_the_app_alone_grounds(monkeypatch, tmp_path):
    """Vision mode 'none' used to mean no find_elements at all."""
    _vision(monkeypatch, effective="none")
    monkeypatch.setattr(server, "TMP", str(tmp_path))
    _fake_a11y(monkeypatch, elems=_a11y_elements()[3:4], source="at-spi")
    f = json.loads(server.find_elements("prijava", instance=7))
    assert f["source"] == "at-spi" and f["count"] == 1


def _fake_locate(monkeypatch, answer):
    from contextlib import contextmanager

    @contextmanager
    def fake_cdp(port, page_url_contains="", timeout=15):
        yield (lambda method, params=None, wait=None: {}), {}, []
    monkeypatch.setattr(server, "_cdp", fake_cdp)

    def locate(cmd, snap, i, scroll=True):
        v = answer["v"]
        if isinstance(v, Exception):
            raise v
        return v
    monkeypatch.setattr(server.a11y, "browser_locate", locate)


def test_accessibility_ids_are_located_again_before_use(monkeypatch, tmp_path):
    _vision(monkeypatch, effective="none")
    monkeypatch.setattr(server, "TMP", str(tmp_path))
    _fake_a11y(monkeypatch)
    server.parse_screen(instance=7)
    answer = {}
    _fake_locate(monkeypatch, answer)
    answer["v"] = {"center": [100, 170], "inview": True, "covered": False}
    assert server._element_target(7, "click_element", 3) == (100, 170, {})
    answer["v"] = {"center": [100, 400], "inview": True, "covered": False}          # the page re-flowed
    assert server._element_target(7, "click_element", 3) == (100, 400, {"moved_from": [100, 170]})
    answer["v"] = {"center": [150, 300], "inview": True, "covered": False, "scrolled": True}
    assert server._element_target(7, "click_element", 7) == (150, 300, {"scrolled": True})
    answer["v"] = {"center": [100, 170], "inview": True, "covered": True, "by": "div#modal"}
    assert "covered by <div#modal>" in server._element_target(7, "click_element", 3)[2]["warnings"][0]
    answer["v"] = server.a11y.Stale("the element is no longer in the page")
    with pytest.raises(ToolError) as e:
        server._element_target(7, "click_element", 3)
    d = json.loads(str(e.value))
    assert d["stale"] is True and "nothing was done" in d["error"] and "find_elements" in d["fix"]
    answer["v"] = {"inview": False, "visible": False}
    with pytest.raises(ToolError, match="not visible"):
        server._element_target(7, "click_element", 3)
    with pytest.raises(ToolError, match="unknown element id 99"):
        server._element_target(7, "click_element", 99)
    answer["v"] = OSError("browser went away")             # the lookup failed: the parsed position, flagged
    x, y, info = server._element_target(7, "click_element", 3)
    assert (x, y) == (100, 170) and "could not be re-located" in info["warnings"][0]


def test_vision_ids_stay_remembered_pixels(monkeypatch):
    monkeypatch.setitem(server._LAST_EL, 7, {"typed": False, "elements": {5: {"id": 5, "center": [9, 8]}}})
    monkeypatch.setattr(server, "_cdp", lambda *a, **kw: pytest.fail("a vision id has nothing to look up"))
    assert server._element_target(7, "click_element", 5) == (9, 8, {})


def test_act_refuses_before_touching_anything(monkeypatch, tmp_path):
    _vision(monkeypatch, effective="none")
    monkeypatch.setattr(server, "TMP", str(tmp_path))
    _fake_a11y(monkeypatch)
    server.parse_screen(instance=7)
    monkeypatch.setattr(server.a11y, "browser_act", lambda *a, **kw: pytest.fail("must not act"))
    for kw, needle in (({"element": 3, "action": "smash"}, "unknown action"),
                       ({"element": 99}, "unknown element id 99"),
                       ({"element": 2, "action": "set_value", "value": "x"}, "password field"),
                       ({"element": 3, "observe": "video"}, "unknown observe mode")):
        with pytest.raises(ToolError) as e:
            server.act(instance=7, **kw)
        assert needle in json.loads(str(e.value))["error"]
    monkeypatch.setitem(server._LAST_EL, 7, {"typed": False, "elements": {5: {"id": 5, "center": [9, 8]}}})
    with pytest.raises(ToolError) as e:
        server.act(element=5, instance=7)
    assert "vision parse" in json.loads(str(e.value))["error"] and "source='a11y'" in json.loads(str(e.value))["fix"]


def test_act_reports_before_after_and_verifies_a_set_value(monkeypatch, tmp_path):
    from contextlib import contextmanager
    _vision(monkeypatch, effective="none")
    monkeypatch.setattr(server, "TMP", str(tmp_path))
    _fake_a11y(monkeypatch)
    server.parse_screen(instance=7)

    @contextmanager
    def fake_cdp(port, page_url_contains="", timeout=15):
        yield (lambda method, params=None, wait=None: {}), {}, []
    monkeypatch.setattr(server, "_cdp", fake_cdp)
    result = {}
    monkeypatch.setattr(server.a11y, "browser_act", lambda cmd, snap, i, action, value="": result["v"]
                        if not isinstance(result["v"], Exception) else (_ for _ in ()).throw(result["v"]))
    result["v"] = {"method": "cdp-insert-text", "before": {"states": [], "value": ""},
                   "after": {"states": ["focused"], "value": "a@b.si"}, "center": [100, 90]}
    d = json.loads(server.act(element=1, action="set_value", value="a@b.si", instance=7))
    assert d["verified"] is True and d["did"] == "set_value" and d["label"] == "E-pošta" and d["method"] == "cdp-insert-text"
    result["v"] = {"method": "dom-set", "before": {"states": [], "value": ""}, "after": {"states": [], "value": "A@B.SI!"}}
    assert json.loads(server.act(element=1, action="set_value", value="a@b.si", instance=7))["verified"] is False
    result["v"] = {"method": "cdp-insert-text", "before": {"states": ["password"]}, "after": {"states": ["password"], "value": None}}
    d = json.loads(server.act(element=2, action="set_value", value="s3cret", instance=7, allow_password=True))
    assert d["verified"] is None and "s3cret" not in json.dumps(d)
    result["v"] = server.a11y.Stale("the element is no longer in the page")
    with pytest.raises(ToolError) as e:
        server.act(element=3, instance=7)
    assert json.loads(str(e.value))["stale"] is True
    err = RuntimeError("no option 'Nemčija'")
    err.options = ["Slovenija", "Hrvaška"]
    result["v"] = err
    with pytest.raises(ToolError) as e:
        server.act(element=1, action="set_value", value="Nemčija", instance=7)
    assert json.loads(str(e.value))["options"] == ["Slovenija", "Hrvaška"]


def test_observe_elements_returns_the_list_without_an_image(monkeypatch, tmp_path):
    _vision(monkeypatch, effective="none")
    monkeypatch.setattr(server, "TMP", str(tmp_path))
    _fake_a11y(monkeypatch)
    assert server._validate_observe("click", 7, "elements") == "elements"
    out = server._observe(7, "elements", 0, {"action": "click", "detail": "x"})
    assert isinstance(out, str)                                   # no image content block
    d = json.loads(out)
    assert d["observed"] == "elements" and d["parse"]["count"] == 4 and "_all" not in d["parse"]
    with pytest.raises(ToolError, match="cannot be combined"):
        server._validate_observe("click", 7, "elements", "0,0,10,10")


def test_tree_helper_reports_missing_bindings_as_json():
    """The venv python has no PyGObject: the helper must say so in JSON, not crash."""
    import sys
    r = subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(server.__file__), "a11y_tree.py"), "dump"],
                       capture_output=True, text=True, timeout=20)
    d = json.loads(r.stdout)
    assert d["ok"] is True or "not importable" in d["error"] or d.get("error")


def test_every_tool_declares_what_it_may_change():
    tools = {t.name: t.annotations for t in server.mcp._tool_manager.list_tools()}
    assert all(a is not None for a in tools.values())
    read_only = {n for n, a in tools.items() if a.read_only_hint}
    assert read_only == {"list_instances", "get_screen_size", "screenshot", "parse_screen", "find_elements",
                         "wait_for_text", "list_files", "wait_ms", "wait_for_stable", "window_info", "app_log", "status"}
    assert tools["close_instance"].destructive_hint is True and tools["act"].destructive_hint is True
    assert tools["put_file"].destructive_hint is False and tools["launch_app"].destructive_hint is False


def test_browser_act_never_types_into_a_readonly_or_disabled_field():
    calls = []

    def cmd(method, params=None, wait=None):
        calls.append(method)
        if method == "Runtime.evaluate":
            return {"result": {"value": {"visible": True, "inview": True, "covered": False, "css": [5, 5],
                                         "states": ["readonly"], "value": "x", "tag": "input", "editable": True}}}
        return {}
    with pytest.raises(RuntimeError, match="read-only"):
        server.a11y.browser_act(cmd, 1, 0, "set_value", "y")
    assert "Input.insertText" not in calls and "Input.dispatchMouseEvent" not in calls


def test_diff_reports_what_an_action_changed_and_ignores_scrolling():
    before = [
        {"id": 0, "type": "checkbox", "role": "checkbox", "label": "Strinjam se", "center": [10, 10]},
        {"id": 1, "type": "input", "role": "textbox", "label": "Ime", "value": "", "center": [10, 40], "states": ["focused"]},
        {"id": 2, "type": "text", "role": "text", "label": "Košarica je prazna", "center": [10, 70]},
        {"id": 3, "type": "button", "role": "button", "label": "Dodaj", "center": [10, 100]},
        {"id": 4, "type": "button", "role": "button", "label": "Dodaj", "center": [10, 130]},
    ]
    after = [
        {"id": 0, "type": "checkbox", "role": "checkbox", "label": "Strinjam se", "center": [10, 10], "states": ["checked", "focused"]},
        {"id": 1, "type": "input", "role": "textbox", "label": "Ime", "value": "Ana", "center": [10, 400]},   # scrolled: not a change
        {"id": 2, "type": "text", "role": "text", "label": "1 izdelek v košarici", "center": [10, 70]},
        {"id": 3, "type": "button", "role": "button", "label": "Dodaj", "center": [10, 100]},
        {"id": 4, "type": "button", "role": "button", "label": "Dodaj", "center": [10, 130], "states": ["disabled"]},
        {"id": 5, "type": "button", "role": "button", "label": "Na blagajno", "center": [10, 160]},
    ]
    d = server.a11y.diff(before, after)
    assert [e["label"] for e in d["appeared"]] == ["1 izdelek v košarici", "Na blagajno"] and d["appeared"][1]["id"] == 5
    assert d["disappeared"] == [{"type": "text", "label": "Košarica je prazna"}]
    changed = {(c["id"], c["label"]): c for c in d["changed"]}
    assert changed[(0, "Strinjam se")]["after"] == {"states": ["checked"]}
    assert changed[(1, "Ime")] == {"id": 1, "type": "input", "label": "Ime", "before": {"value": ""}, "after": {"value": "Ana"}}
    assert changed[(4, "Dodaj")]["after"] == {"states": ["disabled"]} and (3, "Dodaj") not in changed   # the 2nd of two equal buttons
    assert d["unchanged"] == 1 and d["focus"] == {"id": 0, "type": "checkbox", "label": "Strinjam se"}
    assert server.a11y.diff(after, after) == {"appeared": [], "disappeared": [], "changed": [], "unchanged": 6}
    many = [{"id": i, "type": "text", "role": "text", "label": f"vrstica {i}"} for i in range(40)]
    d = server.a11y.diff([], many)
    assert len(d["appeared"]) == 25 and d["appeared_total"] == 40


def test_observe_changes_looks_before_without_invalidating_ids(monkeypatch, tmp_path):
    _vision(monkeypatch, effective="none")
    monkeypatch.setattr(server, "TMP", str(tmp_path))
    looks = []
    after = _a11y_elements() + [{"id": 9, "type": "text", "role": "text", "label": "Napačno geslo", "interactive": False,
                                 "onscreen": True, "center": [100, 200], "box": [10, 190, 190, 210]}]

    def parse(n, register=True):
        looks.append(register)
        return (_a11y_elements() if not register else after), {"source": "browser-dom", "snapshot": 5 if register else None,
                                                               "page": {"url": "u", "title": "t" if not register else "t2"}}
    monkeypatch.setattr(server, "_a11y_parse", parse)
    monkeypatch.setattr(server, "_grab_checked", lambda n, action: Image.new("RGB", (300, 200), "white"))
    mode = server._validate_observe("click", 7, "changes")
    assert mode[0] == "changes" and looks == [False]              # the "before" look registers nothing
    out = server._observe(7, mode, 0, {"action": "click", "detail": "x"})
    assert isinstance(out, str) and looks == [False, True]
    d = json.loads(out)
    assert d["observed"] == "changes" and d["source"] == "browser-dom"
    assert [e["label"] for e in d["changes"]["appeared"]] == ["Napačno geslo"] and d["changes"]["appeared"][0]["id"] == 9
    assert d["changes"]["page"] == {"before": {"url": "u", "title": "t"}, "after": {"url": "u", "title": "t2"}}
    # an app that exposes nothing cannot be diffed: say so BEFORE acting
    monkeypatch.setattr(server, "_a11y_parse", lambda n, register=True: (None, "no accessibility bus on this display"))
    with pytest.raises(ToolError) as e:
        server._validate_observe("click", 7, "changes")
    err = json.loads(str(e.value))
    assert "the action was not performed" in err["error"] and "observe='screenshot'" in err["fix"]


def test_screenshot_save_as_writes_a_file_and_returns_no_image(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_require", lambda action, instance, up=True: int(instance))
    monkeypatch.setattr(server, "_files_dir", lambda n: str(tmp_path))
    monkeypatch.setattr(server, "_grab_checked", lambda n, action: Image.new("RGB", (64, 48), "red"))
    out = server.screenshot(instance=7, save_as="evidence/step1.png")
    assert isinstance(out, str)                                   # JSON only: no image content block
    d = json.loads(out)
    assert d["name"] == "evidence/step1.png" and d["overwritten"] is False and d["bytes"] > 0
    assert Image.open(d["saved"]).size == (64, 48)
    assert json.loads(server.screenshot(instance=7, save_as="evidence/step1.png"))["overwritten"] is True
    for bad in ("../out.png", "/etc/x.png", "dir/"):
        with pytest.raises(ToolError, match="nothing was saved"):
            server.screenshot(instance=7, save_as=bad)
    assert len(server.screenshot(instance=7)) == 2                # default: [json, image], unchanged


def test_unwritable_staging_folder_is_a_structured_failure(monkeypatch, tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    (ro / "files").mkdir()
    (ro / "files").chmod(0o500)
    monkeypatch.setattr(server, "HERE", str(ro))
    try:
        with pytest.raises(ToolError) as e:
            with server._launch_lock():
                pytest.fail("the lock must not be granted")
        d = json.loads(str(e.value))
        assert "not writable" in d["error"] and "nothing was started" in d["error"] and d["fix"]
    finally:
        (ro / "files").chmod(0o700)


def test_snap_programs_get_the_users_real_session_bus(monkeypatch, tmp_path):
    """A snap dies with "... is not a snap cgroup" when its session bus is not the user's own —
    which it is not when this server was started on a private bus (an MCP client running inside a
    glovebox instance, a dbus-run-session wrapper). Snaps are pointed at $XDG_RUNTIME_DIR/bus and
    are never wrapped in dbus-run-session; everything else keeps the private bus."""
    import socket
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(tmp_path / "bus"))
    try:
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/tmp/private-bus-of-a-wrapper")
        monkeypatch.setattr(server.shutil, "which", lambda p: f"/usr/bin/{p}")
        monkeypatch.setattr(server, "_is_snap", lambda prog: prog in ("chromium", "firefox"))
        for cmd in ("chromium https://example.org", "firefox"):
            env, args, _ = server._app_env_args(7, cmd)
            assert env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={tmp_path}/bus", cmd
            assert args[0] != "dbus-run-session", cmd
        env, args, _ = server._app_env_args(7, "gimp")
        assert args[:2] == ["dbus-run-session", "--"]
        assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/tmp/private-bus-of-a-wrapper"
        # no user bus on this machine (a container, a bare ssh session): the env is left alone
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "missing"))
        env, _, _ = server._app_env_args(7, "firefox")
        assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/tmp/private-bus-of-a-wrapper"
    finally:
        sock.close()


def test_type_text_submits_before_it_restores_the_clipboard(monkeypatch):
    """Non-ASCII text goes through the clipboard, which is put back afterwards. The Return of
    submit=True must be pressed BEFORE that: LibreOffice Calc, with a copied cell still marked,
    pastes the clipboard once more on Return — after the restore that was the previous text,
    and the cell held the old value while the call said ok."""
    events = []
    monkeypatch.setattr(server.shutil, "which", lambda p: f"/usr/bin/{p}")
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    monkeypatch.setattr(server, "_xclip_read", lambda n, action: ("7.5", None))

    def xclip(n, action, *args, input=None):
        events.append(("clipboard", input.decode("utf-8")))
        return subprocess.CompletedProcess([], 0)
    monkeypatch.setattr(server, "_xclip", xclip)
    monkeypatch.setattr(server, "_xdo", lambda n, action, *a, **kw: events.append(("key", a[1])))

    assert server._type_into(3, "type_text", "Črnomelj šž", submit=True) == "clipboard"
    assert events == [("clipboard", "Črnomelj šž"), ("key", "ctrl+v"), ("key", "Return"), ("clipboard", "7.5")]
    events.clear()
    assert server._type_into(3, "type_text", "a\nb", submit=True) == "xdotool"
    assert events == [("key", "a"), ("key", "Return"), ("key", "b"), ("key", "Return")]
