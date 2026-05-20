# Teams Traffic Light

A lightweight Windows CLI that watches local Microsoft Teams activity and turns a LIFX smart bulb into a live status light.

The simple version: every few seconds, the app reads local Teams signals, matches them against an ordered TOML config, and changes the bulb only when the resolved color changes.

## What It Does

- Detects Teams presence from local Teams log files.
- Detects call activity from Teams log events.
- Detects whether Teams is using the webcam through the Windows camera ConsentStore.
- Checks whether the Teams process is running and forces `Offline` when it is not.
- Maps the combined state to a LIFX color using user-editable `[[conditions]]` in TOML.
- Restores the bulb's original power and color state on clean shutdown.
- Stays local-only: no Microsoft Graph, no Entra ID app registration, no cloud presence API.

## Default Behavior

The shipped config in [config.toml.example](config.toml.example) includes sensible defaults:

| Teams state | Bulb result |
| --- | --- |
| Presenting or Do Not Disturb | red |
| In a call with camera on | red |
| In a call with camera off | yellow |
| Focus time | purple |
| Busy, not in a call | orange |
| Away or Be Right Back | yellow |
| Available, not in a call | green |
| Offline or Teams not running | off |
| Unknown or unparseable state | blue |

Config rows are evaluated top to bottom, and the first matching condition wins.

## Quick Start

Prerequisites:

- Windows 10 or 11.
- Microsoft Teams desktop client installed and signed in.
- One LIFX bulb powered on and reachable on the same LAN.
- Python `>=3.14`.
- `uv` for environment management.

From the repo root:

```pwsh
uv sync
Copy-Item config.toml.example .\config.toml
uv run python -m teamtrafficlight --config .\config.toml
```

Use `--verbose` for DEBUG logging:

```pwsh
uv run python -m teamtrafficlight --config .\config.toml --verbose
```

Run tests with:

```pwsh
uv run pytest
```

## How It Works

1. `teamtrafficlight.cli` starts the foreground loop, loads config, selects a LIFX bulb, captures the bulb's original state, and handles Ctrl+C shutdown.
2. `teamtrafficlight.detectors.teams_log` resolves and tails Teams log files, then extracts presence and call activity from known log patterns.
3. `teamtrafficlight.detectors.teams_process` uses `psutil` to check for Teams process names.
4. `teamtrafficlight.detectors.camera_consent` reads the Windows webcam ConsentStore to tell whether Teams currently holds the camera.
5. `teamtrafficlight.state` combines those signals into a `TeamsState` and resolves the first matching configured condition.
6. `teamtrafficlight.output.lifx_bulb` discovers/selects the bulb and applies named colors, raw RGB colors, or `off` through `lifxlan`.

## Project Layout

- [src/teamtrafficlight/cli.py](src/teamtrafficlight/cli.py) - CLI entry point, polling loop, signal handling, startup and shutdown flow.
- [src/teamtrafficlight/config.py](src/teamtrafficlight/config.py) - TOML discovery, parsing, and validation.
- [src/teamtrafficlight/state.py](src/teamtrafficlight/state.py) - Pure state model and condition resolver.
- [src/teamtrafficlight/colors.py](src/teamtrafficlight/colors.py) - Named LIFX colors and RGB-to-HSBK conversion.
- [src/teamtrafficlight/detectors/](src/teamtrafficlight/detectors) - Teams log, process, and camera detectors.
- [src/teamtrafficlight/output/lifx_bulb.py](src/teamtrafficlight/output/lifx_bulb.py) - LIFX discovery, selection, and color application.
- [tests/](tests) - pytest coverage for config, detectors, resolver, bulb behavior, and the CLI loop.
- [specs/001-teams-traffic-light/](specs/001-teams-traffic-light) - Feature specification, technical plan, task breakdown, and detailed quickstart.

## Runtime Notes

- Runtime support is Windows-only because camera detection depends on `winreg` and the Windows camera ConsentStore.
- Teams log parsing is based on known local Teams diagnostic strings; if Teams changes those strings, the app may fall back to the configured unknown color.
- LIFX discovery uses LAN broadcast, so VPNs, guest Wi-Fi, or network segmentation can prevent bulb discovery.
- The utility is intentionally a foreground CLI for v1: no tray icon, no service, no auto-start, and no GUI.
