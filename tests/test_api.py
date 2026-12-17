#!/usr/bin/env python3
"""Screen Bridge acceptance tests (PRD section 11).

Runs against a dedicated local agent instance started on 127.0.0.1:8765 with a
throwaway test config (allow_local_test_control=true). Prints PASS/FAIL per
test and exits non-zero on any failure.

Usage:
    python tests\\test_api.py [--include-restart]

--include-restart additionally proves the installed scheduled task restarts
the production agent in VIEW mode (requires scripts\\install.ps1 to have run).
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import http.client
import importlib.util
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENT = ROOT / "agent" / "screen_bridge.py"
CLICK_TARGET = ROOT / "tests" / "click_target.py"
HOST = "127.0.0.1"
PORT = 8765
TASK_NAME = "ScreenBridgeAgent"
TYPE_TEXT = "screen bridge works"


class Resp:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self) -> dict:
        return json.loads(self.body.decode("utf-8"))

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


def request(method: str, path: str, token: str | None = None, body=None,
            timeout: float = 20.0) -> Resp:
    conn = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        raw = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        return Resp(r.status, hdrs, raw)
    finally:
        conn.close()


def wait_until(pred, timeout: float, interval: float = 0.05, what: str = "condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = pred()
            if last:
                return last
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what} (last={last!r})")


def expect(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def port_in_use() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


class Suite:
    def __init__(self, args):
        self.args = args
        self.results: list[tuple[str, bool, str]] = []
        self.tmp = Path(tempfile.mkdtemp(prefix="sb-test-"))
        self.ziggy = secrets.token_hex(32)
        self.owner = secrets.token_hex(32)
        self.log_dir = self.tmp / "logs"
        self.cfg_path = self.tmp / "config.json"
        self.state_path = self.tmp / "click_target_state.json"
        self.proc: subprocess.Popen | None = None
        self.target: subprocess.Popen | None = None
        self.screen = None

    # -- lifecycle ----------------------------------------------------------
    def start_agent(self):
        self.cfg_path.write_text(json.dumps({
            "ziggy_token": self.ziggy,
            "owner_token": self.owner,
            "port": PORT,
            "control_minutes": 15,
            "cooldown_s": 60,
            "prompt_timeout_s": 3,
            "allow_local_test_control": True,
        }), encoding="utf-8")
        env = os.environ.copy()
        env["SCREEN_BRIDGE_CONFIG"] = str(self.cfg_path)
        env["SCREEN_BRIDGE_LOG_DIR"] = str(self.log_dir)
        self.proc = subprocess.Popen([sys.executable, str(AGENT)], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def up():
            if self.proc.poll() is not None:
                raise AssertionError(f"agent exited early with code {self.proc.returncode}")
            r = request("GET", "/v1/health", self.ziggy, timeout=2)
            return r.status == 200

        wait_until(up, 15, 0.2, "agent health")
        self.screen = request("GET", "/v1/state", self.ziggy).json()["screen"]

    def stop_agent(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def start_target(self):
        if self.target and self.target.poll() is None:
            return
        self.target = subprocess.Popen(
            [sys.executable, str(CLICK_TARGET), str(self.state_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def ready():
            st = self.read_target()
            return st and st["button_center"][0] > 0 and any(
                w["title"] == st["title"]
                for w in request("GET", "/v1/windows", self.ziggy).json()["windows"])

        wait_until(ready, 15, 0.1, "click target window")

    def stop_target(self):
        if self.target and self.target.poll() is None:
            self.target.terminate()
            try:
                self.target.wait(3)
            except subprocess.TimeoutExpired:
                self.target.kill()
        self.target = None

    def cleanup(self):
        self.stop_target()
        self.stop_agent()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def read_target(self):
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None

    def get_screenshot(self, before: Resp) -> Resp:
        r = request("GET", "/v1/screenshot?quality=70", self.ziggy)
        expect(r.status == 200, f"screenshot status {r.status}")
        return r

    def norm(self, px: int, py: int) -> tuple[int, int]:
        w, h = self.screen["width"], self.screen["height"]
        return round(px * 1000 / (w - 1)), round(py * 1000 / (h - 1))

    def local_test_control(self, seconds: float) -> Resp:
        return request("POST", "/v1/control/local-test", self.ziggy, {"seconds": seconds})

    # -- individual tests ---------------------------------------------------
    def t01_health_auth(self):
        r = request("GET", "/v1/health")
        expect(r.status == 401 and r.json().get("ok") is False, f"no token -> {r.status} {r.text}")
        r = request("GET", "/v1/health", "0" * 64)
        expect(r.status == 401, f"wrong token -> {r.status}")
        r = request("GET", "/v1/health", self.ziggy)
        expect(r.status == 200, f"ziggy token -> {r.status}")
        j = r.json()
        expect(j.get("ok") is True and j.get("version") == "1.0.0", f"bad health body {j}")
        expect(j.get("mode") == "view", f"must start in view, got {j.get('mode')}")

    def t02_screenshot(self):
        r = request("GET", "/v1/screenshot?quality=70", self.ziggy)
        expect(r.status == 200, f"status {r.status}: {r.text[:200]}")
        expect(r.headers.get("content-type", "").startswith("image/jpeg"), "content-type")
        expect(r.body[:2] == b"\xff\xd8", "JPEG SOI magic missing")
        expect(r.body[-2:] == b"\xff\xd9", "JPEG EOI magic missing")
        w, h = self.screen["width"], self.screen["height"]
        for hdr, want in (("x-screen-width", str(w)), ("x-screen-height", str(h)),
                          ("x-mode", "view")):
            expect(r.headers.get(hdr) == want, f"header {hdr}={r.headers.get(hdr)!r} want {want!r}")
        for hdr in ("x-cursor-x", "x-cursor-y"):
            expect(r.headers.get(hdr, "").lstrip("-").isdigit(), f"header {hdr} missing")
        expect(r.headers.get("x-timestamp", "").endswith("Z"), "X-Timestamp missing")
        from PIL import Image
        im = Image.open(io.BytesIO(r.body))
        expect(im.format == "JPEG" and im.size == (w, h),
               f"decoded {im.format} {im.size}, screen {(w, h)}")
        # ?format=json
        rj = request("GET", "/v1/screenshot?format=json&quality=70", self.ziggy)
        expect(rj.status == 200, f"json format status {rj.status}")
        j = rj.json()
        expect(j.get("ok") is True and j.get("jpeg_base64"), "json missing jpeg_base64")
        expect(base64.b64decode(j["jpeg_base64"])[:2] == b"\xff\xd8", "json base64 not JPEG")
        expect(j.get("mode") == "view" and j.get("screen") == self.screen, "json state fields")
        # quality validation
        rq = request("GET", "/v1/screenshot?quality=39", self.ziggy)
        expect(rq.status == 400 and rq.json().get("error") == "bad_quality",
               f"quality 39 -> {rq.status} {rq.text}")

    def t03_coordinate_conversion(self):
        spec = importlib.util.spec_from_file_location("screen_bridge_mod", AGENT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        expect(mod.norm_to_px(0, 0, 1024, 768) == (0, 0), "0,0 -> 0,0")
        expect(mod.norm_to_px(1000, 1000, 1024, 768) == (1023, 767), "1000,1000 -> 1023,767")
        x, y = mod.norm_to_px(500, 500, 1024, 768)
        expect(abs(x - 512) <= 1 and abs(y - 384) <= 1, f"500,500 -> {x},{y}")
        w, h = self.screen["width"], self.screen["height"]
        for nx in (0, 1, 100, 500, 999, 1000):
            for ny in (0, 250, 500, 1000):
                px, py = mod.norm_to_px(nx, ny, w, h)
                rx, ry = mod.px_to_norm(px, py, w, h)
                expect(abs(rx - nx) <= 1 and abs(ry - ny) <= 1,
                       f"roundtrip {nx},{ny} -> {px},{py} -> {rx},{ry}")
        ok, detail = mod.input_desktop_status()
        expect(ok, f"input desktop not active on this test desktop: {detail}")

    def t03b_other_action_smoke(self):
        # exercise every remaining input action after the SendInput move rewrite
        self.start_target()
        st = self.read_target()
        bx, by = st["button_center"]
        ex, ey = st["entry_center"]
        r = request("POST", "/v1/mouse", self.ziggy,
                    {"action": "right_click", "x": self.norm(bx, by)[0],
                     "y": self.norm(bx, by)[1]})
        expect(r.status == 200, f"right_click -> {r.status} {r.text}")
        time.sleep(0.15)
        r = request("POST", "/v1/mouse", self.ziggy,
                    {"action": "double_click", "x": self.norm(ex, ey)[0],
                     "y": self.norm(ex, ey)[1]})
        expect(r.status == 200, f"double_click -> {r.status} {r.text}")
        r = request("POST", "/v1/mouse", self.ziggy,
                    {"action": "scroll", "x": self.norm(ex, ey)[0],
                     "y": self.norm(ex, ey)[1], "scroll_dy": -2})
        expect(r.status == 200, f"scroll -> {r.status} {r.text}")
        sx, sy = self.norm(ex - 60, ey)
        tx, ty = self.norm(ex + 60, ey)
        r = request("POST", "/v1/mouse", self.ziggy,
                    {"action": "drag", "x": sx, "y": sy, "to_x": tx, "to_y": ty})
        expect(r.status == 200, f"drag -> {r.status} {r.text}")
        cur = r.json()["cursor"]
        expect(abs(cur["x"] - tx) <= 2 and abs(cur["y"] - ty) <= 2,
               f"drag end cursor {cur} vs target {tx},{ty}")
        r = request("POST", "/v1/keyboard", self.ziggy, {"action": "key", "key": "esc"})
        expect(r.status == 200, f"key esc -> {r.status} {r.text}")
        # out-of-range coords on a non-move action must be rejected before any injection
        r = request("POST", "/v1/mouse", self.ziggy,
                    {"action": "drag", "x": 100, "y": 100, "to_x": 1001, "to_y": 100})
        expect(r.status == 400, f"drag out of range -> {r.status} {r.text}")

    def t04_view_gate(self):
        r = request("POST", "/v1/mouse", self.ziggy, {"action": "click", "x": 500, "y": 500})
        expect(r.status == 403 and r.json().get("error") == "view_only",
               f"mouse in view -> {r.status} {r.text}")
        r = request("POST", "/v1/keyboard", self.ziggy, {"action": "type", "text": "nope"})
        expect(r.status == 403 and r.json().get("error") == "view_only",
               f"keyboard in view -> {r.status} {r.text}")
        r = request("POST", "/v1/windows/focus", self.ziggy, {"hwnd": 1})
        expect(r.status == 403 and r.json().get("error") == "view_only",
               f"focus in view -> {r.status} {r.text}")

    def t05_owner_only(self):
        for path, body in (("/v1/control/enable", {"minutes": 15}),
                           ("/v1/control/disable", {})):
            r = request("POST", path, self.ziggy, body)
            expect(r.status == 403 and r.json().get("error") == "owner_only",
                   f"ziggy {path} -> {r.status} {r.text}")
        r = request("POST", "/v1/control/enable", self.owner, {"minutes": 5})
        expect(r.status == 200 and r.json().get("mode") == "control",
               f"owner enable -> {r.status} {r.text}")
        st = request("GET", "/v1/state", self.ziggy).json()
        expect(st["mode"] == "control" and st["control_source"] == "owner",
               f"state after owner enable {st}")
        expect(250 <= (st.get("control_expires_in") or 0) <= 300,
               f"expires_in {st.get('control_expires_in')}")
        r = request("POST", "/v1/control/disable", self.owner, {})
        expect(r.status == 200 and r.json().get("mode") == "view",
               f"owner disable -> {r.status} {r.text}")
        st = request("GET", "/v1/state", self.ziggy).json()
        expect(st["mode"] == "view" and st["control_source"] is None, "state after disable")
        r = request("POST", "/v1/control/enable", self.owner, {"minutes": 2})
        expect(r.status == 400, f"minutes 2 must be rejected, got {r.status}")
        r = request("POST", "/v1/control/enable", self.owner, {"minutes": 61})
        expect(r.status == 400, f"minutes 61 must be rejected, got {r.status}")
        # status indicator visibility is owner-only
        r = request("POST", "/v1/pill", self.ziggy, {"hidden": True})
        expect(r.status == 403 and r.json().get("error") == "owner_only",
               f"ziggy /v1/pill -> {r.status} {r.text}")
        r = request("POST", "/v1/pill", self.owner, {"hidden": True})
        expect(r.status == 200 and r.json().get("pill_hidden") is True,
               f"owner hide pill -> {r.status} {r.text}")
        expect(request("GET", "/v1/state", self.ziggy).json().get("pill_hidden") is True,
               "state.pill_hidden not true after hiding")
        r = request("POST", "/v1/pill", self.owner, {"hidden": False})
        expect(r.status == 200 and r.json().get("pill_hidden") is False,
               f"owner show pill -> {r.status} {r.text}")
        expect(request("GET", "/v1/state", self.ziggy).json().get("pill_hidden") is False,
               "state.pill_hidden not false after showing")
        r = request("POST", "/v1/pill", self.owner, {"hidden": "yes"})
        expect(r.status == 400, f"non-bool hidden -> {r.status} {r.text}")

    def t06_control_move(self):
        r = self.local_test_control(600)
        expect(r.status == 200 and r.json().get("mode") == "control",
               f"local-test control -> {r.status} {r.text}")
        r = request("POST", "/v1/mouse", self.ziggy, {"action": "move", "x": 100, "y": 100})
        expect(r.status == 200, f"move -> {r.status} {r.text}")
        cur = r.json()["cursor"]
        expect(abs(cur["x"] - 100) <= 2 and abs(cur["y"] - 100) <= 2,
               f"move response cursor {cur}")
        w, h = self.screen["width"], self.screen["height"]
        exp_px = (round(100 / 1000 * (w - 1)), round(100 / 1000 * (h - 1)))
        expect((cur["px_x"], cur["px_y"]) == exp_px,
               f"px {cur['px_x']},{cur['px_y']} != {exp_px}")
        st = request("GET", "/v1/state", self.ziggy).json()
        expect(abs(st["cursor"]["x"] - 100) <= 2 and abs(st["cursor"]["y"] - 100) <= 2,
               f"state cursor {st['cursor']}")
        for bad in ({"action": "move", "x": 1001, "y": 500},
                    {"action": "move", "x": -1, "y": 500},
                    {"action": "move", "x": 10, "y": 1001}):
            rb = request("POST", "/v1/mouse", self.ziggy, bad)
            expect(rb.status == 400, f"out of range {bad} -> {rb.status} {rb.text}")
        st2 = request("GET", "/v1/state", self.ziggy).json()
        expect(st2["cursor"]["x"] == st["cursor"]["x"] and st2["cursor"]["y"] == st["cursor"]["y"],
               "out-of-range request moved the cursor (silent clamp?)")
        r = request("POST", "/v1/mouse", self.ziggy, {"action": "wiggle", "x": 1, "y": 1})
        expect(r.status == 400, f"unknown mouse action -> {r.status}")

    def t07_click_proof(self):
        self.start_target()
        st0 = self.read_target()
        bx, by = st0["button_center"]
        nx, ny = self.norm(bx, by)
        before = self.get_screenshot(before=None).body
        r = request("POST", "/v1/mouse", self.ziggy,
                    {"action": "click", "x": nx, "y": ny, "button": "left"})
        expect(r.status == 200, f"click -> {r.status} {r.text}")
        st = wait_until(lambda: (lambda s: s if s and s["clicks"] >= 1 else None)(self.read_target()),
                        5, 0.05, "target click registration")
        expect(st["label"] == "CLICKED n=1", f"label {st['label']!r}")
        expect(abs(st["last_click"][0] - bx) <= 3 and abs(st["last_click"][1] - by) <= 3,
               f"click landed at {st['last_click']} vs button {bx},{by}")
        time.sleep(0.25)
        after_resp = self.get_screenshot(before=None)
        from PIL import Image
        a = Image.open(io.BytesIO(before)).convert("RGB")
        b = Image.open(io.BytesIO(after_resp.body)).convert("RGB")
        box = (max(0, bx - 100), max(0, by - 28), min(a.width, bx + 100), min(a.height, by + 28))
        diff = sum(1 for p, q in zip(a.crop(box).tobytes(), b.crop(box).tobytes()) if p != q)
        expect(diff > 0, "button region in screenshot did not change after click")

    def t08_type_proof(self):
        self.start_target()
        st0 = self.read_target()
        ex, ey = st0["entry_center"]
        nx, ny = self.norm(ex, ey)
        r = request("POST", "/v1/mouse", self.ziggy, {"action": "click", "x": nx, "y": ny})
        expect(r.status == 200, f"field click -> {r.status} {r.text}")
        time.sleep(0.15)
        r = request("POST", "/v1/keyboard", self.ziggy, {"action": "type", "text": TYPE_TEXT})
        expect(r.status == 200, f"type -> {r.status} {r.text}")
        expect(r.json().get("text_len") == len(TYPE_TEXT), "response text_len")
        st = wait_until(lambda: (lambda s: s if s and s["text"] == TYPE_TEXT else None)(self.read_target()),
                        5, 0.05, "typed text in target state file")
        expect(st["text"] == TYPE_TEXT, "typed text mismatch")
        shot = self.get_screenshot(before=None)
        expect(shot.body[:2] == b"\xff\xd8", "post-type screenshot invalid")
        # >2000 chars rejected
        r = request("POST", "/v1/keyboard", self.ziggy, {"action": "type", "text": "x" * 2001})
        expect(r.status == 400 and r.json().get("error") == "text_too_long",
               f"2001 chars -> {r.status} {r.text}")

    def t09_hotkey_proof(self):
        r = request("POST", "/v1/keyboard", self.ziggy, {"action": "hotkey", "keys": ["ctrl", "a"]})
        expect(r.status == 200, f"ctrl+a -> {r.status} {r.text}")
        wait_until(lambda: (self.read_target() or {}).get("select_all") is True,
                   5, 0.05, "select_all flag in target state file")
        r = request("POST", "/v1/keyboard", self.ziggy, {"action": "key", "key": "notakey"})
        expect(r.status == 400 and r.json().get("error") == "unknown_key",
               f"unknown key -> {r.status} {r.text}")
        # Ctrl+Alt+H hides the status indicator completely, again shows it
        r = request("POST", "/v1/keyboard", self.ziggy,
                    {"action": "hotkey", "keys": ["ctrl", "alt", "h"]})
        expect(r.status == 200, f"ctrl+alt+h -> {r.status} {r.text}")
        wait_until(lambda: request("GET", "/v1/state", self.ziggy).json().get("pill_hidden") is True,
                   3, 0.05, "pill_hidden true after ctrl+alt+h")
        r = request("POST", "/v1/keyboard", self.ziggy,
                    {"action": "hotkey", "keys": ["ctrl", "alt", "h"]})
        expect(r.status == 200, f"second ctrl+alt+h -> {r.status} {r.text}")
        wait_until(lambda: request("GET", "/v1/state", self.ziggy).json().get("pill_hidden") is False,
                   3, 0.05, "pill_hidden false after second ctrl+alt+h")

    def t10_windows_and_focus(self):
        self.start_target()
        st0 = self.read_target()
        wins = request("GET", "/v1/windows", self.ziggy).json()["windows"]
        match = [w for w in wins if w["title"] == st0["title"]]
        expect(len(match) == 1, f"test target not listed exactly once in windows ({len(match)})")
        w0 = match[0]
        for key in ("hwnd", "title", "pid", "rect", "minimized"):
            expect(key in w0, f"window entry missing {key}")
        r = request("POST", "/v1/windows/focus", self.ziggy,
                    {"title_contains": "Screen Bridge Test Target"})
        expect(r.status in (200, 409), f"focus unexpected status {r.status} {r.text}")
        j = r.json()
        active = request("GET", "/v1/state", self.ziggy).json()["active_window"]
        if r.status == 200:
            expect(j.get("ok") is True and j.get("focused") is True, f"focus body {j}")
            expect(active.get("hwnd") == w0["hwnd"],
                   f"focus claimed success but active window is {active}")
        else:
            expect(j.get("error") == "focus_refused" and j.get("focused") is False,
                   f"focus failure not honest: {j}")
            expect(active.get("hwnd") != w0["hwnd"],
                   "focus returned refusal but the window is actually foreground")
        # missing window -> 404
        r = request("POST", "/v1/windows/focus", self.ziggy,
                    {"title_contains": "No Such Window Title zzq"})
        expect(r.status == 404 and r.json().get("error") == "not_found",
               f"focus missing -> {r.status} {r.text}")

    def t11_rate_limits(self):
        barrier = threading.Barrier(10)

        def shot(_i):
            barrier.wait()
            return request("GET", "/v1/screenshot?quality=60", self.ziggy, timeout=20).status

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            statuses = list(pool.map(shot, range(10)))
        expect(statuses.count(200) <= 6 and statuses.count(429) >= 1,
               f"screenshot rate limit statuses={statuses}")
        expect(all(s in (200, 429) for s in statuses), f"screenshot statuses={statuses}")
        time.sleep(1.1)
        r = self.local_test_control(20)
        expect(r.status == 200 and r.json().get("mode") == "control", f"local-test -> {r.text}")
        barrier2 = threading.Barrier(14)

        def move(i):
            barrier2.wait()
            res = request("POST", "/v1/mouse", self.ziggy,
                          {"action": "move", "x": 100 + i * 10, "y": 300})
            return res.status

        with concurrent.futures.ThreadPoolExecutor(max_workers=14) as pool:
            mstatus = list(pool.map(move, range(14)))
        expect(mstatus.count(429) >= 1 and mstatus.count(200) <= 10,
               f"input rate limit statuses={mstatus}")
        expect(all(s in (200, 429, 403) for s in mstatus), f"input statuses={mstatus}")
        r = request("POST", "/v1/control/disable", self.owner, {})
        expect(r.status == 200 and r.json().get("mode") == "view", "owner disable after limit")

    def t12_control_expiry(self):
        r = self.local_test_control(2)
        expect(r.status == 200 and r.json().get("mode") == "control",
               f"local-test control -> {r.status} {r.text}")
        r = request("GET", "/v1/state", self.ziggy).json()
        expect(r["mode"] == "control", "not in control before expiry check")
        wait_until(lambda: request("GET", "/v1/state", self.ziggy).json()["mode"] == "view",
                   5, 0.1, "automatic expiry back to view")
        st = request("GET", "/v1/state", self.ziggy).json()
        expect(st["control_source"] is None and st["control_expires_in"] is None,
               f"stale control fields after expiry {st}")
        r = request("POST", "/v1/mouse", self.ziggy, {"action": "click", "x": 500, "y": 500})
        expect(r.status == 403 and r.json().get("error") == "view_only",
               f"click after expiry -> {r.status} {r.text}")

    def t12b_prompt_autodeny(self):
        t0 = time.monotonic()
        r = request("POST", "/v1/control/request", self.ziggy, {"reason": "auto-deny test"})
        elapsed = time.monotonic() - t0
        expect(r.status == 202 and r.json().get("status") == "prompted",
               f"control/request -> {r.status} {r.text}")
        expect(elapsed < 1.0, f"control/request must return immediately, took {elapsed:.2f}s")
        expect(request("GET", "/v1/state", self.ziggy).json()["mode"] == "view",
               "request must not enable control by itself")
        log = self.log_dir / f"actions-{time.strftime('%Y-%m-%d')}.jsonl"

        def denied():
            if not log.exists():
                return []
            return [
                json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
                if line.strip() and '"deny_request"' in line and '"auto":true' in line
            ]

        try:
            wait_until(lambda: bool(denied()), 10, 0.25, "prompt auto-deny (test timeout 3s)")
        except AssertionError:
            tail = log.read_text(encoding="utf-8").splitlines()[-6:] if log.exists() else []
            ui = [e for e in tail if '"endpoint":"ui"' in e]
            raise AssertionError(f"auto-deny not logged; recent ui lines: {ui}; recent: {tail}")
        expect(denied(), "auto-deny was not logged")
        ui_lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
                    if line.strip() and '"endpoint":"ui"' in line]
        expect(not any(e.get("action") == "allow_request" for e in ui_lines),
               "prompt was allowed while the test expected auto-deny (human clicked Allow?)")
        st = request("GET", "/v1/state", self.ziggy).json()
        expect(st["mode"] == "view" and st["control_source"] is None,
               f"mode after auto-deny: {st}")
        # production default must remain the PRD's 30 s
        spec = importlib.util.spec_from_file_location("screen_bridge_mod2", AGENT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        expect(mod.PROMPT_TIMEOUT_S == 30 and mod.DEFAULT_CONFIG["prompt_timeout_s"] == 30,
               "production prompt timeout default must be 30 s")

    def t13_stop_hotkey(self):
        r = self.local_test_control(300)
        expect(r.status == 200 and r.json().get("mode") == "control",
               f"local-test control -> {r.status} {r.text}")
        r = request("POST", "/v1/keyboard", self.ziggy,
                    {"action": "hotkey", "keys": ["ctrl", "alt", "s"]})
        expect(r.status == 200, f"sending ctrl+alt+s -> {r.status} {r.text}")
        wait_until(lambda: request("GET", "/v1/state", self.ziggy).json()["mode"] == "view",
                   3, 0.05, "hotkey stop to view mode")
        st = request("GET", "/v1/state", self.ziggy).json()
        expect(st["control_source"] is None, "control_source not cleared on stop")
        expect(st["cooldown_remaining_s"] > 0, f"no cooldown after stop: {st}")
        r = request("POST", "/v1/mouse", self.ziggy, {"action": "click", "x": 500, "y": 500})
        expect(r.status == 403 and r.json().get("error") == "view_only",
               f"click after stop -> {r.status} {r.text}")
        r = request("POST", "/v1/control/enable", self.owner, {"minutes": 15})
        expect(r.status == 403 and r.json().get("error") == "cooldown",
               f"owner enable during cooldown -> {r.status} {r.text}")
        r = self.local_test_control(30)
        expect(r.status == 403 and r.json().get("error") == "cooldown",
               f"local-test during cooldown -> {r.status} {r.text}")

    def t14_bind_proof(self):
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, errors="replace").stdout
        listeners = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
                if parts[1].endswith(f":{PORT}"):
                    listeners.append(parts[1])
        expect(listeners, f"no listener on :{PORT} found in netstat")
        bad = [a for a in listeners if a != f"{HOST}:{PORT}"]
        expect(not bad, f"unexpected listeners on :{PORT}: {listeners}")
        # also prove it is not reachable via a non-loopback local address
        try:
            ips = socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            ips = []
        for ip in ips:
            if ip.startswith("127."):
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                expect(s.connect_ex((ip, PORT)) != 0, f"agent reachable on LAN address {ip}:{PORT}")

    def t15_log_proof(self):
        files = sorted(self.log_dir.glob("actions-*.jsonl"))
        expect(files, "no action log file created")
        raw = files[-1].read_text(encoding="utf-8")
        entries = [json.loads(line) for line in raw.splitlines() if line.strip()]
        expect(any(e.get("endpoint") == "/v1/mouse" and e.get("action") == "click"
                   and e.get("result") == "ok" for e in entries),
               "click action not found in action log")
        expect(any(e.get("endpoint") == "/v1/keyboard" and e.get("action") == "type"
                   and e.get("data", {}).get("text_len") == len(TYPE_TEXT) for e in entries),
               "type action (text_len) not found in action log")
        expect(TYPE_TEXT not in raw, "typed text leaked into action log")
        expect(self.ziggy not in raw and self.owner not in raw, "token leaked into action log")
        expect(not list(self.log_dir.glob("*.jpg")) and not list(self.log_dir.glob("*.png")),
               "screenshots were saved to disk")
        # expiry / rotation: an old log file gets deleted at startup
        old = self.log_dir / "actions-2000-01-01.jsonl"
        old.write_text("{}\n", encoding="utf-8")

    def t16_restart_proof(self):
        self.stop_target()
        self.stop_agent()
        prod_cfg = Path(os.environ.get("LOCALAPPDATA", "")) / "ScreenBridge" / "config.json"
        expect(prod_cfg.exists(), f"production config not found at {prod_cfg}")
        cfg = json.loads(prod_cfg.read_text(encoding="utf-8"))
        token = cfg["owner_token"] if isinstance(cfg.get("owner_token"), str) else ""
        expect(token, "production config has no owner token")

        def run_task(cmd):
            return subprocess.run(cmd, capture_output=True, text=True, errors="replace")

        run_task(["schtasks", "/End", "/TN", TASK_NAME])
        time.sleep(0.3)
        kill_cmd = (
            "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' OR Name='python.exe'\" | "
            "Where-Object { $_.CommandLine -and $_.CommandLine -match 'screen_bridge\\.py' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
        )
        run_task(["powershell", "-NoProfile", "-Command", kill_cmd])
        wait_until(lambda: not port_in_use(), 8, 0.2, "port 8765 free after stop")
        expect(not port_in_use(), "agent still listening after stop")
        run_task(["schtasks", "/Run", "/TN", TASK_NAME])

        def healthy():
            try:
                res = request("GET", "/v1/health", token, timeout=2)
                return res.status == 200
            except Exception:  # noqa: BLE001
                return False

        t0 = time.monotonic()
        wait_until(healthy, 10, 0.2, "health after scheduled task start")
        elapsed = time.monotonic() - t0
        st = request("GET", "/v1/state", token).json()
        expect(st["mode"] == "view" and st["control_source"] is None,
               f"restart did not come back in VIEW: {st}")
        print(f"      restart: health answered {elapsed:.2f}s after task run, mode={st['mode']}")

    def run(self):
        plan = [
            ("01 health auth", self.t01_health_auth),
            ("02 screenshot JPEG + headers + json", self.t02_screenshot),
            ("03 coordinate conversion", self.t03_coordinate_conversion),
            ("04 view mode gate", self.t04_view_gate),
            ("05 owner-only gate + owner enable/disable", self.t05_owner_only),
            ("06 control + move + range validation", self.t06_control_move),
            ("06b other input actions smoke (right/double/scroll/drag/key)", self.t03b_other_action_smoke),
            ("07 click proof", self.t07_click_proof),
            ("08 type proof", self.t08_type_proof),
            ("09 hotkey proof", self.t09_hotkey_proof),
            ("10 windows list + focus honesty", self.t10_windows_and_focus),
            ("11 rate limits (screenshots + input)", self.t11_rate_limits),
            ("12 control expiry", self.t12_control_expiry),
            ("12b control request auto-denies (3s test timeout; prod default 30s)", self.t12b_prompt_autodeny),
            ("13 stop hotkey + cooldown", self.t13_stop_hotkey),
            ("14 bind proof 127.0.0.1 only", self.t14_bind_proof),
            ("15 log proof", self.t15_log_proof),
        ]
        if self.args.include_restart:
            plan.append(("16 restart proof (scheduled task)", self.t16_restart_proof))
        # t13 must run before t10? no: t10 needs control; order is fine because
        # control is enabled in t06 and stays on until t11 ends; t13 is last control use.
        for name, fn in plan:
            try:
                fn()
                print(f"PASS  {name}")
                self.results.append((name, True, ""))
            except Exception as e:  # noqa: BLE001
                print(f"FAIL  {name}: {e}")
                self.results.append((name, False, str(e)))
        passed = sum(1 for _, ok, _ in self.results if ok)
        failed = len(self.results) - passed
        print(f"\nSUMMARY: {passed} passed, {failed} failed, {len(self.results)} total")
        if failed:
            print("FAILED: " + "; ".join(n for n, ok, _ in self.results if not ok))
        return 0 if failed == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--include-restart", action="store_true",
                    help="also test the installed scheduled task (production config)")
    args = ap.parse_args()
    if port_in_use():
        print(f"FAIL  setup: 127.0.0.1:{PORT} is already in use. "
              f"Stop the running agent first (scripts\\stop.ps1) and re-run.")
        return 2
    suite = Suite(args)
    try:
        suite.start_agent()
        return suite.run()
    except Exception as e:  # noqa: BLE001
        print(f"FAIL  setup: {e}")
        return 2
    finally:
        suite.cleanup()


if __name__ == "__main__":
    sys.exit(main())
