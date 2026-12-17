# PRD — Screen Bridge: Custom UI Connector for Ziggy

**Owner:** Megah (boss — final call on everything)
**Builder:** Megah's coding agent (OpenCode on his PC)
**Client:** Ziggy (Muse) — the only remote user of this connector
**Date:** 2026-12-16
**Status:** Ready to build. Decisions in this PRD are locked; do not re-ask them. If a locked decision proves impossible on the machine, stop, report the exact error, and wait for Megah.

---

## 1. Problem

Ziggy can already run commands on Megah's PC over SSH/Tailscale and launch apps visibly, but Ziggy **cannot see the screen or move the cursor**. Anything visual (clicking through a GUI, checking what an app actually shows, fixing a dialog) forces Megah to screenshot and courier steps from his phone. That loop is the thing being killed.

## 2. Goal

A small local agent on Megah's PC that lets Ziggy, over the private tailnet only:

1. **See** the screen — on-demand screenshot + cursor position + active window.
2. **Act** — move/click/drag/scroll the real cursor (visible to Megah), type, send hotkeys.
3. **Verify** — screenshot again after every action. Screenshot → act → screenshot is the loop; never click blind.
4. **Megah's own remote (APK)** — an Android app so Megah himself can see his PC screen live from his phone and control cursor/keyboard by touch, over the same tailnet API (§13).

Success = Megah gives an order from his phone ("open X and click Y"), watches his cursor do it, and Ziggy proves the result with a screenshot. No screenshots couriered by Megah.

## 3. Non-goals (do not build)

- No video streaming / remote-desktop client (RustDesk/VNC clone). On-demand stills only.
- No public-internet access, no cloud server, no third-party account.
- No multi-user, no sharing, no iOS app, no Play Store release. The Android APK (§13) is sideloaded for Megah only.
- No control of UAC secure desktop, lock screen, or login screen (Windows blocks this; Megah handles those).
- No typing of passwords/2FA/payment details by Ziggy — enforced by workflow rule, and the agent must never log typed text (see §9).
- No AI/model inside the agent. The agent is dumb hands and eyes; Ziggy is the brain.

## 4. Verified environment (checked on the PC, 2026-12-16)

| Fact | Value |
|---|---|
| PC | <your-pc>, Windows 10 build 19042, user `Admin`, interactive session 1 |
| CPU / RAM / disk | Intel Pentium G2030 (dual-core), 8 GB RAM, spinning HDD — **performance budget is real** |
| Screen | Single monitor, 1024×768, primary |
| Python | 3.14.2 on PATH; Pillow (PIL), FastAPI, Flask, OpenCV, NumPy already installed |
| Not installed | `mss`, `pyautogui`, `pystray` — do not require them |
| Network | Tailscale connected; MagicDNS name `<your-pc>.<your-tailnet>.ts.net`; no `tailscale serve` mapping exists (OpenClaw/Hermes wiped 2026-12-16 evening at Megah's order; do not recreate them) |
| Existing access | SSH key-only, firewall restricted to Tailscale range; scheduled-task pattern already proven for launching GUI apps in session 1 (e.g. `ZiggyOpenOpenCode`) |

## 5. Architecture

```
Megah (phone, WhatsApp) ──orders──▶ Ziggy (Muse VM)
                                      │  HTTPS, tailnet only, Bearer key
                                      ▼
                          Tailscale Serve (https://<your-pc>.<your-tailnet>.ts.net:8443)
                                      │  forwards to 127.0.0.1 only
                                      ▼
                          Screen Bridge agent (Python, session 1, Megah's PC)
                            ├─ screenshot (Pillow ImageGrab → JPEG)
                            ├─ mouse/keyboard (ctypes Win32 SendInput / SetCursorPos)
                            ├─ window list/focus (ctypes EnumWindows / SetForegroundWindow)
                            └─ status pill UI (tkinter, always on top): VIEW / CONTROL / STOP
```

Locked choices:

- **Language/deps:** Python 3.14, standard library + Pillow only. HTTP via `http.server.ThreadingHTTPServer`. No FastAPI/Flask (heavier, no benefit here), no Electron, no pyautogui.
- **Bind:** `127.0.0.1:8765` only. Never `0.0.0.0`. Remote reachability comes solely from `tailscale serve --https=8443` forwarding to localhost (verify exact flag syntax with `tailscale serve --help` on the PC before scripting it; no serve mapping exists after the 2026-12-16 wipe, so 8443 is free — keep 8443 as designed, do not use 443).
- **Process model:** one process. tkinter mainloop owns the status pill; HTTP server runs in a daemon thread; all input injection happens on the agent thread, never from SSH session 0. Launched at logon by a scheduled task with Interactive logon type (same pattern as `ZiggyOpenOpenCode`), so it lives in session 1 where the desktop is.
- **DPI:** call `SetProcessDpiAwareness(2)` (per-monitor) at startup before any capture/input, so coordinates are physical pixels.
- **Coordinates:** API uses normalized integers **0–1000 on both axes** (matches how Ziggy locates elements in screenshots). Conversion: `px = round(x / 1000 * (screen_w - 1))`, same for y. Responses report both normalized and pixel values.

## 6. Project layout

Build in `D:\projects\screen-bridge\` (drive D for space; this PRD lives in `Desktop\Ziggy\Screen-Bridge\` for Megah. Note: `D:\OpenClaw` was wiped 2026-12-16 — never recreate it):

```
screen-bridge\
  PRD.md                  (copy of this file)
  README.md               (install, start/stop, how Megah toggles control, how to revoke)
  agent\
    screen_bridge.py      (the agent — single file preferred, split only if >~900 lines)
    config.example.json   (no secrets)
  scripts\
    install.ps1           (idempotent: folders, token generation, scheduled task, tailscale serve, firewall check)
    uninstall.ps1         (removes task + serve mapping; asks before deleting config/logs)
    start.ps1 / stop.ps1
  android\                (Kotlin APK, §13; keystore OUTSIDE repo, backed up)
  tests\
    test_api.py           (runnable acceptance tests, §11)
    click_target.py       (tkinter test window with a button + text field for click/type proof)
  logs\                   (created at runtime, gitignored)
```

Runtime config + token live **outside** the repo: `%LOCALAPPDATA%\ScreenBridge\config.json`, ACL restricted to `Admin`. The token is generated by `install.ps1` (32+ random bytes, hex), shown **once** to Megah on screen for entry into Ziggy's secure storage — never in chat, never in the repo, never in logs.

## 7. Modes and the control gate (core safety design)

Two modes, shown on the status pill at all times:

- **VIEW** (default at every start): screenshot, state, window list allowed. All mouse/keyboard/focus calls return `403 {"error":"view_only"}`.
- **CONTROL**: input allowed. Pill turns red and reads `ZIGGY CONTROLS — Ctrl+Alt+S to stop`.

Rules:

1. Mode can only change by **Megah**: locally (pill click, hotkey, on-screen prompt approval) or from his APK with the separate **owner token** (§13). **Ziggy's token can never enable control** — there is no API for it. `POST /v1/control/request` (Ziggy token) only pops a prompt on the PC ("Ziggy requests control — Allow 15 min / Deny"); Megah's click decides. Prompt auto-denies after 30 s. Two tokens, generated and stored the same way (§6): `ziggy_token` (view + input only while CONTROL is already on) and `owner_token` (Megah's APK only; additionally may enable/disable control). The agent must reject owner-only endpoints for the Ziggy token with `403 {"error":"owner_only"}` — test this.
2. CONTROL auto-expires back to VIEW after **15 minutes** (configurable locally) or on stop hotkey, whichever first.
3. **Stop hotkey `Ctrl+Alt+S`**: instantly drops to VIEW and rejects input for 60 s (cooldown), even if a request is in flight. Implement via `RegisterHotKey` or a `GetAsyncKeyState` polling thread — whichever proves reliable; test it.
4. Every input action is written to the action log (§9) before/after execution with result.

## 8. API specification

Base: `https://<your-pc>.<your-tailnet>.ts.net:8443` (via Serve) → `http://127.0.0.1:8765` locally.
Auth on **every** endpoint except none: header `Authorization: Bearer <token>`. Missing/wrong → `401`. Compare with `hmac.compare_digest`.
All JSON responses include `"ok": true/false`. Errors: `{"ok": false, "error": "<code>", "detail": "..."}` with correct HTTP status.

| Endpoint | Method | Mode | Purpose |
|---|---|---|---|
| `/v1/health` | GET | any | `{"ok":true,"version":"1.0.0","mode":"view","uptime_s":...}` |
| `/v1/state` | GET | any | screen size, cursor (normalized + px), active window title + pid, mode, control expires-in |
| `/v1/screenshot` | GET | any | JPEG body (`image/jpeg`), headers `X-Screen-Width`, `X-Screen-Height`, `X-Cursor-X`, `X-Cursor-Y`, `X-Mode`, `X-Timestamp`. Query: `?quality=70` (40–90, default 70), `?format=json` returns `{"ok":true,"jpeg_base64":"...", ...state}` for testing |
| `/v1/mouse` | POST | control | body `{"action":"move\|click\|double_click\|right_click\|drag\|scroll","x":0-1000,"y":0-1000,"to_x":..,"to_y":..,"scroll_dy":..,"button":"left"}`. Drag uses x,y → to_x,to_y with stepped movement (~20 steps, 10 ms apart) so apps register it. Scroll: positive = up, in wheel notches |
| `/v1/keyboard` | POST | control | body `{"action":"type\|hotkey\|key","text":"...","keys":["ctrl","s"],"key":"enter"}`. Type via `SendInput` Unicode events (layout-independent), max 2000 chars/request. Hotkey: press in order, release in reverse. Support named keys: enter, esc, tab, space, backspace, delete, arrows, home/end, pageup/pagedown, f1–f12, ctrl/alt/shift/win |
| `/v1/windows` | GET | any | list visible top-level windows: `[{"hwnd":..,"title":"..","pid":..,"rect":[l,t,r,b],"minimized":bool}]` |
| `/v1/windows/focus` | POST | control | body `{"hwnd":..}` or `{"title_contains":".."}` → restore if minimized + `SetForegroundWindow`; report success honestly (Windows foreground rules may refuse — return actual result, never fake it) |
| `/v1/control/request` | POST | any | body `{"reason":"short text shown to Megah"}` → shows local prompt; returns `202 {"ok":true,"status":"prompted"}` immediately; Ziggy polls `/v1/state` for mode change |
| `/v1/control/enable` | POST | owner token only | body `{"minutes":15}` (5–60) → CONTROL on, pill red, expiry set. Ziggy token → `403 owner_only` |
| `/v1/control/disable` | POST | owner token only | → back to VIEW immediately. Ziggy token → `403 owner_only` (Ziggy stopping is done by Megah: pill, hotkey, APK, or expiry) |

Input implementation notes:

- Mouse move: `SetCursorPos`. Clicks/scroll/keys: `SendInput` with correct `INPUT` structures via ctypes. Define structs carefully for 64-bit; test on the machine, do not assume.
- After a click/type, wait 150 ms before responding so the follow-up screenshot shows the settled UI. Response includes new cursor position.
- Reject out-of-range coordinates with `400`, never clamp silently.
- Rate limit: max 10 input requests/second, max 6 screenshots/second (APK live view polls up to 5 fps, §13) → `429` beyond that. Protects the Pentium and prevents runaway loops. Screenshot handler must reuse the last frame if a capture is already in progress (no parallel captures piling up).

## 9. Logging and privacy

- Action log: `%LOCALAPPDATA%\ScreenBridge\logs\actions-YYYY-MM-DD.jsonl`, one line per API call: timestamp, endpoint, action, coordinates, result, mode. **Never log typed text or clipboard content** — log `text_len` only. Hotkeys may be logged by name.
- Screenshots are **not saved** by the agent. They exist in memory and in the HTTP response only.
- Log rotation: delete logs older than 14 days at startup.
- Token never appears in logs, errors, or `/v1/state`.

## 10. Performance budget (Pentium G2030, HDD)

- Idle: <1% CPU, <80 MB RAM. No polling loops faster than 10 Hz (hotkey watcher excepted, and it must sleep).
- Screenshot at native 1024×768, quality 70: target <250 ms and <200 KB on this machine; measure and report actuals in the build report.
- Agent start to `/v1/health` answering: <5 s after logon task fires.
- If a budget is missed, report the measured number — do not quietly ship it.

## 11. Acceptance tests (commands are the proof)

`tests\test_api.py` must run against the local agent and print PASS/FAIL per test, exit non-zero on any failure. Minimum set:

1. Health without token → 401; with token → 200.
2. Screenshot: JPEG magic bytes, dimensions 1024×768, headers present.
3. Coordinate conversion unit tests (0,0 → 0,0; 1000,1000 → 1023,767; 500,500 → 512,384 ±1).
4. VIEW mode: mouse click → 403 `view_only`.
5. CONTROL mode (test script prompts Megah / or a `--local-test` flag that only works from 127.0.0.1 **and** only when a local config flag `allow_local_test_control` is true, default false): move to 100,100 → `/v1/state` cursor matches ±2 normalized units.
6. Click proof: open `tests\click_target.py`, screenshot, click its button by coordinates, button label changes to `CLICKED n=1`, screenshot proves it.
7. Type proof: focus the test text field, type `screen bridge works`, field content verified via screenshot (and the test window writes its field content to a temp file the test reads — belt and braces).
8. Hotkey proof: `ctrl+a` in the test field selects text (screenshot or temp-file state).
9. Stop hotkey: during CONTROL, simulate/press `Ctrl+Alt+S` → mode VIEW, next click → 403. (If simulating the hotkey from the test is unreliable, this becomes a manual test with Megah pressing it — say so in the report, do not fake a pass.)
10. Control expiry: set expiry to 5 s in test config → mode returns to VIEW on its own.
11. Restart proof: stop agent, run scheduled task, health answers; mode is VIEW after restart (never restarts into CONTROL).
12. Bind proof: agent socket listens on 127.0.0.1:8765 only (`netstat -ano` output in report); no 0.0.0.0 listener.
13. Log proof: after tests, action log exists, contains the click, and does **not** contain the typed string.

## 12. Build phases

- **Phase 1 — Eyes:** agent skeleton, auth, health/state/screenshot, status pill (VIEW only), install/start/stop scripts, tests 1–3, 12. Demo: Ziggy screenshots Megah's desktop from the tailnet.
- **Phase 2 — Hands:** mouse + keyboard + control gate (pill toggle, request prompt, hotkey, expiry), action log, tests 4–10, 13. Demo: click + type proof in the test window, Megah watching the cursor.
- **Phase 3 — Polish:** windows list/focus, scheduled-task-at-logon + restart proof (test 11), README, token rotation documented (`install.ps1 -RotateToken`), measured performance numbers in README.
- **Phase 4 — Megah's APK:** Android remote per §13 (live view, touch control, keyboard, owner-token control gate), signed release APK sideloaded on Megah's phone, proof on the real phone.
- **Phase 5 — Ziggy side (not the coding agent's job):** register as Muse custom connector `custom.pc-screen` (host = MagicDNS name, API-key Bearer via secure storage), helper script for screenshot/act/verify. Listed here so the API contract above is understood as frozen once Phase 1 ships; changes after that need Megah's approval.

Ship each phase working before starting the next. If something doesn't work, leave it, report it, move to the next item — no retry loops burning quota.

## 13. Android APK — Megah's phone remote

Megah wants to see what is happening on his PC from his phone and control it himself. Same agent, same API, same tailnet — the APK is a second client, not a second system.

### 13.1 Stack and distribution

- **Native Kotlin, single activity**, no account, no analytics, no third-party SDKs. Minimum Android 10 (API 29) unless Megah's phone needs lower — confirm his Android version before building.
- Project in `D:\projects\screen-bridge\android\`. Signed **release** APK, sideloaded (no Play Store). Signing keystore generated once, stored outside the repo, **backed up** — losing it means updates cannot install over the old app (same lesson as his other APKs). Version name/code bumped every build; force-update check is out of scope.
- Phone joins the tailnet with the official Tailscale Android app (Megah signs in himself). APK talks only to `https://<your-pc>.<your-tailnet>.ts.net:8443`. No cleartext HTTP, no hardcoded IP.
- First-run setup screen: paste/scan the **owner token** once (shown on PC by `install.ps1`; a QR code on the PC screen is the nice path — agent pill menu "Show phone QR" rendering the token+URL, optional if time is tight, paste must work regardless). Token stored encrypted with Android Keystore; never in plain SharedPreferences, never logged.

### 13.2 Features

1. **Live view:** polls `/v1/screenshot` adaptively — up to 5 fps on Wi-Fi, 2 fps on mobile data, 1 fps data-saver toggle; quality 60. Polling stops completely when the app is backgrounded (battery + PC CPU). Connection state always visible: `CONNECTED / PC OFFLINE / VIEW ONLY / YOU CONTROL / ZIGGY CONTROLS` (from `/v1/state` mode + who enabled it — agent tracks `control_source: local|owner|request`).
2. **Zoom/pan:** pinch to zoom into the 1024×768 frame, drag to pan while zoomed, double-tap to reset fit. Coordinates must map correctly at every zoom level — test at 1× and 2.5×.
3. **Touch control, two modes (toggle in app):**
   - *Direct:* tap = click at that point; long-press = right-click; two-finger tap = right-click; drag = drag; two-finger vertical swipe = scroll.
   - *Trackpad:* drag moves the cursor without clicking; tap = click; two-finger tap = right-click; two-finger swipe = scroll; press-and-hold then drag = drag with button held.
4. **Keyboard:** phone keyboard sends text via `/v1/keyboard` type; special-keys row: Esc, Tab, Ctrl, Alt, Win, arrows, Enter, Backspace. Ctrl/Alt/Win act as sticky modifiers for the next key.
5. **Control gate:** big `TAKE CONTROL` / `RELEASE` button using owner-token `/v1/control/enable|disable`, with duration picker (15/30/60 min). Biometric or phone-PIN confirmation before enabling (default on, can be turned off in app settings by Megah). When Ziggy is in control, app shows it and Megah can kill it instantly with RELEASE.
6. **Windows:** list from `/v1/windows`, tap to focus (control mode required, same as API).
7. **Offline honesty:** PC off / agent down / Tailscale off each show a distinct plain message with the fix ("PC is off or asleep", "Tailscale not connected on phone"), never a spinner forever. Wake-on-LAN is a non-goal for v1 (needs BIOS/router setup).

### 13.3 APK acceptance tests (on Megah's real phone, proof = screen recording or photos + agent log)

1. Fresh install → setup with owner token → live desktop visible within 5 s of opening.
2. Direct tap clicks the test-window button (§11 test 6 target); label changes; visible in app and on PC.
3. Trackpad drag moves cursor smoothly; tap clicks; two-finger scroll scrolls a long page.
4. Keyboard: type a sentence into the test field; Ctrl+A selects it; Esc works.
5. Zoom 2.5× then tap a small target — click lands where tapped (test window reports click coordinates).
6. TAKE CONTROL from phone → PC pill turns red; RELEASE → pill back to VIEW, further taps do nothing.
7. Ziggy token calling `/v1/control/enable` → 403 `owner_only` (API test, §11 addendum).
8. Background the app for 1 minute → agent log shows zero screenshot requests in that minute.
9. Turn phone Tailscale off → app shows the Tailscale message within 10 s, recovers when back on.
10. Token storage: `adb`/backup inspection or code review shows Keystore encryption, no plaintext token in app storage.

### 13.4 UI quality

Phone-first, crafted, not AI-generic: dark, calm, one accent colour, big touch targets, status always readable at a glance. No gradients, no emoji icons, no template SaaS look. Megah's UI rule applies in full.

## 14. Risks and honest limits

- **UAC / secure desktop / lock screen:** agent sees black or nothing and input does nothing there. Detect and report `{"error":"secure_desktop"}` if capture returns an all-black frame while a UAC prompt is likely; at minimum, never claim success there.
- **Elevated (admin) windows:** a non-elevated agent cannot inject input into elevated windows (Windows UIPI). Agent runs non-elevated by design; report failure honestly when a click has no effect.
- **Foreground focus rules:** `SetForegroundWindow` may be refused; return the real result.
- **Token leak = full screen+input access** for anyone also on the tailnet; owner-token leak (lost phone) additionally allows enabling control — mitigations: Keystore + biometric gate in the APK, token rotation in `install.ps1 -RotateToken` revokes both tokens immediately. Mitigations: tailnet-only, VIEW default, local control gate, rotation path, uninstall script. This is why control can never be enabled remotely.
- **Tailscale Serve HTTPS** requires HTTPS certificates enabled on the tailnet (verify on the PC during install; the old OpenClaw serve mapping was removed in the 2026-12-16 wipe).

## 15. Rules for the builder

1. Megah is boss: plan → his go → build → proof. Push/deploy/publish only on his explicit approval. Nothing in this project goes public.
2. Secrets never in repo, chat, logs, or screenshots. Token generated locally, entered by Megah into secure storage himself.
3. Verify against the real thing: every "done" claim backed by a command output or screenshot from §11. The agent's word counts for nothing.
4. UI quality: the status pill must look crafted, not AI-generic — small, clean, readable at 1024×768, no gradients/emoji icons. Text labels: `VIEW ONLY` / `ZIGGY CONTROLS`.
5. Keep it light: stdlib + Pillow only; any new dependency needs Megah's approval with a reason.
6. Report format per phase: what was built, test output (pass/fail counts), measured performance, what is **not** done or not proven, exact next step. Short and plain.

## 16. Definition of done (v1)

All §11 tests pass or are explicitly listed as manual/not-proven with reason; agent auto-starts at logon in VIEW; Megah can stop control three ways (pill, hotkey, expiry); Ziggy has taken a real screenshot through the tailnet HTTPS address and, in CONTROL with Megah watching, clicked the test button and typed into the test field; README lets Megah install, rotate the tokens, and uninstall without help. APK (§13) installed on Megah's phone: he can open it, see his desktop live, take control, click and type by touch, and release control — proven on the real phone per §13.3.
