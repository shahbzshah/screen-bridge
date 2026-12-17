# Screen Bridge

Local eyes + hands for Ziggy on a Windows PC. The agent serves screenshots,
cursor/keyboard input and window control on `127.0.0.1:8765`, reachable only
through Tailscale Serve at `https://<magicdns-name>:8443` with a Bearer token.

## Portable v2 — run on any PC (one-time run)

Copy **`dist\ScreenBridgeSetup.exe`** to any Windows PC and double-click it.
That is the whole install:

1. Click **Install**. The standalone agent (`ScreenBridgeAgent.exe`, built with
   PyInstaller) is embedded in the setup — **no Python or Pillow needed** on
   the target PC.
2. If Tailscale is missing, setup offers to download and install the official
   Tailscale installer. If Tailscale is installed but not logged in, setup
   opens the sign-in and waits. **Logging into Tailscale is the only manual
   step** (same account as your other devices).
3. Setup registers the logon task, maps Tailscale Serve `:8443 -> 127.0.0.1:8765`,
   starts the agent in VIEW ONLY, and shows the real connection address
   (`https://<magicdns-name>:8443`) plus the Ziggy/owner tokens with Copy
   buttons. Give the address + Ziggy token to Muse; owner token goes only
   into the phone APK.
4. If the Tailscale step could not finish, the window says exactly what is
   missing and shows a **Retry Tailscale** button — the agent is already
   installed locally either way.

Updating: run a newer `ScreenBridgeSetup.exe` and click Install — existing
tokens/config are kept byte-identical.

Rebuild everything with one command (build PC needs Python 3.10+ with Pillow;
PyInstaller is installed automatically if missing):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_portable.ps1
```

Status: **v2.0.0 portable** (standalone agent exe + guided Tailscale).
Phases 1–3 built, installed and proven (see [Proof](#proof)).
Phase 4 (Android APK) is **not built** — see [Not done](#not-done--manual).

> Build location: the PRD names `D:\projects\screen-bridge\`. This session is
> hard-bounded to `C:\Users\Admin\Desktop\Ziggy\Screen-Bridge\`, so the project
> lives here instead. Everything else follows the PRD.

## Layout

```
PRD.md                     product spec
README.md                  this file
agent\screen_bridge.py     the agent (single file)
agent\config.example.json  config shape, no secrets
installer\ScreenBridgeInstaller.cs  Windows installer source (C# WinForms, .NET 4.x)
scripts\build_portable.ps1  v2 build: PyInstaller agent exe + csc installer -> dist\ScreenBridgeSetup.exe
scripts\build_installer.ps1 v1 build (embeds .py, needs Python on target) - superseded
dist\ScreenBridgeSetup.exe the Windows installer (build output, not committed)
scripts\install.ps1        idempotent script install / -RotateToken / -ShowTokens
scripts\start.ps1          start via scheduled task, wait for health
scripts\stop.ps1           stop task + agent process
scripts\uninstall.ps1      remove task + Serve mapping, asks before deleting data
tests\test_api.py          acceptance tests (PASS/FAIL per test)
tests\click_target.py      test window for click/type/Ctrl+A proof
tests\measure_perf.py      screenshot latency/size benchmark
memory\                    project notes for future sessions
```

Runtime data lives **outside** the repo in `%LOCALAPPDATA%\ScreenBridge\`:
`config.json` (tokens, ACL: current user/SYSTEM/Administrators only) and
`logs\actions-YYYY-MM-DD.jsonl` (14-day retention, deleted at startup).
Screenshots are never written to disk.

## Windows installer (`dist\ScreenBridgeSetup.exe`)

Double-click `dist\ScreenBridgeSetup.exe` for the GUI installer. It is one
self-contained executable (compiled with Windows' built-in .NET Framework
`csc.exe`) with the standalone agent exe embedded inside.
Requirement on the PC: **none** — no Python, no Pillow. Tailscale is
downloaded/guided by setup if missing (login is the one manual step).

What the installer does (same as `install.ps1`, no console needed):

- installs the agent + a copy of itself into `%LOCALAPPDATA%\ScreenBridge\app\`;
- generates `ziggy_token` / `owner_token` on first install (or keeps the
  existing `config.json` and tokens on update), locks ACLs to the current
  user/SYSTEM/Administrators;
- registers the logon task `ScreenBridgeAgent` (AtLogOn, InteractiveToken,
  `ScreenBridgeAgent.exe`), maps Tailscale Serve `:8443 → 127.0.0.1:8765`, starts the
  agent and waits for `/v1/health` (VIEW ONLY);
- adds Start Menu shortcuts (`Screen Bridge Setup`, `Uninstall Screen Bridge`)
  and an **Apps & Features** entry (`Screen Bridge 2.0.0`, uninstall string
  `ScreenBridgeSetup.exe /uninstall`);
- after install the window expands to a **Tokens** panel with `Copy` buttons
  (`Ziggy token` → Muse secure storage, `Owner token` → phone APK only).
  Tokens are never written to logs or installer output;
- buttons **Stop** (end task + kill agent process, waits for port to close) and
  **Run** (start the task, wait for `/v1/health` in VIEW ONLY) manage the agent
  without scripts;
- checkbox **Hide the status indicator completely (Ctrl+Alt+H shows it again)**
  is applied on install/update via the owner-only `/v1/pill` endpoint.

Silent switches: `/hide-pill` or `/show-pill` set indicator visibility;
without them a silent update keeps the current setting.

Silent / scripted use:

```powershell
Start-Process dist\ScreenBridgeSetup.exe "/silent" -Wait            # install or update (keeps tokens)
Start-Process dist\ScreenBridgeSetup.exe "/silent /rotate" -Wait   # rotate both tokens
Start-Process dist\ScreenBridgeSetup.exe "/silent /uninstall" -Wait              # remove app, keep tokens/config/logs
Start-Process dist\ScreenBridgeSetup.exe "/silent /uninstall /delete-data" -Wait # remove everything
```

Build it again after changing the agent:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_portable.ps1
```

Verified on this PC: silent install → health 1.05 s VIEW ONLY; second
install keeps `config.json` byte-identical; `/silent /uninstall` removed task,
listener, app folder, shortcuts, registry entry while keeping config; `/silent`
reinstall restored a healthy agent through Serve HTTPS with the same tokens;
GUI window and token panel checked visually.

## Install / start / stop (PowerShell scripts)

```powershell
# already installed; re-run any time (idempotent):
powershell -ExecutionPolicy Bypass -File scripts\install.ps1

# show the two tokens ONCE in your own console (only way to read them):
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -ShowTokens

# start / stop:
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
```

What `install.ps1` does: creates `%LOCALAPPDATA%\ScreenBridge`, generates
`ziggy_token` and `owner_token` (32 random bytes hex each) if missing, locks
down the ACL, registers scheduled task `ScreenBridgeAgent` (AtLogOn,
Interactive logon, `pythonw.exe`, runs in session 1 where the desktop is),
maps `tailscale serve --bg --https=8443 http://127.0.0.1:8765`, reports
firewall profiles (no inbound rule is needed or added — the agent binds
loopback only), restarts the agent and waits for health.

`-RotateToken` regenerates **both** tokens, rewrites the config, restarts the
agent. Old tokens stop working immediately. Update Ziggy's connector secret
and the APK after rotating.

## Control gate (the safety design)

- **VIEW** is the default at every start: screenshots, state, windows list.
  Every input call returns `403 {"error":"view_only"}`.
- **CONTROL** can be enabled only by Megah, never by Ziggy's token:
  - Click the **VIEW ONLY** pill (bottom-right, always on top) → confirm
    "Enable control for 15 min?". While CONTROL is on the pill collapses to a
    compact red dot with no label (Ctrl+Alt+S still stops instantly; click the
    red dot → confirm stop). The pill can be **dragged anywhere on screen**
    (grab it with the left mouse button; a move of 5+ px drags it, a plain
    click opens the dialog; position is clamped to the screen and kept for the
    running session).
  - **Hide the indicator completely:** `Ctrl+Alt+H` toggles the pill/dot
    on/off at any time, or tick the installer checkbox, or use the owner-only
    `POST /v1/pill {"hidden":true|false}`. Hidden means nothing is drawn on
    screen at all; the state persists in `config.json` (`pill_hidden`) across
    restarts. Request prompts and dialogs still appear while hidden; stop
    hotkey and owner API still work.
  - Ziggy asks via `POST /v1/control/request {"reason":"..."}` → a prompt appears
    on the PC (`Allow 15 min` / `Deny`, auto-denies after 30 s; config
    `prompt_timeout_s` overrides it for tests). Buttons ignore keyboard focus
    so stray typing cannot approve it.
  - Megah's phone/APK (or any script holding the **owner token**):
    `POST /v1/control/enable {"minutes":5..60}` / `POST /v1/control/disable`.
- **Stop hotkey `Ctrl+Alt+S`** (RegisterHotKey, polling fallback): drops to VIEW
  instantly and blocks input for 60 s (cooldown). During cooldown input returns
  `403 view_only` (with `cooldown_remaining_s`) and enabling returns
  `403 cooldown`. The pill stop also starts cooldown; expiry and owner disable
  do not.
- CONTROL auto-expires to VIEW after `control_minutes` (default 15).
- `state.control_source` is `local | owner | request` while in CONTROL.
- `POST /v1/control/local-test {"seconds":n}` exists **only** for the test
  suite: requires config `allow_local_test_control: true` (default false in
  production), a loopback peer, and rejects any request carrying `Tailscale-*`
  proxy headers (so it can never be used through Serve).

## API quick reference

Base `https://<your-pc>.<your-tailnet>.ts.net:8443`. Every endpoint needs
`Authorization: Bearer <token>`; missing/wrong → `401`. All JSON responses have
`"ok": true|false`; errors are `{"ok":false,"error":"code","detail":"..."}`.

| Endpoint | Method | Token / mode | Notes |
|---|---|---|---|
| `/v1/health` | GET | any | `ok, version, mode, uptime_s` |
| `/v1/state` | GET | any | `mode, control_source, control_expires_in, cooldown_remaining_s, screen{width,height}, cursor{x,y,px_x,px_y}, active_window{hwnd,title,pid}` |
| `/v1/screenshot` | GET | any | JPEG; `?quality=40..90` (70), `?format=json` → `jpeg_base64` + state fields. Headers: `X-Screen-Width/Height`, `X-Cursor-X/Y` (px), `X-Mode`, `X-Timestamp`. 503 `secure_desktop` on all-black capture. |
| `/v1/windows` | GET | any | `{"ok":true,"windows":[{hwnd,title,pid,rect:[l,t,r,b],minimized}]}` |
| `/v1/windows/focus` | POST | control | `{"hwnd":..}` or `{"title_contains":".."}`; restores if minimized; verifies `GetForegroundWindow`; returns 200 `{focused:true}` or 409 `focus_refused` honestly. |
| `/v1/mouse` | POST | control | `{"action":"move\|click\|double_click\|right_click\|drag\|scroll","x":0-1000,"y":0-1000,"to_x","to_y","scroll_dy","button":"left\|right\|middle"}`. Scroll positive = up, in notches. Drag = 20 steps, 10 ms apart. Out-of-range → 400 (never clamped). |
| `/v1/keyboard` | POST | control | `{"action":"type","text":".."}` (≤2000 chars, Unicode SendInput), `{"action":"hotkey","keys":["ctrl","s"]}` (press in order, release reverse), `{"action":"key","key":"enter"}`. Named keys: enter esc tab space backspace delete insert arrows home end pageup pagedown f1–f12 ctrl alt shift win caps lock etc.; single characters allowed. |
| `/v1/control/request` | POST | any | `{"reason":"short text"}` → `202 {"ok":true,"status":"prompted"}` immediately; 409 `already_control`; 403 `cooldown`. |
| `/v1/control/enable` | POST | **owner only** | `{"minutes":5..60}`; ziggy token → `403 owner_only`. |
| `/v1/control/disable` | POST | **owner only** | ziggy token → `403 owner_only`. |
| `/v1/pill` | POST | **owner only** | `{"hidden":true\|false}` hides/shows the status indicator completely (`state.pill_hidden`, persisted in config). ziggy token → `403 owner_only`. |

Coordinates are normalized 0–1000 on both axes:
`px = round(x/1000*(screen_w-1))`; responses include normalized and pixel
values. After every input action the agent waits 150 ms before responding.
Rate limits: 10 input requests/s and 6 screenshots/s (429 `rate_limited`).
Concurrent screenshot requests reuse the frame already being captured.

**Input reliability:** the cursor is moved only with `SendInput`
(`MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE`), never `SetCursorPos`. Every move
is verified with `GetCursorPos` (one retry, ±1 px) and a click/right-click/
double-click/drag never fires unless the cursor actually landed — a failed
move returns `500 input_failed` with a `detail` saying where the cursor was
wanted and where it ended up. Input sequences are serialized (one at a time)
so concurrent requests cannot steal each other's cursor. Before injecting any
input the agent checks that its thread is on the active input desktop; during
the lock screen or a UAC secure desktop it returns
`503 {"error":"secure_desktop","detail":"input not delivered: ..."}` instead
of a false `ok`. Keyboard: Unicode `SendInput` for `type`, VK presses for
`hotkey`/`key` (held 20–30 ms for slow apps).

Action log lines (`logs\actions-YYYY-MM-DD.jsonl`): ts, endpoint, method,
role, mode, action, data, result (+ begin/result pair for input actions).
Typed text is **never** logged — only `text_len`; hotkeys by key name. Tokens
never appear in logs, errors, state or agent.log.

## Uninstall

```powershell
powershell -ExecutionPolicy Bypass -File scripts\uninstall.ps1
```

Stops the agent, removes scheduled task `ScreenBridgeAgent`, clears the
`https:8443` Serve mapping, then asks before deleting
`%LOCALAPPDATA%\ScreenBridge` (pass `-Yes` to skip the prompt).

## Tests

```powershell
# stop production first (port 8765 is used by the test agent):
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1
python tests\test_api.py                     # 17 tests, throwaway test config
python tests\test_api.py --include-restart   # + scheduled-task restart proof
python tests\measure_perf.py                 # benchmarks against running agent
```

The test agent uses a temp config (`allow_local_test_control: true`,
`prompt_timeout_s: 3`), its own temp log dir and fresh tokens; production
config/tokens are untouched. If someone clicks **Allow** on the prompt during
test 12b the test fails explicitly with "human clicked Allow?" rather than
passing falsely — don't touch the prompt while the suite runs.

## Proof

Last run on this PC (2026-12-16), `python tests\test_api.py --include-restart`:

```
PASS  01 health auth
PASS  02 screenshot JPEG + headers + json
PASS  03 coordinate conversion
PASS  04 view mode gate
PASS  05 owner-only gate + owner enable/disable
PASS  06 control + move + range validation
PASS  06b other input actions smoke (right/double/scroll/drag/key)
PASS  07 click proof
PASS  08 type proof
PASS  09 hotkey proof
PASS  10 windows list + focus honesty
PASS  11 rate limits (screenshots + input)
PASS  12 control expiry
PASS  12b control request auto-denies (3s test timeout; prod default 30s)
PASS  13 stop hotkey + cooldown
PASS  14 bind proof 127.0.0.1 only
PASS  15 log proof
      restart: health answered 0.51s after task run, mode=view
PASS  16 restart proof (scheduled task)
SUMMARY: 18 passed, 0 failed, 18 total
```

Live production agent proof after the input rewrite (scheduled-task `pythonw`,
production tokens): move `941,244` → 200, cursor `px 1204,250`; click button →
`CLICKED n=1` at the button's exact pixels; type → target read `prod works`;
`ctrl+a` → `select_all: true`; owner disable → view.

Indicator/drag proof on the live agent: dragging the compact dot to screen
center moved the window to `(621,387)` and dragging back restored it
`(1234,944)` (logged as `pill_moved`); plain click opens the confirm dialog;
`POST /v1/pill` hide → screenshot shows no indicator at all, control-request
prompt still appears, auto-denies 30 s later; show → `VIEW ONLY` pill returns;
`Ctrl+Alt+H` toggles `state.pill_hidden` (covered in test 09); installer GUI
checked by screenshot (Install / Stop / Run / Uninstall + hide checkbox).

Real tailnet proof: `GET https://<your-pc>.<your-tailnet>.ts.net:8443/v1/screenshot?quality=70`
with `ziggy_token` → `200 image/jpeg`, 102 830 bytes, headers `X-Screen-Width=1280
X-Screen-Height=1024 X-Mode=view`, JPEG magic `FFD8`. Serve status:
`https://<your-pc>.<your-tailnet>.ts.net:8443 (tailnet only) |-- / proxy http://127.0.0.1:8765`.
Netstat: only `TCP 127.0.0.1:8765 ... LISTENING` (no `0.0.0.0`, no `[::]`).
`/v1/control/request` prompt, auto-deny, red `ZIGGY CONTROLS` pill and
owner enable/disable were also checked visually via screenshots.

Measured performance (this Pentium G2030 / HDD, 1280×1024 screen):

| Metric | Budget | Measured |
|---|---|---|
| Screenshot q70 local (median / p95) | <250 ms, <200 KB | **78.5 ms** / 92.5 ms, **95.3 KB** median |
| Screenshot q60 local (mobile-data profile) | — | 79.0 ms, 83.5 KB |
| Screenshot q70 through Serve HTTPS + TLS | — | 133.4 ms median |
| Idle CPU (5 s sample, pythonw) | <1% | **0.2%** (of 2 cores) |
| Idle working set | <80 MB | **55.0 MB** |
| Task start → `/v1/health` ok | <5 s | **0.85 s** (install), 0.59 s (restart test) |

## Not done / manual

- **Phase 4 Android APK: not built.** This PC has no JDK (`java`), no Android
  SDK (`ANDROID_HOME` unset), no Gradle and no `adb`; the PRD also requires
  confirming Megah's Android version first. Installing a JVM/Android SDK is a
  new toolchain and needs Megah's approval. The agent API for it (`/v1/control/*`
  owner endpoints, `control_source`, 5 fps screenshots, windows) is in place and
  tested; the Kotlin project, keystore (outside repo + backup) and on-phone
  proof remain.
- **Tokens have not been displayed to Megah yet** (never printed into chat or
  logs). Run `scripts\install.ps1 -ShowTokens` in your own console to see them
  once, then put `ziggy_token` into Muse's secure storage and `owner_token`
  only into the APK.
- **Manual UI clicks** (pill click → confirm dialog, clicking Allow/Deny on the
  prompt) were not machine-automated; the same state transitions are covered by
  tests via owner/local-test APIs, and auto-deny is automated (test 12b).
- Test 6/7 screenshot proof checks the button region pixels change and the
  target's state file; test 8 verifies typed text via the state file (belt and
  braces) plus a post-type screenshot.
- **Phase 5** (Ziggy/Muse connector `custom.pc-screen`) is not the coding
  agent's job per PRD.
- **No git remote** in this folder, so nothing was pushed; commits are local.

## Known limits (as designed)

- UAC secure desktop / lock screen: capture may be black → `503 secure_desktop`;
  input requests are refused with `503 secure_desktop` when the agent's thread
  is not on the active input desktop (the actual lock-screen/UAC case is a
  manual test; the active-desktop check itself is unit-tested in test 03).
- `SetCursorPos` was replaced after one production move returned FALSE; all
  cursor motion now goes through verified `SendInput` absolute moves and fails
  loudly with the wanted/actual cursor position instead of clicking blind.
- Elevated (admin) windows: non-elevated agent cannot inject input into them
  (Windows UIPI) — call may succeed at OS level with no visible effect.
- Foreground focus rules can refuse `SetForegroundWindow` → reported as
  `409 focus_refused`, never faked.
- Screen on this PC is currently **1280×1024** (PRD table said 1024×768); tests
  assert against the live screen size, coordinate unit tests still check the
  PRD's 1024×768 examples.
