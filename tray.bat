@echo off
chcp 65001 >nul
REM ============================================================================
REM  LOCAL LLM HUB TRAY - tray icon that owns the FastAPI hub lifecycle
REM ----------------------------------------------------------------------------
REM  CANONICAL TEMPLATE (project-scaffolding tray.bat.template), adapted for
REM  this app. Copy to `tray.bat` in a tray-resident app, then replace the four
REM  __PLACEHOLDER__ tokens (marked `=== ADAPT ===`). Everything else is the
REM  orphan-proof reclaim-then-start machinery and is copied verbatim, so a
REM  filled-in copy is byte-identical to every sister tray. Full reasoning:
REM  scaffold docs/windows-tray.md + project-scaffolding#29.
REM
REM  Launch this on login (Startup folder) for an always-on service.
REM
REM  Idempotent:
REM    tray.bat              -> no-op if a Local LLM Hub tray is already running
REM    tray.bat --restart    -> stop the running tray and the hub on :8000, leave
REM                             the backend servers running, start a fresh tray
REM
REM  Detection matches the tray process by command line + this project's .venv
REM  path via CIM, then kills its process tree BY PID, minus what SPARE_MATCH
REM  names below. We never blanket-kill pythonw, so sister-app trays (AppLauncher,
REM  PhotoOCR, VoiceTranscriber, ...) and any other unrelated python processes
REM  are untouched.
REM
REM  The full detect -> kill -> reclaim -> start -> verify lifecycle lives in
REM  tray_lifecycle.ps1, shelled to with -File, NOT in cmd-side `for /f`
REM  output capture or inline `powershell -Command "..."`. The shared copy at
REM  %USERPROFILE%\.claude\tray\ (fleet-config's install.ps1 junction) is used
REM  when present; otherwise this repo's own scripts\tray_lifecycle.ps1,
REM  vendored byte-for-byte from the scaffold, so the app restarts on a PC with
REM  no fleet-config install.
REM  Both cmd shapes have failed under non-interactive nested callers (Git Bash
REM  -> `cmd /c "tray.bat --restart"`, or a finisher skill's Bash tool): detect
REM  output came back empty, nothing was killed, and --restart silently
REM  degraded to a plain start that adopted the stale webapp and reported
REM  success. Delegating once to PowerShell makes behavior identical from any
REM  caller and lets stale git_sha verification fail loudly
REM  (project-scaffolding#54).
REM
REM  --restart is orphan-proof: besides stopping the tray subtree, it reclaims
REM  this app's hub port :8000 by its owning PID, regardless of process
REM  parentage. The hub runs in a separate process (`-m src.server`) that can
REM  detach from the tray; a stale one would otherwise survive a subtree kill,
REM  block the fresh hub from binding, and keep serving the old build while the
REM  restart reports success. The reclaim is scoped by CommandLine (not the
REM  process image path): a venv-launched pythonw re-execs the base
REM  interpreter, so .Path can report the shared base python while CommandLine
REM  still carries the .venv path. Matching the image path would miss the real
REM  hub; the CommandLine scope keeps the sweep on THIS repo's children only.
REM  See project-scaffolding#29.
REM
REM  IMPORTANT: the backend servers are started by the hub, so they sit inside
REM  the tray's tree. A restart never stops them: SPARE_MATCH leaves them out of
REM  the tree, and only :8000, which this tray definitively owns, is in the
REM  reclaim list below (:8090 whisper is mutex-SHARED with the sibling
REM  voice-transcriber/transcribe_voice). The fresh hub inherits them.
REM ============================================================================

setlocal EnableDelayedExpansion
REM  Clear an APP_NAME the caller already carries: the usual restart route is an
REM  agent in a session that inherited the old leaked value (app-launcher#963).
set "APP_NAME="
set "SCRIPT_DIR=%~dp0"
REM  `%~dp0` always ends in a trailing backslash, which is what the path joins
REM  below want -- but NOT what a quoted argument can carry. Windows argv parsing
REM  treats an odd run of backslashes before a closing quote as escaping that
REM  quote, so `-ScriptDir "%SCRIPT_DIR%"` swallows the rest of the command line
REM  and every later switch (-TrayMatch, -Ports, ...) arrives EMPTY -- detect
REM  matches nothing, reclaim reclaims nothing, and --restart silently degrades
REM  to the adopt-the-stale-build start this template exists to prevent
REM  (project-scaffolding#145). Pass the de-slashed copy as the argument.
set "SCRIPT_DIR_ARG=%SCRIPT_DIR:~0,-1%"

cd /d "%SCRIPT_DIR%" || exit /b 1

REM === ADAPT (1/4): short app name, used in messages + the start window title ===
REM  Namespaced, never a bare APP_NAME: setlocal hides a variable from the
REM  calling console but NOT from children, so the whole tray -> service chain
REM  inherits it, and so does every session and app it spawns -- where APP_NAME
REM  is another project's own config key (app-launcher#963).
set "TRAY_APP_NAME=Local LLM Hub"
REM === ADAPT (2/4): the args python is started with to launch the tray ===
set "TRAY_LAUNCH=-m tray"

set "WANT_RESTART="
if /i "%~1"=="--restart" set "WANT_RESTART=1"
if /i "%~1"=="-r"        set "WANT_RESTART=1"

REM === ADAPT (3/4): in the -TrayMatch below, a regex matching THIS app's tray
REM     invocation ===
set "PS=C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
set "TRAY_VENV=%SCRIPT_DIR%.venv"
REM  The shared copy wins where fleet-config is installed, so a fix there is live
REM  at once; the vendored copy keeps the app self-contained everywhere else.
set "TRAY_PS_SHARED=%USERPROFILE%/.claude/tray/tray_lifecycle.ps1"
set "TRAY_PS_VENDORED=%SCRIPT_DIR%scripts\tray_lifecycle.ps1"
set "TRAY_PS=%TRAY_PS_SHARED%"
if not exist "%TRAY_PS%" set "TRAY_PS=%TRAY_PS_VENDORED%"
REM  --restart without either copy stays a hard error: degrading it to a plain
REM  start would adopt the stale build. A plain start has no such risk, so
REM  it jumps to the standalone start at the bottom. Two flat ifs, not a nested
REM  block: an `exit /b 1` nested inside a block that also holds a `goto` comes
REM  back as exit code 0 under cmd.exe. The paths are echoed with !delayed!
REM  expansion so a ")" in the repo path cannot end the block early.
if not exist "%TRAY_PS%" if not defined WANT_RESTART goto :standalone_start
if not exist "%TRAY_PS%" (
    echo ERROR: missing tray helper - neither "!TRAY_PS_SHARED!"
    echo        nor "!TRAY_PS_VENDORED!" exists.
    echo        --restart needs one: re-vendor scripts\tray_lifecycle.ps1 from project-scaffolding, then retry.
    exit /b 1
)

REM === ADAPT (4/4): this tray's exclusively-owned ports as a comma list.
REM     Exclude any mutex-shared port -- :8090 (whisper) and the llama-server
REM     backend ports (8081/8082/8086/8087/8088) are NOT owned by this tray. ===
set "OWNED_PORTS=8000"
REM This app's version endpoint is /admin/api/version, not the default /api/version.
set "VERSION_URL=http://127.0.0.1:8000/admin/api/version"
REM  A command line in the tray's tree that a restart leaves running, with all it
REM  started: llama-server, whisper-server, AgentsView and Docker Desktop (matched
REM  on the program, never on an argument), the TTS and Parakeet servers, and
REM  ComfyUI. \x22 is a double quote. Pass it as !SPARE_MATCH!: %%-expansion on a
REM  line that also holds a delayed variable silently drops every caret. The
REM  shared helper must know -SpareMatch (fleet-config current), or it refuses.
set "SPARE_MATCH=^(\x22[^\x22]*|[^\x22\s]*)[\\/]((llama|whisper)-server|agentsview|Docker Desktop)(\.exe)?(\x22|\s|$)|\s-m\s+src\.(tts|parakeet)_server(\s|$)|[\\/]vendor[\\/]comfyui[\\/]main\.py(\x22|\s|$)"

set "RESTART_ARG="
if defined WANT_RESTART set "RESTART_ARG=-Restart"

%PS% -NoProfile -NonInteractive -File "%TRAY_PS%" launch -AppName "%TRAY_APP_NAME%" -ScriptDir "%SCRIPT_DIR_ARG%" -VenvDir "%TRAY_VENV%" -TrayMatch "-m\s+tray" -Ports "%OWNED_PORTS%" -TrayLaunch "%TRAY_LAUNCH%" -VersionUrl "%VERSION_URL%" -SpareMatch "!SPARE_MATCH!" !RESTART_ARG!
exit /b %ERRORLEVEL%

REM  Standalone start: neither copy of the helper exists (no fleet-config here
REM  and the vendored copy was never copied in), and a plain start was asked
REM  for. Launch the tray straight from this repo's .venv
REM  and exit 0. No detect/adopt here: the tray's own single-instance guard
REM  (app/tray/single_instance.py) stops a duplicate, and --restart is refused
REM  above, so nothing in this path can mask a stale build.
:standalone_start
set "TRAY_PYW=%TRAY_VENV%\Scripts\pythonw.exe"
if not exist "%TRAY_PYW%" (
    echo ERROR: missing "%TRAY_PYW%" - create this app's .venv first.
    exit /b 1
)
echo NOTE: tray helper not found, starting the %TRAY_APP_NAME% tray standalone - --restart needs scripts\tray_lifecycle.ps1.
REM  Start-Process (as the shared helper does), not cmd `start`: `start` lets the
REM  tray inherit this script's stdout pipe, so a caller capturing our output (an
REM  agent shell, a finisher skill) would block until the tray exits. Values go
REM  through the environment, so no quoting nests inside the -Command string.
%PS% -NoProfile -NonInteractive -Command "Start-Process -FilePath $env:TRAY_PYW -ArgumentList $env:TRAY_LAUNCH -WorkingDirectory $env:SCRIPT_DIR_ARG -WindowStyle Hidden -ErrorAction Stop"
exit /b %ERRORLEVEL%
