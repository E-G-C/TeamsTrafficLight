---
feature: 001-teams-traffic-light
status: defined
brainstorm: brainstorm/teams-traffic-light.md
---

# Teams Traffic Light — Feature Specification

## 1. Summary

A user-run desktop utility that watches Microsoft Teams presence and call
activity on the local Windows machine and drives a single LIFX smart bulb on
the LAN so that the bulb's color always reflects the user's current "is it OK
to interrupt me?" state. The mapping from Teams state to bulb color is
user-editable in a local configuration file.

## 2. Goals (What & Why)

- Give a person nearby (housemate, partner, family) an at-a-glance physical
  signal of whether the user is on a call, presenting, in a meeting with
  camera on, available, away, etc.
- Keep the signal honest: the bulb reflects the actual local Teams client
  state in near real time (seconds, not minutes).
- Let the user decide what each Teams state should look like, without
  recompiling or editing source code.
- Avoid any cloud identity, organizational consent, or admin approval. The
  utility must work on a personal machine the user already controls.

## 3. Non-Goals

- No cloud presence API integration of any kind. The utility does not call
  out to any Microsoft online service for presence.
- No org-wide rollout, no shared dashboards, no multi-user state sync.
- No graphical UI, no system tray icon, no Windows service, no auto-start at
  login. The user starts and stops the utility from a terminal.
- No multi-bulb scenes, no light groups, no animations beyond a steady color
  or "off".
- No macOS or Linux support in this release. Cross-platform is a future
  feature.
- No mobile companion, no remote control, no web endpoint.

## 4. Users & Primary Scenarios

**Primary user:** a single developer/knowledge worker who runs Microsoft
Teams on their own Windows machine and owns at least one LIFX bulb on the
same LAN.

### Scenario A — In a meeting with camera on

1. The user joins a Teams meeting and turns the camera on.
2. Within a few seconds the bulb turns red.
3. The user turns the camera off (mic still on); the bulb turns yellow.
4. The user leaves the meeting; the bulb returns to green (Available).

### Scenario B — Available and not in a call

1. The user is signed into Teams, not in any call, presence is Available.
2. The bulb is steady green.

### Scenario C — Do Not Disturb / Focusing / Presenting

1. The user sets Do Not Disturb, or Teams enters Focus time, or the user
   begins presenting.
2. The bulb shows the configured "do not interrupt" color for that state.

### Scenario D — Teams not running

1. The user quits Teams or never started it.
2. The bulb is powered off (the configured Offline color).

### Scenario E — User customizes the mapping

1. The user opens the configuration file in a text editor.
2. The user changes which color corresponds to one or more Teams states.
3. The user restarts the utility; the new mapping takes effect.

### Scenario F — Bulb temporarily unreachable

1. The bulb loses LAN connectivity (power-cycled, Wi-Fi blip).
2. The utility logs a warning and keeps running. No crash.
3. When the bulb returns, the next state evaluation drives it to the
   correct color.

### Scenario G — Unknown / unparseable Teams state

1. The Teams client is running but the utility cannot determine a known
   presence value (for example, Teams was updated and emits unfamiliar
   diagnostic text).
2. The bulb shows the configured "unknown" color (default: a clearly
   distinct color such as blue) so the user can see something is wrong.

## 5. Functional Requirements

The system MUST:

- FR-1. Detect the local user's current Microsoft Teams presence value,
  expressed as one of the canonical presence tokens recognized by the
  desktop client: `Available`, `Busy`, `Away`, `BeRightBack`,
  `DoNotDisturb`, `Offline`, `Focusing`, `Presenting`, `InAMeeting`,
  `OnThePhone`.
- FR-2. Detect whether the user is currently in a Teams call/meeting
  (call activity), independently of the presence token.
- FR-3. Detect whether the local webcam is currently in use by Teams.
- FR-4. Treat "microphone on while in a call but camera off" as a
  derived state inferred from FR-2 plus FR-3. No direct microphone
  sensing is required.
- FR-5. Detect whether the Teams desktop client is currently running on
  the machine. If it is not running, force the reported presence to
  `Offline` regardless of any other signal.
- FR-6. Load a user-editable local configuration file at startup. The
  config defines:
  - A list of named compound conditions (e.g. "in a meeting with camera
    on", "available", "do not disturb"), each mapped to a single bulb
    color.
  - The order of conditions, which is the tie-breaker (first match
    wins).
  - The polling cadence (default: about 5 seconds).
  - Optional bulb selection by friendly label or by MAC address.
- FR-7. On every poll cycle, evaluate the conditions top-to-bottom
  against the current combined signal (presence + call activity +
  camera + Teams-running) and pick the first matching color.
- FR-8. When the selected color changes from the previous cycle, drive
  the bulb to the new color. Setting the color to "off" must power
  the bulb off.
- FR-9. Ship default conditions and colors so the utility is useful
  out of the box without editing the config. The defaults are the
  table in section 7, including active-call conditions that match
  regardless of the current presence token.
- FR-10. When more than one LIFX bulb is on the LAN and no selector is
  configured, pick the first bulb discovered and proceed. The chosen
  bulb's label must be logged at startup so the user can confirm.
- FR-11. When the bulb is unreachable, log a warning and continue.
  Recover automatically on the next successful command.
- FR-12. When no Teams presence signal can be determined at all (Teams
  not detected, log location missing, state unparseable), drive the
  bulb to the configured "unknown" color. The user must be able to
  configure this to "off" instead.
- FR-13. Provide a long-running foreground command-line entry point.
  The utility runs until the user interrupts it (Ctrl+C) and exits
  cleanly.
- FR-14. On clean exit, restore the bulb to its pre-startup power and
  color state so the utility leaves the room visually the way it found
  it.
- FR-15. Log every state transition (old condition → new condition →
  resolved color) at INFO level so the user can verify the mapping is
  doing what they expect.

The system MUST NOT:

- FR-N1. Call any Microsoft cloud presence API or any other remote
  service that requires user/tenant authentication.
- FR-N2. Require any organization-side approval, admin consent, or
  identity provider registration.
- FR-N3. Persist or transmit Teams presence data anywhere off the
  local machine.
- FR-N4. Require elevated/administrator privileges to run.

## 6. Inputs and Configuration

The user controls behavior through one local configuration file. The
config defines, at minimum:

- An ordered list of **named compound conditions**, each one a
  combination of: required presence token or any-presence wildcard,
  required call-activity state (in a call / not in a call / either),
  required camera state (on / off / either).
- A **color** per condition. The color is either a friendly name
  (e.g. `red`, `green`, `yellow`, `purple`, `orange`, `blue`) or a
  raw RGB triple, or the literal `off` to power the bulb down.
- A **polling cadence** in seconds.
- An optional **bulb selector** by friendly label or by MAC address.
- An optional **unknown-state color** override.

The config file is human-edited. There is no in-app editor in this
release.

## 7. Default Condition → Color Mapping

The utility ships with the following default conditions, evaluated
top-to-bottom; the first one whose triggers all match wins.

| Order | Condition name         | Trigger                                                                      | Color   |
| ----: | ---------------------- | ---------------------------------------------------------------------------- | ------- |
|     1 | `presenting`           | Presence = `Presenting`                                                      | red     |
|     2 | `in_call_camera_on`    | Any presence AND in a call AND camera in use                                  | red     |
|     3 | `in_call_mic_only`     | Any presence AND in a call AND camera NOT in use                              | yellow  |
|     4 | `do_not_disturb`       | Presence = `DoNotDisturb`                                                    | red     |
|     5 | `focusing`             | Presence = `Focusing`                                                        | purple  |
|     6 | `busy`                 | Presence = `Busy` AND not in a call                                          | orange  |
|     7 | `away`                 | Presence = `Away`                                                            | yellow  |
|     8 | `be_right_back`        | Presence = `BeRightBack`                                                     | yellow  |
|     9 | `available`            | Presence = `Available` AND not in a call                                     | green   |
|    10 | `offline`              | Presence = `Offline` OR Teams process not running                            | off     |
|    11 | `unknown`              | No other condition matched / state could not be determined                   | blue    |

Because call activity is detected independently of presence, the two
default active-call rows match any presence token. For example,
`Busy` + in a call + camera in use resolves to `in_call_camera_on`
instead of falling through to `unknown`.

The user can edit, reorder, add, or remove rows in the config file.

## 8. Success Criteria

The release is successful when, on a typical Windows developer machine
with Teams installed and a single LIFX bulb on the LAN:

- SC-1. Joining a Teams call with camera on drives the bulb to the
  configured "in a call with camera on" color within 15 seconds,
  regardless of whether Teams reports the presence as `Busy`,
  `InAMeeting`, `OnThePhone`, or another presence token.
- SC-2. Turning the camera off mid-call drives the bulb to the
  configured "in a call, mic only" color within 15 seconds,
  regardless of the current presence token.
- SC-3. Leaving the meeting (and not joining another call) returns the
  bulb to the configured "available" color within 15 seconds.
- SC-4. Quitting Teams drives the bulb to the configured "offline"
  state (default: powered off) within 30 seconds.
- SC-5. Editing the configuration file and restarting the utility
  results in the new color mapping being used.
- SC-6. The utility runs continuously for at least 8 hours without
  crashing on a typical workday.
- SC-7. The utility exits cleanly on Ctrl+C and restores the bulb to
  the power and color it had when the utility started.
- SC-8. The utility never asks the user for credentials, never opens a
  browser-based consent flow, and never makes a request to any
  Microsoft online service.

## 9. Out of Scope (Confirmed)

- Cloud-backed presence sources.
- Any feature requiring organizational approval or admin consent.
- Bulbs other than LIFX.
- Multi-bulb orchestration, scenes, animations.
- GUI, system tray, Windows service, auto-start.
- Operating systems other than Windows.
- Direct microphone-in-use detection (mic-only is inferred).
- New Teams (MSTeams packaged Store app) full support — only a
  best-effort fallback for log file discovery is in scope; full
  support is a future feature.

## 10. Risks & Open Questions

There are no open `[NEEDS CLARIFICATION]` items in this spec.

Known risks (documented, accepted for v1):

- **R-1. Teams log format may drift.** If a Teams update changes the
  diagnostic strings the client emits, presence detection may
  silently degrade. The "unknown" condition is the user-visible
  surface for this; recovery is a config/parser update in a follow-up.
- **R-2. Classic vs. new Teams client.** The proven detection
  approach is for the classic Teams desktop client. The new Teams
  packaged app uses different file locations and its diagnostic
  strings are not verified equivalent. v1 targets classic Teams; new
  Teams gets a best-effort log-location fallback only.
- **R-3. LAN discovery.** LIFX bulb discovery uses LAN broadcast.
  Networks that block broadcast traffic (some corporate VPNs,
  segmented guest Wi-Fi) will prevent the bulb from being found.
  This is treated as user environment, not a defect.
- **R-4. First-run camera detection.** The Windows camera-usage
  record for Teams is only populated after Teams has used the
  camera at least once. On a brand-new install that has never
  joined a video call, camera-on cannot be detected until the first
  camera use occurs.

## 11. References

- Brainstorm ledger: brainstorm/teams-traffic-light.md
- Reference (inspiration only, not vendored): the PowerShell project
  AntoineGS/TeamsStatusV2 demonstrates that local-only detection of
  Teams presence, call activity, and camera state on Windows is
  viable end-to-end. This spec does not depend on that project at
  runtime and no code from it is incorporated.
