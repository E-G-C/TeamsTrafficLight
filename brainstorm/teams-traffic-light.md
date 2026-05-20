---
slug: teams-traffic-light
status: defined
spec_path: specs/001-teams-traffic-light/spec.md
created: 2026-05-18
---

# Teams Traffic Light

## User Draft

We're gonna keep track of the Microsoft Teams status. The program will allow to
create a mapping between status and colors from the light. If it's possible to
get if the camera is enabled, that would be also great. For example, if the team
status is in a meeting with the camera on, the light color will be red. If the
team status is in a cold but with only microphone on, then it will be yellow.
And if my status is available, then the lamp will be green.

## Open Questions

1. **Light hardware / output target.** _Resolved._
   - **User answer:** LIFX
   - **Decision:** Drive a single LIFX bulb over the LAN using the existing
     `lifxlan` dependency. See `## Resolved Decisions` for bulb-selection and
     unreachable-bulb behavior.

2. **Teams signal source.** _Resolved._
   - **User answer:** "I'm not sure. I heard in the past the team keeps a log in
     the local directory on the computer, but you use your best judgment because I'm not sure
     about that one. Graph API requires Graph permission which is not an option."
   - **Hard constraint:** Microsoft Graph API and any Entra ID / app
     registration are not an option. This is the deciding constraint.
   - **Decision:** Local Windows detection — no cloud auth required. Approach
     is backed by a known-working PowerShell reference,
     [AntoineGS/TeamsStatusV2](https://github.com/AntoineGS/TeamsStatusV2),
     which proves end-to-end that classic Teams' `logs.txt` plus a Windows
     `ConsentStore` registry check is sufficient to drive a presence light
     without Graph. See `## Implementation Reference` for the concrete log
     patterns and registry path used by that script.
     - **Primary signal:** Classic Teams client log tailing
       (`%AppData%\Microsoft\Teams\logs.txt`). The reference script tails this
       file and pattern-matches three groups of presence lines and three
       groups of activity (in-call / not-in-call / incoming) lines —
       reproduced verbatim in `## Implementation Reference`. New Teams
       (MSTeams Store/packaged app) is a runtime fallback only, not the v1
       target — see `## Assumptions`.
     - **Secondary signal:** Windows `ConsentStore` registry for camera-in-use
       detection. The reference uses
       `HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam\NonPackaged\<encoded-Teams.exe-path>`
       and checks **`LastUsedTimeStop == 0`** — when it's zero the camera is
       currently in use; when a stop time has been written the camera was
       released. This replaces the earlier `LastUsedTimeStart` vs.
       `LastUsedTimeStop` comparison proposed in this brainstorm; the
       reference's approach is proven and simpler.
     - **Mic detection is dropped.** Mic-only state is inferred from
       `in-a-call activity` AND `camera NOT in use`. No separate
       `ConsentStore\microphone\` polling is required.
     - **Teams not running → force Offline.** If the Teams process is not
       present, presence is reported as `Offline` regardless of any stale
       log lines.
   - See `## Resolved Decisions` for the updated mapping table.

3. **Camera & microphone detection scope.** _Resolved._
   - **User answer:** "Target Windows for now if in the future we decide on the
     platform we'll look into that, but right now it's only Windows."
   - **Decision:** Windows-only for v1. Camera/mic detection scope (any app vs.
     strictly Teams) is folded into the Q2 signal-source pick — under the
     recommended Graph + OS-camera approach, "camera on" means _any_ process is
     currently holding the webcam, which in practice equals Teams during a
     meeting/call. macOS/Linux explicitly out of scope.

4. **Status-to-color mapping.** _Resolved._
   - **User answer:** "Be a user editable config file so a user can choose any
     time what combination and what the status is, what color. For now, maybe in
     the future we add a small UI."
   - **Decision:** User-editable config file. Config keys are _compound
     conditions_ (e.g. `in_meeting + camera_on`, `in_call + mic_only`,
     `available`), so the mapping itself encodes tie-breakers — no separate
     hardcoded priority rule. Future UI is out of scope for v1. Default mapping
     table is in `## Resolved Decisions` so it can be edited before `define`.

5. **Runtime model and platform.** _Resolved._
   - **User answer:** "Let's make a small CLI utility running."
   - **Decision:** Long-running foreground CLI process on Windows. No tray icon,
     no Windows service, no auto-start in v1.

## Resolved Decisions

These are locked in based on user answers. They are still editable before
`@dude define` if anything looks wrong — just say so.

- **Light.** Single LIFX bulb on the LAN, driven via the existing `lifxlan`
  dependency.
  - **Bulb selection:** default to the first bulb discovered on the LAN in v1.
    The config file may override this by bulb label (e.g.
    `bulb_label = "Office"`) or MAC address (e.g.
    `bulb_mac = "d0:73:d5:xx:xx:xx"`).
  - **Bulb unreachable:** log a warning, retry on the next poll cycle, do not
    crash. State recovers automatically when the bulb is reachable again.

- **Teams signal source.** Local Windows detection — no cloud auth required.
  Backed by a proven PowerShell reference (see `## Implementation Reference`).
  - **Presence:** Classic Teams client log tailing at
    `%AppData%\Microsoft\Teams\logs.txt`. The reference script tails this file
    and matches three presence-line patterns:
    - `Setting the taskbar overlay icon - <Status>`
    - `StatusIndicatorStateService: Added <Status>`
    - `StatusIndicatorStateService: Added NewActivity (current state: <Status> -> NewActivity`

    where `<Status>` is one of the canonical Teams tokens: `Available`,
    `Busy`, `Away`, `BeRightBack`, `DoNotDisturb`, `Offline`, `Focusing`,
    `Presenting`, `InAMeeting`, `OnThePhone`. Activity ("in a call") is
    matched on a separate set of patterns, listed in
    `## Implementation Reference`. If the log format changes after a Teams
    update, presence may degrade silently; the `unknown` condition fires and
    the light shows blue (or `off`, configurable) until the parser is
    updated.
  - **Camera state:** Windows `ConsentStore` registry. The reference reads
    `HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam\NonPackaged\<encoded-Teams.exe-path>`
    and treats **`LastUsedTimeStop == 0`** as "camera currently in use".
    Once a stop time is written, the camera has been released. This is
    proven in the reference and is more reliable than start-vs-stop time
    comparison. Camera polling can be gated on "currently in a call" (and
    a brief grace period after camera-off) to minimize registry reads.
  - **Mic state:** _Inferred_, not polled. `in a call` activity + camera NOT
    in use ⇒ mic-only. No `ConsentStore\microphone\` read is needed.
  - **Teams not running → Offline.** A process check (e.g. for `Teams.exe`,
    or its new-Teams equivalent) gates everything: if Teams isn't running,
    presence is forced to `Offline` regardless of log contents. Concrete
    process-detection mechanism (e.g. `psutil`) is a `plan.md` detail.

- **Platform.** Windows only for v1. macOS/Linux explicitly out of scope. Any
  cross-platform refactor is a future feature, not a v1 concern.

- **Runtime model.** Long-running foreground CLI process. The user starts it
  manually from a terminal; it runs until Ctrl+C. No tray icon, no Windows
  service, no auto-start at login in v1.
  - **Polling cadence:** ~5 s default, configurable in the same config file as
    the mapping (e.g. `poll_interval_seconds = 5`). This is the cadence for both
    Teams log tailing and `ConsentStore` registry polling; whether they share a
    single loop or run independently is a `plan.md` detail.

- **Mapping configuration.** User-editable TOML file. TOML chosen because Python
  3.11+ (and this project's 3.14 floor) ships `tomllib` in stdlib — zero new
  dependencies. Exact on-disk location (`./config.toml` at repo root vs.
  `%APPDATA%\teamTrafficLight\config.toml`) is deferred to `plan.md`, but a
  discovery order will be defined there. The config defines **compound
  conditions** as keys mapped to colors; ordering in the file (or an explicit
  `priority` field per entry) is the tie-breaker — there is no separate
  hardcoded priority rule.
  - **Default mapping shipped with v1** (first match wins, top to bottom — edit
    this table before `define` if you want different defaults):

    | Condition key          | Trigger                                                   | Color  | Notes                                        |
    | ---------------------- | --------------------------------------------------------- | ------ | -------------------------------------------- |
    | `presenting`           | Teams log = `Presenting`                                  | red    | Strongest "do not interrupt" signal          |
    | `in_meeting_camera_on` | Teams log = `InAMeeting` AND in-call activity AND webcam in use | red    | Matches user draft example                   |
    | `in_call_camera_on`    | Teams log = `OnThePhone` AND in-call activity AND webcam in use | red    | `OnThePhone` is the Teams token for "in a call" |
    | `in_meeting_mic_only`  | Teams log = `InAMeeting` AND in-call activity AND webcam NOT in use | yellow | Matches user draft example ("in a cold"); mic-only is inferred from camera-off |
    | `in_call_mic_only`     | Teams log = `OnThePhone` AND in-call activity AND webcam NOT in use | yellow | Mic-only inferred — no microphone registry read |
    | `do_not_disturb`       | Teams log = `DoNotDisturb`                                | red    |                                              |
    | `focusing`             | Teams log = `Focusing`                                    | purple | Teams "Focus time" presence                  |
    | `busy`                 | Teams log = `Busy` (no in-call activity)                  | orange | Distinguishes from active call               |
    | `away`                 | Teams log = `Away`                                        | yellow | Dimmer / amber if config supports brightness |
    | `be_right_back`        | Teams log = `BeRightBack`                                 | yellow |                                              |
    | `available`            | Teams log = `Available`, no overriding activity           | green  | Matches user draft example                   |
    | `offline`              | Teams log = `Offline` OR Teams process not running        | off    | Light powered off; process-not-running forces this row |
    | `unknown`              | Teams log unreachable / unrecognized state                | blue   | Visible "something is wrong" signal; configure to `off` if preferred |

    Each row will be represented in TOML roughly as
    `[mappings.in_meeting_camera_on]` with a `color = "red"` (named LIFX preset)
    or `color = [r, g, b]` (raw RGB). Exact TOML schema is a `plan.md`
    deliverable; the _semantics_ above are what we're locking now.

- **UI.** Out of scope for v1. Reconsidered only if/when the user explicitly
  opens a future feature for it.

## Implementation Reference

This brainstorm's Q2 signal-detection approach (log patterns, registry trick,
process-running fallback) is derived from a proven PowerShell script:

- **Source:** <https://github.com/AntoineGS/TeamsStatusV2>
- **License:** MIT — Antoine G. Simard (current maintainer); originally by
  Danny de Vries.
- **Language:** PowerShell. We do **not** vendor or copy code. `plan.md` will
  design a Python equivalent. Cite this repo as inspiration only.

The items below are **facts about Microsoft Teams' on-disk behavior** (log
strings emitted by Teams, Windows registry layout) — not original code — so
they are safe to reproduce here as the regex / path source-of-truth for
`plan.md`.

### Presence log patterns (classic Teams `logs.txt`)

```
Setting the taskbar overlay icon - <Status>
StatusIndicatorStateService: Added <Status>
StatusIndicatorStateService: Added NewActivity (current state: <Status> -> NewActivity
```

`<Status>` is one of:
`Available`, `Busy`, `Away`, `BeRightBack`, `DoNotDisturb`, `Offline`,
`Focusing`, `Presenting`, `InAMeeting`, `OnThePhone`.

Note: there is no `InACall` token in this list — "on the phone / in a call"
maps to `OnThePhone` on the presence side, and to the activity patterns
below on the call-state side.

### Activity / call-state log patterns (classic Teams `logs.txt`)

**In a call (any of):**

```
Pausing daemon App updates
SfB:TeamsActiveCall
name: desktop_call_state_change_send, isOngoing: true
```

**Not in a call (any of):**

```
Resuming daemon App updates
SfB:TeamsNoCall
name: desktop_call_state_change_send, isOngoing: false
```

**Incoming call (ringing):**

```
Attempting to play audio for notification type 1
```

### Log file location (classic Teams)

```
%AppData%\Microsoft\Teams\logs.txt
```

The reference script tails this with `Get-Content -Tail 1000 -ReadCount 0
-Wait`. The Python equivalent (rotating-file tail, last-N-lines backfill on
startup) is a `plan.md` detail.

### Camera-in-use registry path and check (classic Teams)

```
HKCU\SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam\NonPackaged\C:#Users#<USERNAME>#AppData#Local#Microsoft#Teams#current#Teams.exe
```

(`<USERNAME>` is the current Windows user. The `#` characters are how
Windows encodes the `\` separators in the path-as-subkey-name.)

**Check:** read the `LastUsedTimeStop` value (a `QWORD` / FILETIME).
**`LastUsedTimeStop == 0` ⇒ camera currently in use.** Any non-zero value
means the camera was released at that timestamp.

To minimize registry reads, the camera check can be gated on "currently in
a call" (and optionally a brief grace window after a recent camera-on) —
that's a `plan.md` optimization, not a correctness requirement.

### Process-running fallback

The reference uses `Get-Process -Name Teams` and, if Teams is not running,
forces the reported status to `Offline` regardless of any stale log lines.
The Python equivalent should do the same; concrete mechanism (`psutil`,
`pywin32`, etc.) is a `plan.md` detail.

### New Teams (MSTeams) — known limitation, not a blocker

The reference targets **classic Teams** only. The new Teams client (MSTeams,
packaged Store app) uses different paths:

- Log directory:
  `%LocalAppData%\Packages\MSTeams_8wekyb3d8bbwe\LocalCache\Microsoft\MSTeams\Logs\`
- `ConsentStore\webcam\` subkey is per package-family-name, not under
  `NonPackaged`.

Whether the same log strings appear in new-Teams logs is **unverified**.
v1 targets classic Teams; new-Teams handling is a runtime fallback and a
candidate future feature. See `## Assumptions`.

## Assumptions

- Primary user is a single developer on their own machine; no multi-user /
  org-wide rollout in scope.
- Windows is the only OS target for v1 (Q3 and Q5 both resolved Windows-only).
  macOS/Linux is a future feature, not a deferred v1 concern.
- "Status" refers to Microsoft Teams **presence** as exposed by the local
  Teams log (canonical tokens: `Available`, `Busy`, `Away`, `BeRightBack`,
  `DoNotDisturb`, `Offline`, `Focusing`, `Presenting`, `InAMeeting`,
  `OnThePhone`) plus an **in-call activity** signal (also from the log) and a
  **camera-in-use** signal (from the Windows `ConsentStore` registry).
  Microphone state is not polled directly — "mic only" is inferred from
  "in a call + camera off".
- "In a cold" in the user draft is a transcription artifact and is read as "in a
  call".
- The light reflects changes in near real time (seconds, not minutes). Default
  polling cadence is ~5 s, configurable.
- Mapping is per-user and local; no cloud sync, no shared team dashboard.
- Python 3 + `uv` toolchain stay as the implementation baseline (consistent with
  `pyproject.toml` / `uv.lock`).
- **Config format is TOML** via Python's stdlib `tomllib` (no extra dependency).
  Calling this out so the user can override to JSON/YAML during `define` if they
  prefer — silence = TOML accepted.
- **Bulb selection default is "first bulb discovered wins"**, overridable in
  config by label or MAC. Reasonable for a single-bulb home setup; revisit if
  more than one LIFX bulb is on the LAN.
- **Polling cadence default is ~5 s**, configurable in the same TOML file as the
  mapping.
- The existing `main.py` rainbow demo is **kept as a reference smoke test** for
  verifying LIFX connectivity; the feature gets its own entry point (e.g.
  `python -m teamtrafficlight` or a dedicated `run.py`). Exact module layout
  deferred to `plan.md`.
- **Teams presence is read from the local Teams client log file.** If a Teams
  update changes the log format, the presence signal may degrade until the log
  parser is updated; camera detection via `ConsentStore` is unaffected.
- **Target the classic Teams client (`%AppData%\Microsoft\Teams\logs.txt`) for
  v1**, because a working PowerShell reference at
  <https://github.com/AntoineGS/TeamsStatusV2> proves the log-tailing and
  camera-detection approach end-to-end. See `## Implementation Reference`.
- **New Teams (MSTeams packaged Store app) is a runtime fallback only.** If
  the classic log path is missing, the program logs a warning and checks the
  new-Teams log path
  (`%LocalAppData%\Packages\MSTeams_8wekyb3d8bbwe\LocalCache\Microsoft\MSTeams\Logs\`).
  If neither path exists, the bulb stays at the `unknown` color and the user
  sees a "Teams not detected" message. Full new-Teams support is a follow-up
  feature scoped in a future spec, not a v1 deliverable.
- **Camera-in-use is detected via the Windows `ConsentStore` registry key**
  for `Teams.exe` under `webcam\NonPackaged\`, using the
  **`LastUsedTimeStop == 0`** check (see `## Implementation Reference`).
- **Mic-on/off is inferred from `in a call + camera off`.** No separate
  microphone-in-use registry polling is performed.
- **When the Teams process is not running, presence is forced to `Offline`**
  regardless of any stale log contents.

## Coordinator Log

- 2026-05-18 — Brainstorm intake created from user draft. Status set to `draft`.
  Normalized intent captured, 5 open questions logged with inline answer slots,
  working assumptions recorded. No guardrail changes proposed (solo/exploratory
  repo, bundle defaults sufficient). Awaiting user answers before `define`.
- 2026-05-18 — User answers folded in. Resolved: Q1 (LIFX bulb on LAN via
  `lifxlan`), Q3 (Windows-only v1), Q4 (user-editable TOML mapping with
  compound-condition keys; default mapping table surfaced inline for review), Q5
  (long-running foreground CLI, ~5 s default poll). New `## Resolved Decisions`
  section added; `## Assumptions` updated to reflect locked choices (TOML via
  stdlib `tomllib`, first-bulb-discovered default, `main.py` kept as smoke
  test). One question still open: Q2 (Teams signal source) — recommended pick is
  Microsoft Graph `presence` API + Windows webcam-in-use detection, with
  local-log parsing explicitly rejected; surfaced as
  `### Pending Confirmation — Teams Signal Source` with four reply options.
  Status remains `draft`, `spec_path` still empty. `@dude define` is blocked
  until the user confirms Q2, because that pick determines auth setup,
  packaging, and whether camera-on/mic-only is even expressible. No new
  guardrails proposed.
- 2026-05-18 — User confirmed hard constraint: Microsoft Graph API and Entra ID
  app registration are not an option. Q2 resolved: Teams presence via local
  log-file parsing (new Teams client log path), refined by Windows ConsentStore
  registry for camera-in-use and mic-in-use detection. All Graph references
  purged from the file. All 5 open questions now resolved. Status remains
  `draft`, `spec_path` still empty. `@dude define` is now unblocked.
- 2026-05-18 — User shared a working PowerShell reference
  (<https://github.com/AntoineGS/TeamsStatusV2>) — folded into brainstorm as
  `## Implementation Reference`. Updates: Q2 detection patterns now concrete
  (taskbar-overlay-icon, StatusIndicatorStateService, App-updates daemon,
  SfB:TeamsActiveCall/NoCall, desktop_call_state_change_send, notification
  type 1); camera detection switched to `LastUsedTimeStop == 0`; microphone
  detection dropped — mic-only is inferred from in-call + camera-off;
  Teams-not-running forces Offline. Target classic Teams for v1; new-Teams
  is a runtime fallback + future feature. Mapping table updated to use the
  reference's canonical tokens (`OnThePhone` replaces `InACall`; `Focusing`
  row added; `OutOfOffice` row removed — not in the reference token list).
  Status remains `draft`, all 5 questions still resolved, `@dude define`
  still unblocked. No new questions opened.
- 2026-05-18 — Definition complete. Package created at
  `specs/001-teams-traffic-light/` with spec.md, plan.md, tasks.md,
  README.md. Status flipped to `defined`, spec_path set. Generated
  artifacts are refreshed via `@dude define`, not hand-maintained.
  Next: user may read spec.md → plan.md → tasks.md, then optionally
  implement via Lightweight Execution (`tasks.md` becomes live board)
  or `@dude track` for Beads.
- 2026-05-18 — `tasks.md` headers normalized to the canonical
  `dude-lint` format (`- [ ] T###@xxxxxxxx [P]? [Shared] description`)
  to unblock Beads import via `dude-spec-import-to-beads`. All 14 task
  IDs, `deps:` chains, phases, preamble, and the Traceability table
  are unchanged; only header presentation was rewritten. Every task
  is labelled `[Shared]` because the spec frames the work as
  Scenarios A–G (not prioritized US numbers) and the plan is a single
  end-to-end pipeline where every component is foundational to the
  one user outcome. `[P]` added only to T002/T003 (both depend solely
  on T001 and are mutually independent in phase 0) and T007/T008
  (independent of each other in phase 3); all other tasks are serial
  through their phase by their existing deps.

- 2026-05-18 — `@dude track` executed. Beads initialized against local Dolt
  server (`127.0.0.1:3308`, embedded mode rejected by user setup). Imported
  `specs/001-teams-traffic-light` into Beads: 1 feature epic (deferred,
  grouping marker only) and 14 task issues, each tagged
  `feature:teams-traffic-light` / `phase:N` / `shared` and carrying
  `spec: specs/001-teams-traffic-light/spec.md` as the canonical first line of
  the description. Linked 24 dependency edges (19 source-explicit `deps:` +
  5 cross-phase gates per `dude-spec-import-to-beads`). Single ready task
  after import: `T001@a1f3b2c4` → `teamTrafficLight-yhm` (Phase 0,
  scaffold `src/teamtrafficlight/` package layout). Lane is now Tracked
  Execution; `specs/001-teams-traffic-light/tasks.md` is reference-only.
  Task ID map written to `.beads/task-id-map.json`.
