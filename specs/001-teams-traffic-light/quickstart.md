---
feature: 001-teams-traffic-light
status: defined
spec: specs/001-teams-traffic-light/spec.md
plan: specs/001-teams-traffic-light/plan.md
---

# Teams Traffic Light — Quickstart

Get the utility running against your own Teams client and LIFX bulb in
about five minutes. Architecture lives in [plan.md](plan.md); this page
is just the hands-on path.

## 1. Prerequisites

- Windows 10 or 11. The runtime entry point is Windows-only (the
  camera detector reads the Windows registry via stdlib `winreg`).
- Microsoft Teams desktop client installed and signed in at least
  once. The classic Teams client (`%AppData%\Microsoft\Teams\logs.txt`)
  is the primary target; the new Teams packaged app is a best-effort
  fallback only (see [plan.md §4.1](plan.md)).
- Exactly one LIFX bulb powered on and reachable on the same LAN as
  this machine. Discovery uses LAN broadcast, so VPNs or guest Wi-Fi
  that block broadcast traffic will hide the bulb.
- Python `>= 3.14` (pinned in `pyproject.toml`).
- [`uv`](https://docs.astral.sh/uv/) for environment management.

## 2. Install

From the repo root:

```pwsh
uv sync
```

This creates `.venv\` and installs `lifxlan` and `psutil` along with
the `teamtrafficlight` package itself.

## 3. Configure

The utility ships with a working default config at `config.toml.example`
in the repo root. Copy it to one of the two user-writable discovery
locations and edit:

```pwsh
# Option A — per-checkout config (preferred while iterating)
Copy-Item config.toml.example .\config.toml

# Option B — per-user config (preferred for daily use)
$dest = "$env:APPDATA\teamTrafficLight\config.toml"
New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
Copy-Item config.toml.example $dest
```

The loader walks this discovery order and uses the first existing file
(see [plan.md §3.1](plan.md)):

1. The path passed via `--config PATH`.
2. `.\config.toml` (current working directory).
3. `%APPDATA%\teamTrafficLight\config.toml`.
4. The packaged default (a copy of `config.toml.example` shipped
   inside the installed package).

### Key sections to edit

`poll_interval_seconds` — integer, minimum `1`. Default `5` is a good
balance between responsiveness and LAN/CPU noise.

```toml
poll_interval_seconds = 5
```

`[bulb]` — optional selector. If you have more than one LIFX bulb on
the LAN, set `label` (case-sensitive friendly name from the LIFX app)
or `mac`. If both are set, `label` wins. If neither is set, the first
bulb discovered is used and its label is logged at startup so you can
confirm.

```toml
[bulb]
label = "Office"
# mac = "d0:73:d5:xx:xx:xx"
```

`[[conditions]]` — the combined Teams state → color mapping, evaluated top-to-bottom.
**File order is match order**; the first row whose triggers all match
wins. Allowed values are documented inline in `config.toml.example`
and in [spec.md §7](spec.md). A row with `presence = "*"` matches any
presence value (used by the default active-call rows and the catch-all
`unknown` row).

```toml
[[conditions]]
name     = "presenting"
presence = "Presenting"
in_call  = "any"
camera   = "any"
color    = "red"
```

The shipped defaults cover all 11 rows from spec §7. You only need to
edit if you want to remap colors, change ordering, or add custom
states.

## 4. Run

```pwsh
uv run python -m teamtrafficlight
```

That starts the foreground polling loop. The first INFO line confirms
the resolved config path, the second confirms the resolved Teams log
file, and from then on every state transition prints one INFO line.

### Flags

| Flag             | Meaning                                                                 |
| ---------------- | ----------------------------------------------------------------------- |
| `--config PATH`  | Explicit TOML config path. Skips the discovery order in [§3.1](plan.md).|
| `--verbose`      | Bump the root logger to DEBUG (default is INFO). See [plan.md §8](plan.md). |
| `--help`         | Print the argparse help and exit.                                       |

```pwsh
uv run python -m teamtrafficlight --help
uv run python -m teamtrafficlight --config .\config.toml --verbose
```

### Exit codes

A one-line wrapper script can branch on these:

| Code | Constant                | Meaning                                                                 |
| ---: | ----------------------- | ----------------------------------------------------------------------- |
|  `0` | `EXIT_OK`               | Clean shutdown (Ctrl+C or `stop_event` set).                            |
|  `1` | `EXIT_CONFIG_ERROR`     | Config discovery, parsing, or validation failed; no bulb was touched.   |
|  `2` | `EXIT_BULB_UNAVAILABLE` | No LIFX bulb found on the LAN, or LAN discovery raised at startup.      |

## 5. Expected log output

The CLI configures `logging` with the format
`%(asctime)s %(levelname)s %(name)s: %(message)s` (see [plan.md §8](plan.md)).

### Startup

```text
2025-01-15 09:00:37,008 INFO teamtrafficlight.cli: Using config file: C:\Users\you\AppData\Roaming\teamTrafficLight\config.toml
2025-01-15 09:00:37,210 INFO teamtrafficlight.cli: Resolved Teams log file: C:\Users\you\AppData\Roaming\Microsoft\Teams\logs.txt
```

### State transitions

Every transition is a single INFO line with the locked T012 shape:

```text
color transition: <prev!r> -> <new!r> (matched=<name|<fallback>>, presence=<presence!r>, in_call=<bool>, camera_on=<bool>, teams_running=<bool>)
```

First transition of a run (fresh start, Teams is signed-in and
Available, not in a call):

```text
2025-01-15 09:00:42,103 INFO teamtrafficlight.cli: color transition: None -> 'green' (matched=available, presence='Available', in_call=False, camera_on=False, teams_running=True)
```

Joining a video call while Teams presence remains Busy (camera on):

```text
2025-01-15 09:14:08,521 INFO teamtrafficlight.cli: color transition: 'green' -> 'red' (matched=in_call_camera_on, presence='Busy', in_call=True, camera_on=True, teams_running=True)
```

The `matched=` field is the `name` of the winning `[[conditions]]` row
from your config, or the literal string `<fallback>` when no condition
matched and the built-in unknown color (blue) fired.

### Clean shutdown

Ctrl+C trips the SIGINT handler installed in [plan.md §7](plan.md). The
loop drains, the bulb is restored to the power + color it had at
startup, and the final INFO line confirms exit:

```text
2025-01-15 17:32:14,901 INFO teamtrafficlight.cli: shutting down
```

## 6. Bulb-connectivity smoke test

If you want to confirm that `lifxlan` can see your bulb on the LAN
*before* wiring up Teams detection, this one-liner discovers every
LIFX device that responds to broadcast and prints its friendly label:

```pwsh
uv run python -c "from lifxlan import LifxLAN; print([b.get_label() for b in LifxLAN().get_lights()])"
```

An empty list means the bulb is not reachable — check that it is
powered on, on the same subnet, and that your network does not block
LAN broadcast. A bulb that shows up here but produces
`EXIT_BULB_UNAVAILABLE` from `python -m teamtrafficlight` usually
means a `[bulb]` selector in your config does not match.

## 7. Troubleshooting

### `EXIT_BULB_UNAVAILABLE` at startup

```text
ERROR teamtrafficlight.cli: No LIFX bulb found on the LAN; cannot start. ...
```

- Confirm the bulb is powered on and the LIFX mobile app can see it.
- Run the one-liner in §6 to confirm `lifxlan` can see it from this
  machine.
- If you have more than one bulb, set `[bulb].label` or `[bulb].mac`
  in your config so the right one is picked.
- LAN broadcast must reach the bulb. Some corporate VPNs and guest
  Wi-Fi segments block this — try toggling the VPN off.

### `no Teams log file resolved` warning + presence stuck on `Unknown`

```text
WARNING teamtrafficlight.cli: no Teams log file resolved; presence will be reported as 'Unknown' until a log file appears
```

- Teams has never been started on this machine — start it and sign in
  once so it writes its log file.
- The classic Teams log lives at
  `%AppData%\Microsoft\Teams\logs.txt`. If your install puts it
  elsewhere, file an issue with the actual path; v1 only walks the
  documented paths from [plan.md §4.1](plan.md).
- The bulb will follow the catch-all `unknown` row from your config
  (default: blue) until a log file appears.

### Bulb briefly holds the previous color on a process-table hiccup

By design. A `psutil` exception in the process detector is treated as
`teams_running=True` rather than `False`, so a transient hiccup holds
the previous color for one extra cycle instead of blipping the bulb
to the `offline` row (off). This is the documented T012 judgment call
(see [plan.md §9](plan.md) and `cli.py:DEFAULT_PROCESS_FAILURE_RUNNING`).

### Camera detector "sees nothing" on a brand-new Teams install

The Windows camera ConsentStore record for `Teams.exe` is only
populated *after* Teams has used the camera at least once. Until
then, `camera_on` reads as `False` and meetings with the camera on
will resolve to the `in_call_mic_only` row (yellow) instead of
`in_call_camera_on` (red). Join one video call to bootstrap the
record; subsequent runs will detect the camera correctly. See
[spec.md §10 R-4](spec.md).

### Bulb unreachable mid-run

Per FR-11, transient LAN errors are logged as `WARNING` and the loop
keeps running. Recovery happens on the next successful command. No
restart needed.

## 8. Where to read next

- [spec.md](spec.md) — what the utility does and why, plus the full
  default condition → color table.
- [plan.md](plan.md) — stack, package layout, detectors, orchestrator
  flow, and error-handling posture.
- [tasks.md](tasks.md) — the phased task ledger that produced this
  build.
