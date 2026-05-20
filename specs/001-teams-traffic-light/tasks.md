---
feature: 001-teams-traffic-light
status: defined
spec: specs/001-teams-traffic-light/spec.md
plan: specs/001-teams-traffic-light/plan.md
---

# Teams Traffic Light — Tasks

Canonical task units derived from `plan.md`. IDs are durable
(`T001@<8hex>`). All tasks start unchecked. `deps:` chains express
the only ordering that matters; phases below are a reading aid.

A single task may bundle closely related code, tests, and docs when
one verification slice proves the whole unit of work, per the
spec-lead skill.

---

## Phase 0 — Project skeleton

- [ ] T001@a1f3b2c4 [Shared] Scaffold the `src/teamtrafficlight/` package
      layout described in `plan.md` §2. Create empty
      `__init__.py`, a stub `__main__.py` that imports `cli.main`
      and calls it, and the empty `detectors/` and `output/`
      subpackages with their `__init__.py` files. No behavior yet;
      the import surface only.
      deps: —

- [ ] T002@b2c4d5e6 [P] [Shared] Add `psutil` as a runtime dependency in
      `pyproject.toml` and refresh `uv.lock` via `uv sync`. No code
      change beyond the dependency entry. Confirm the project still
      installs cleanly under Python 3.14.
      deps: T001@a1f3b2c4

- [ ] T003@c3d5e6f7 [P] [Shared] Author `config.toml.example` at the repo
      root containing every default condition from `spec.md` §7 in
      match order, plus a commented-out `[bulb]` section and the
      default `poll_interval_seconds = 5`. This file is the
      packaged default referenced by the config loader.
      deps: T001@a1f3b2c4

---

## Phase 1 — Configuration

- [ ] T004@d4e6f7a8 [Shared] Implement `config.py`: TOML loader using
      stdlib `tomllib`, the four-step discovery order from
      `plan.md` §3.1, and the schema validation rules from
      §3.2–§3.3 (allowed presence tokens, `in_call`/`camera`
      vocabularies, named-color whitelist, RGB triple bounds,
      `poll_interval_seconds >= 1`, at least one condition).
      Reject bad configs with a clear error message. Includes
      `tests/test_config.py` covering happy path, each rejection
      rule, and discovery-order precedence.
      deps: T001@a1f3b2c4, T003@c3d5e6f7

---

## Phase 2 — Teams log detection

- [ ] T005@e5f7a8b9 [Shared] Implement `detectors/teams_log.py` log
      path resolver and polled tailer per `plan.md` §4.1: classic
      path first, new-Teams `*.log` newest-file fallback, return
      `None` if neither exists. Tailer supports startup backfill of
      ~1000 lines, incremental reads on each call, and rotation
      detection (current size smaller than last offset → reset to
      0). Includes `tests/test_log_tailer.py` driving a temp file
      through append + truncation.
      deps: T001@a1f3b2c4

- [ ] T006@f6a8b9c0 [Shared] Extend `detectors/teams_log.py` with the
      presence and activity pattern matchers from `plan.md` §4.1.
      Three presence regexes over the 10 canonical tokens; three
      in-call and three not-in-call regexes; one incoming-ringing
      regex (logged only). Implement "most recent match wins"
      across the tailer buffer. Includes `tests/test_log_patterns.py`
      with fixture log snippets covering every regex and the
      recency rule.
      deps: T005@e5f7a8b9

---

## Phase 3 — Process and camera

- [ ] T007@a7b9c0d1 [P] [Shared] Implement `detectors/teams_process.py`
      using `psutil.process_iter(['name'])` filtered for
      `Teams.exe`, `ms-teams.exe`, `msteams.exe`. Returns a bool.
      Includes `tests/test_process.py` with `psutil` monkeypatched
      to cover present, absent, and exception cases (exception →
      treated as "not running" with a logged warning).
      deps: T001@a1f3b2c4, T002@b2c4d5e6

- [ ] T008@b8c0d1e2 [P] [Shared] Implement `detectors/camera_consent.py`
      per `plan.md` §4.3: build the encoded `ConsentStore` subkey
      path for the current user's Teams.exe, read
      `LastUsedTimeStop` via `winreg`, return True iff value
      equals 0. Return False (with a one-shot DEBUG log) when the
      subkey is absent. Includes `tests/test_camera_consent.py`
      with `winreg` monkeypatched for the three cases (subkey
      missing, `LastUsedTimeStop == 0`, non-zero).
      deps: T001@a1f3b2c4

---

## Phase 4 — State engine

- [ ] T009@c9d1e2f3 [Shared] Implement `state.py`: the `TeamsState`
      dataclass and `ConditionResolver.resolve(state, conditions)`
      per `plan.md` §5, including the "force presence to Offline
      when Teams is not running" rule and the built-in blue
      fallback when no condition matches. Includes
      `tests/test_resolver.py` that drives the full default-mapping
      table from `spec.md` §7 with synthetic `TeamsState` inputs
      and asserts the resolved color for every row.
      deps: T004@d4e6f7a8, T006@f6a8b9c0, T007@a7b9c0d1, T008@b8c0d1e2

---

## Phase 5 — LIFX output

- [ ] T010@d0e2f3a4 [Shared] Implement bulb discovery and selection in
      `output/lifx_bulb.py` per `plan.md` §6: `LifxLAN().get_lights()`,
      match by `[bulb].label`, then by `[bulb].mac`, else first
      device. Log the chosen bulb's label at startup. Includes
      `tests/test_bulb.py::test_selection` with `lifxlan`
      monkeypatched covering all three selection branches.
      deps: T001@a1f3b2c4

- [ ] T011@e1f3a4b5 [Shared] Implement `apply_color(bulb, color)` and
      the unreachable-bulb retry posture in `output/lifx_bulb.py`,
      plus the named-color → `lifxlan` preset map in `colors.py`
      (`RED`, `ORANGE`, `YELLOW`, `GREEN`, `CYAN`, `BLUE`,
      `PURPLE`, `PINK`, and the literal `"off"` powering the bulb
      down). RGB triples convert to HSBK. All `set_power` /
      `set_color` calls are wrapped to log-and-continue on
      `lifxlan` exceptions. Extends `tests/test_bulb.py` with
      coverage for named, RGB, `"off"`, and unreachable cases.
      deps: T010@d0e2f3a4

---

## Phase 6 — Orchestrator & CLI

- [ ] T012@f2a4b5c6 [Shared] Implement the polling loop in `cli.py`
      per `plan.md` §7: shared cadence reads log → process →
      (gated) camera → builds `TeamsState` → resolves color →
      applies bulb command only on transition → sleeps
      `poll_interval_seconds`. Includes the 30-second
      camera-gate grace window from §4.3 and the
      log-error-and-continue posture from §9. Includes
      `tests/test_cli_loop.py` with all detectors and the bulb
      stubbed, asserting transition-only command emission and
      that loop-body exceptions do not kill the loop.
      deps: T009@c9d1e2f3, T011@e1f3a4b5

- [ ] T013@a3b5c6d7 [Shared] Wire the CLI entry point in `cli.py` and
      `__main__.py`: `argparse` for `--config PATH` and
      `--verbose`, `logging` configuration, `signal.SIGINT`
      handler that sets the stop flag, capture-original-state on
      startup, restore-on-shutdown. `python -m teamtrafficlight`
      must launch the loop end-to-end. Extends
      `tests/test_cli_loop.py` with a Ctrl+C simulation asserting
      original-state restore.
      deps: T012@f2a4b5c6

---

## Phase 7 — Documentation

- [ ] T014@b4c6d7e8 [Shared] Author `specs/001-teams-traffic-light/quickstart.md`
      with: prerequisites (Windows, Teams desktop client, one
      LIFX bulb on the LAN), install via `uv sync`, copy
      `config.toml.example` to `./config.toml` and edit, run
      `python -m teamtrafficlight`, expected log output on a
      state transition, and a note that `main.py` remains as the
      LIFX-only rainbow smoke test for verifying bulb
      connectivity independently of Teams. Update the feature
      `README.md` index to link `quickstart.md`.
      deps: T013@a3b5c6d7

---

## Traceability

| Task                | Spec refs                  | Plan refs           |
| ------------------- | -------------------------- | ------------------- |
| T001@a1f3b2c4       | FR-13                      | §2                  |
| T002@b2c4d5e6       | FR-5                       | §1                  |
| T003@c3d5e6f7       | FR-6, FR-9, §7             | §3.1                |
| T004@d4e6f7a8       | FR-6, FR-9                 | §3                  |
| T005@e5f7a8b9       | FR-1, FR-12                | §4.1                |
| T006@f6a8b9c0       | FR-1, FR-2                 | §4.1                |
| T007@a7b9c0d1       | FR-5                       | §4.2                |
| T008@b8c0d1e2       | FR-3, FR-4                 | §4.3                |
| T009@c9d1e2f3       | FR-7, FR-9, FR-12, §7      | §5                  |
| T010@d0e2f3a4       | FR-10                      | §6                  |
| T011@e1f3a4b5       | FR-8, FR-11                | §6                  |
| T012@f2a4b5c6       | FR-7, FR-8, FR-15          | §7, §8, §9          |
| T013@a3b5c6d7       | FR-13, FR-14               | §7                  |
| T014@b4c6d7e8       | SC-1 .. SC-8 (verifiable)  | §1, §6              |
