---
feature: 001-teams-traffic-light
status: defined
spec: specs/001-teams-traffic-light/spec.md
---

# Teams Traffic Light — Technical Plan

This plan describes HOW the v1 feature is built. It is paired with
`spec.md` (the WHAT). Anything not in scope of the spec is not in scope
here.

## 1. Stack & Baseline

- Language: Python, matching the existing project floor in
  `pyproject.toml` (`requires-python = ">=3.14"`).
- Toolchain: `uv` (consistent with the existing `uv.lock`).
- OS target: Windows only. The package is allowed to import
  Windows-only stdlib modules (`winreg`) at module load time inside
  the camera detector; tests for that module are mocked so they can
  run on any OS, but the runtime entry point is Windows-only.
- Existing runtime dependency kept: `lifxlan>=1.2.9`.
- New runtime dependency: `psutil` for cross-Python process-presence
  detection. Stdlib-only alternatives exist but are noisier; `psutil`
  is the lowest-friction pick and is already a de facto standard.
- Config format: TOML, parsed with stdlib `tomllib`. No extra
  dependency.
- The existing `main.py` rainbow demo is **kept untouched** as a LIFX
  connectivity smoke test. The feature gets its own entry point.

## 2. Package Layout

```
src/
  teamtrafficlight/
    __init__.py
    __main__.py            # `python -m teamtrafficlight`
    cli.py                 # argv parsing, signal handling, top-level run
    config.py              # TOML load + schema validation + discovery order
    state.py               # Internal state dataclasses + ConditionResolver
    detectors/
      __init__.py
      teams_log.py         # Log path resolver + tailer + pattern matchers
      teams_process.py     # psutil-based "is Teams running?"
      camera_consent.py    # winreg ConsentStore reader
    output/
      __init__.py
      lifx_bulb.py         # Bulb discovery, selection, color command
    colors.py              # Named color → lifxlan preset; raw RGB; "off"
config.toml.example        # at repo root, shipped as the default template
tests/
  ...                      # pytest, see §10
```

The `src/` layout keeps the package importable without polluting the
repo root and keeps the legacy `main.py` clearly separate.

## 3. Configuration

### 3.1 Discovery order

On startup, the config file is loaded from the first existing path of:

1. The path passed via the `--config <path>` CLI flag, if any.
2. `./config.toml` (current working directory).
3. `%APPDATA%/teamTrafficLight/config.toml`.
4. The packaged default (a copy of `config.toml.example` shipped
   inside the package).

The resolved path is logged at startup.

### 3.2 Schema (informal)

```
poll_interval_seconds = 5          # int, >= 1, default 5

[bulb]
# Optional. If both are set, label wins. If neither, first-discovered wins.
label = "Office"                   # optional string
mac   = "d0:73:d5:xx:xx:xx"        # optional string

[[conditions]]
name      = "presenting"
presence  = "Presenting"           # one of the 10 canonical tokens, or "*"
in_call   = "any"                  # "yes" | "no" | "any"
camera    = "any"                  # "on"  | "off" | "any"
color     = "red"                  # named color | [r,g,b] | "off"

# ... more [[conditions]] entries in match-priority order ...
```

`[[conditions]]` is a TOML array of tables; **file order is match
order**. First match wins. A condition with `presence = "*"` matches
any presence value (used by the default active-call rows and the
catch-all `unknown` row).

### 3.3 Validation

- Reject unknown presence tokens. Allowed: the 10 canonical tokens
  plus `"*"`.
- Reject unknown `in_call` / `camera` values.
- Reject unknown color names. Allowed named colors map 1:1 to the
  `lifxlan` presets already imported in `main.py` (`RED`, `ORANGE`,
  `YELLOW`, `GREEN`, `CYAN`, `BLUE`, `PURPLE`, `PINK`) plus the
  literal `off`. Raw RGB triples are validated as three ints in
  `[0, 255]`.
- Require at least one condition.

## 4. Detectors

### 4.1 Teams log detector (`detectors/teams_log.py`)

**Path resolution.** Try paths in this order, take the first that
exists:

1. `%AppData%/Microsoft/Teams/logs.txt` (classic Teams; primary
   target).
2. The newest `*.log` under
   `%LocalAppData%/Packages/MSTeams_8wekyb3d8bbwe/LocalCache/Microsoft/MSTeams/Logs/`
   (new Teams; best-effort fallback only).

If neither exists, the detector reports `unknown` and the
orchestrator logs "Teams not detected".

**Tailer.** A simple polled tailer:

- On startup, read the last ~1000 lines as a backfill so we don't
  start from a blank state.
- On each poll cycle, seek to last known offset and read appended
  lines. Handle file truncation/rotation by detecting that the
  current file size is smaller than the last offset, in which case
  reset to offset 0.
- This is intentionally not an OS file-watch; polling is good enough
  at the 5-second cadence.

**Presence patterns** (from the brainstorm's Implementation Reference;
these are facts about Teams' on-disk behavior, not vendored code):

```
Setting the taskbar overlay icon - <Status>
StatusIndicatorStateService: Added <Status>
StatusIndicatorStateService: Added NewActivity (current state: <Status> -> NewActivity
```

`<Status>` is the canonical token. The most recent match in the
backfill+tail buffer wins.

**Activity patterns:**

- In a call: any of `Pausing daemon App updates`,
  `SfB:TeamsActiveCall`,
  `name: desktop_call_state_change_send, isOngoing: true`.
- Not in a call: any of `Resuming daemon App updates`,
  `SfB:TeamsNoCall`,
  `name: desktop_call_state_change_send, isOngoing: false`.
- Incoming (ringing): `Attempting to play audio for notification type 1`.
  Treated as "not in a call yet" for the purposes of v1 mapping;
  surfaced in logs only.

The most recent in-call / not-in-call event in the buffer wins.

### 4.2 Teams process detector (`detectors/teams_process.py`)

`psutil.process_iter(['name'])` filtered for any of `Teams.exe`,
`ms-teams.exe`, `msteams.exe`. Returns a boolean. Cheap enough to
call every poll cycle.

When this returns False, the state engine forces presence to
`Offline` before resolving conditions.

### 4.3 Camera detector (`detectors/camera_consent.py`)

Reads the Windows registry via stdlib `winreg`:

- Root: `HKEY_CURRENT_USER`
- Subkey:
  `SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam\NonPackaged\<encoded-Teams.exe-path>`

The encoded subkey is the full classic-Teams executable path with
`\` replaced by `#`:

```
C:#Users#<USERNAME>#AppData#Local#Microsoft#Teams#current#Teams.exe
```

`<USERNAME>` is `os.getlogin()` (with a fallback to `%USERNAME%`).

**Check:** read the `LastUsedTimeStop` value (a `QWORD`/FILETIME).
`LastUsedTimeStop == 0` ⇒ camera currently in use by Teams. Any
non-zero value ⇒ camera released at that timestamp.

If the subkey does not exist, return False (camera not in use, and
log once at DEBUG: "no ConsentStore record for Teams.exe yet").

To minimize registry reads we **only call this detector when the log
detector says in-a-call** (plus a short 30-second grace window after
camera-off, so brief blips are smoothed).

## 5. State Model & Resolver (`state.py`)

```python
@dataclass(frozen=True)
class TeamsState:
    presence: str          # canonical token, or "Unknown"
    in_call: bool
    camera_on: bool
    teams_running: bool
```

`ConditionResolver.resolve(state, conditions) -> ResolvedColor`:

- If `not state.teams_running`, replace `presence` with `"Offline"`
  before matching.
- Walk `conditions` in file order. A condition matches when:
  - `presence == cond.presence` OR `cond.presence == "*"`.
  - `cond.in_call` is `"any"` OR matches `state.in_call`.
  - `cond.camera` is `"any"` OR matches `state.camera_on`.
- Return the color of the first matching condition.
- If nothing matches (config without an `unknown` catch-all), return
  the built-in unknown color (blue).

The resolver is pure and trivially unit-testable against the
default-mapping table from `spec.md` section 7.

## 6. Output Layer (`output/lifx_bulb.py`, `colors.py`)

**Discovery + selection.** On startup:

1. `LifxLAN()` with no count.
2. `get_lights()`.
3. If `bulb.label` matches `[bulb].label`, pick it.
4. Else if `bulb.mac_addr` matches `[bulb].mac`, pick it.
5. Else pick `devices[0]` and log its label.

**Color command.** `apply_color(bulb, color)`:

- `color == "off"` → `bulb.set_power("off")`.
- Named color → look up `lifxlan` preset constant
  (`RED`, `GREEN`, …); ensure `set_power("on")`; `set_color(preset)`.
- `[r, g, b]` triple → convert to `lifxlan`'s HSBK tuple; ensure
  power on; `set_color(...)`.

**Unreachable behavior.** Wrap every `set_power`/`set_color` call in
a try/except for the `lifxlan` exceptions (`WorkflowException` and
peers). On error: log a warning with the bulb label, do not raise.
Next successful command recovers the visible state.

**Transition throttling.** The orchestrator caches the last applied
color. Bulb commands only fire when the resolved color differs from
the cached value. This keeps the LAN quiet and prevents flicker.

**Original-state restore.** On startup capture `get_power()` and
`get_color()`. On clean shutdown apply them back.

## 7. Orchestrator & CLI (`cli.py`, `__main__.py`)

```
python -m teamtrafficlight [--config PATH] [--verbose]
```

Flow:

1. Parse argv.
2. Load + validate config.
3. Discover + select bulb. Capture original state.
4. Install a `signal.SIGINT` handler that sets a `stop` flag.
5. Loop:
   - Read log tailer → presence, in_call.
   - If `in_call` (or within grace window): read camera detector.
     Else: camera_on = False.
   - Read process detector → teams_running.
   - Build `TeamsState`.
   - Resolve color.
   - If color differs from last applied color: apply, log
     transition at INFO.
   - Sleep `poll_interval_seconds`.
6. On stop flag: restore bulb to original state, log "shutting down",
   exit 0.

Logging via stdlib `logging`. Default level INFO; `--verbose` enables
DEBUG.

## 8. Concurrency Model

Single thread, single loop. The shared 5-second cadence drives the
log tailer, process check, registry read, and LIFX command together.
This is well within the system's headroom and keeps the code easy
to reason about. No async, no thread pool.

## 9. Error Handling Posture

- Config errors → fail fast at startup with a clear message and
  non-zero exit.
- Detector errors (missing log file, registry subkey absent, etc.)
  → degrade gracefully to "unknown" or "camera off"; log once at
  WARNING, do not spam.
- Bulb errors → log WARNING, continue the loop.
- Unexpected exceptions in the loop body → log ERROR with traceback,
  sleep the poll interval, continue. The utility is meant to run
  unattended for hours.

## 10. Testing Strategy

Test framework: `pytest`. Test layout under `tests/`.

- `tests/test_config.py` — TOML round-trip, validation rejection of
  bad presence/color/in_call/camera values, discovery order.
- `tests/test_log_patterns.py` — fixture files containing canned
  log snippets exercise each presence and activity regex and the
  "most recent match wins" rule.
- `tests/test_log_tailer.py` — temp file simulating append and
  truncation.
- `tests/test_process.py` — `psutil` monkeypatched.
- `tests/test_camera_consent.py` — `winreg` monkeypatched; covers
  subkey missing, `LastUsedTimeStop == 0`, and non-zero.
- `tests/test_resolver.py` — drives the full default-mapping table
  from `spec.md` §7 with synthetic `TeamsState` inputs.
- `tests/test_bulb.py` — `lifxlan` monkeypatched; covers selection
  by label, by mac, fallback-to-first, unreachable retry.
- `tests/test_cli_loop.py` — orchestrator with all detectors and
  bulb stubbed; asserts transitions and original-state restore.

Tests must not require a real LIFX bulb, real Teams install, or
Windows-specific stdlib (`winreg` is monkeypatched). The full suite
must pass on any OS so CI is not Windows-pinned.

## 11. Things Explicitly Not Done

- No Microsoft Graph, MSAL, Entra ID, Azure AD, or any cloud
  authentication. The spec forbids it.
- No code copied or adapted from AntoineGS/TeamsStatusV2. Only the
  on-disk facts (regex strings, registry path, the
  `LastUsedTimeStop == 0` semantics) are used, and those are facts
  about Teams' behavior, not original code.
- No edits to `main.py`, `pyproject.toml`, or `uv.lock` are
  performed by the definition package itself. The implementation
  tasks add `psutil` to `pyproject.toml` and refresh `uv.lock` as
  ordinary engineering work in their own phase.
- No new top-level `README.md` rewrite. The repo-root README is left
  to the user. This feature's own `README.md` lives under
  `specs/001-teams-traffic-light/`.

## 12. Open Items for Implementer Judgement

These are intentionally not pinned in the plan; they are small and
better decided in code:

- Exact tail-buffer line count (1000 is a starting estimate).
- Exact list of `lifxlan` exception classes to catch — pick whatever
  the installed `lifxlan` version exposes; the goal is "never raise
  from the loop body".
- Whether to share a single `LifxLAN` instance across the loop or
  re-resolve on each command (start with shared instance; revisit
  if it goes stale on long runs).
