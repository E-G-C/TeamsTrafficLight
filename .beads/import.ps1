$ErrorActionPreference = "Stop"
$specPath = "specs/001-teams-traffic-light/spec.md"

function New-Issue {
    param(
        [string]$Title,
        [string]$Description,
        [string]$Type = "task",
        [string]$Priority = "1",
        [string[]]$Labels
    )
    $args = @("create", $Title, "-t", $Type, "-p", $Priority, "--description", $Description, "--json")
    if ($Labels) { $args += @("-l", ($Labels -join ",")) }
    $out = & bd @args 2>&1
    if ($LASTEXITCODE -ne 0) { throw "bd create failed for '$Title': $out" }
    $json = $out | ConvertFrom-Json
    return $json.id
}

# 1. Epic (deferred, not a ready task)
$epicDesc = @"
spec: $specPath
Feature: Teams Traffic Light — drive a LIFX bulb from local Windows Teams presence + camera state.
Brainstorm: brainstorm/teams-traffic-light.md
Plan: specs/001-teams-traffic-light/plan.md
Tasks: specs/001-teams-traffic-light/tasks.md
This epic is a grouping marker only; child tasks are linked via the description ``spec:`` prefix, not ``--parent``.
"@
$epicId = New-Issue -Title "Teams Traffic Light — feature epic" -Description $epicDesc -Type "epic" -Priority "1" -Labels @("feature:teams-traffic-light")
& bd update $epicId -s deferred --json | Out-Null
if ($LASTEXITCODE -ne 0) { throw "bd update (defer epic) failed" }
Write-Host "EPIC $epicId deferred"

# 2. Task units — preserve durable IDs in titles; full description from tasks.md
$tasks = @(
    @{ Key="T001@a1f3b2c4"; Phase=0; Parallel=$false; Title="Scaffold src/teamtrafficlight package layout";
       Files="src/teamtrafficlight/__init__.py, src/teamtrafficlight/__main__.py, src/teamtrafficlight/detectors/__init__.py, src/teamtrafficlight/output/__init__.py";
       Body="Create the package skeleton per plan.md §2: empty __init__.py, stub __main__.py that imports cli.main and calls it, and empty detectors/ and output/ subpackages with their __init__.py files. No behavior yet; the import surface only." },
    @{ Key="T002@b2c4d5e6"; Phase=0; Parallel=$true; Title="Add psutil runtime dependency and refresh uv.lock";
       Files="pyproject.toml, uv.lock";
       Body="Add psutil as a runtime dependency in pyproject.toml and refresh uv.lock via uv sync. No code change beyond the dependency entry. Confirm the project still installs cleanly under Python 3.14." },
    @{ Key="T003@c3d5e6f7"; Phase=0; Parallel=$true; Title="Author config.toml.example with default mapping";
       Files="config.toml.example";
       Body="Author config.toml.example at the repo root containing every default condition from spec.md §7 in match order, plus a commented-out [bulb] section and the default poll_interval_seconds = 5. This file is the packaged default referenced by the config loader." },
    @{ Key="T004@d4e6f7a8"; Phase=1; Parallel=$false; Title="Implement config.py TOML loader + schema validation";
       Files="src/teamtrafficlight/config.py, tests/test_config.py";
       Body="Implement config.py: TOML loader using stdlib tomllib, the four-step discovery order from plan.md §3.1, and the schema validation rules from §3.2–§3.3 (allowed presence tokens, in_call/camera vocabularies, named-color whitelist, RGB triple bounds, poll_interval_seconds >= 1, at least one condition). Reject bad configs with a clear error message. Includes tests/test_config.py covering happy path, each rejection rule, and discovery-order precedence." },
    @{ Key="T005@e5f7a8b9"; Phase=2; Parallel=$false; Title="Implement Teams log path resolver + polled tailer";
       Files="src/teamtrafficlight/detectors/teams_log.py, tests/test_log_tailer.py";
       Body="Implement detectors/teams_log.py log path resolver and polled tailer per plan.md §4.1: classic path first, new-Teams *.log newest-file fallback, return None if neither exists. Tailer supports startup backfill of ~1000 lines, incremental reads on each call, and rotation detection (current size smaller than last offset → reset to 0). Includes tests/test_log_tailer.py driving a temp file through append + truncation." },
    @{ Key="T006@f6a8b9c0"; Phase=2; Parallel=$false; Title="Add Teams presence + activity pattern matchers";
       Files="src/teamtrafficlight/detectors/teams_log.py, tests/test_log_patterns.py";
       Body="Extend detectors/teams_log.py with the presence and activity pattern matchers from plan.md §4.1. Three presence regexes over the 10 canonical tokens; three in-call and three not-in-call regexes; one incoming-ringing regex (logged only). Implement 'most recent match wins' across the tailer buffer. Includes tests/test_log_patterns.py with fixture log snippets covering every regex and the recency rule." },
    @{ Key="T007@a7b9c0d1"; Phase=3; Parallel=$true; Title="Implement Teams process presence detector";
       Files="src/teamtrafficlight/detectors/teams_process.py, tests/test_process.py";
       Body="Implement detectors/teams_process.py using psutil.process_iter(['name']) filtered for Teams.exe, ms-teams.exe, msteams.exe. Returns a bool. Includes tests/test_process.py with psutil monkeypatched to cover present, absent, and exception cases (exception → treated as 'not running' with a logged warning)." },
    @{ Key="T008@b8c0d1e2"; Phase=3; Parallel=$true; Title="Implement camera ConsentStore detector";
       Files="src/teamtrafficlight/detectors/camera_consent.py, tests/test_camera_consent.py";
       Body="Implement detectors/camera_consent.py per plan.md §4.3: build the encoded ConsentStore subkey path for the current user's Teams.exe, read LastUsedTimeStop via winreg, return True iff value equals 0. Return False (with a one-shot DEBUG log) when the subkey is absent. Includes tests/test_camera_consent.py with winreg monkeypatched for the three cases (subkey missing, LastUsedTimeStop == 0, non-zero)." },
    @{ Key="T009@c9d1e2f3"; Phase=4; Parallel=$false; Title="Implement state.py TeamsState + ConditionResolver";
       Files="src/teamtrafficlight/state.py, tests/test_resolver.py";
       Body="Implement state.py: the TeamsState dataclass and ConditionResolver.resolve(state, conditions) per plan.md §5, including the 'force presence to Offline when Teams is not running' rule and the built-in blue fallback when no condition matches. Includes tests/test_resolver.py that drives the full default-mapping table from spec.md §7 with synthetic TeamsState inputs and asserts the resolved color for every row." },
    @{ Key="T010@d0e2f3a4"; Phase=5; Parallel=$false; Title="Implement LIFX bulb discovery + selection";
       Files="src/teamtrafficlight/output/lifx_bulb.py, tests/test_bulb.py";
       Body="Implement bulb discovery and selection in output/lifx_bulb.py per plan.md §6: LifxLAN().get_lights(), match by [bulb].label, then by [bulb].mac, else first device. Log the chosen bulb's label at startup. Includes tests/test_bulb.py::test_selection with lifxlan monkeypatched covering all three selection branches." },
    @{ Key="T011@e1f3a4b5"; Phase=5; Parallel=$false; Title="Implement apply_color + named color map + retry posture";
       Files="src/teamtrafficlight/output/lifx_bulb.py, src/teamtrafficlight/colors.py, tests/test_bulb.py";
       Body="Implement apply_color(bulb, color) and the unreachable-bulb retry posture in output/lifx_bulb.py, plus the named-color → lifxlan preset map in colors.py (RED, ORANGE, YELLOW, GREEN, CYAN, BLUE, PURPLE, PINK, and the literal 'off' powering the bulb down). RGB triples convert to HSBK. All set_power / set_color calls are wrapped to log-and-continue on lifxlan exceptions. Extends tests/test_bulb.py with coverage for named, RGB, 'off', and unreachable cases." },
    @{ Key="T012@f2a4b5c6"; Phase=6; Parallel=$false; Title="Implement polling loop in cli.py";
       Files="src/teamtrafficlight/cli.py, tests/test_cli_loop.py";
       Body="Implement the polling loop in cli.py per plan.md §7: shared cadence reads log → process → (gated) camera → builds TeamsState → resolves color → applies bulb command only on transition → sleeps poll_interval_seconds. Includes the 30-second camera-gate grace window from §4.3 and the log-error-and-continue posture from §9. Includes tests/test_cli_loop.py with all detectors and the bulb stubbed, asserting transition-only command emission and that loop-body exceptions do not kill the loop." },
    @{ Key="T013@a3b5c6d7"; Phase=6; Parallel=$false; Title="Wire CLI entry point + signal handling + state restore";
       Files="src/teamtrafficlight/cli.py, src/teamtrafficlight/__main__.py, tests/test_cli_loop.py";
       Body="Wire the CLI entry point in cli.py and __main__.py: argparse for --config PATH and --verbose, logging configuration, signal.SIGINT handler that sets the stop flag, capture-original-state on startup, restore-on-shutdown. python -m teamtrafficlight must launch the loop end-to-end. Extends tests/test_cli_loop.py with a Ctrl+C simulation asserting original-state restore." },
    @{ Key="T014@b4c6d7e8"; Phase=7; Parallel=$false; Title="Author quickstart.md + link from feature README";
       Files="specs/001-teams-traffic-light/quickstart.md, specs/001-teams-traffic-light/README.md";
       Body="Author specs/001-teams-traffic-light/quickstart.md with: prerequisites (Windows, Teams desktop client, one LIFX bulb on the LAN), install via uv sync, copy config.toml.example to ./config.toml and edit, run python -m teamtrafficlight, expected log output on a state transition, and a note that main.py remains as the LIFX-only rainbow smoke test for verifying bulb connectivity independently of Teams. Update the feature README.md index to link quickstart.md." }
)

# Source-explicit deps from tasks.md
$explicitDeps = @{
    "T001@a1f3b2c4" = @()
    "T002@b2c4d5e6" = @("T001@a1f3b2c4")
    "T003@c3d5e6f7" = @("T001@a1f3b2c4")
    "T004@d4e6f7a8" = @("T001@a1f3b2c4","T003@c3d5e6f7")
    "T005@e5f7a8b9" = @("T001@a1f3b2c4")
    "T006@f6a8b9c0" = @("T005@e5f7a8b9")
    "T007@a7b9c0d1" = @("T001@a1f3b2c4","T002@b2c4d5e6")
    "T008@b8c0d1e2" = @("T001@a1f3b2c4")
    "T009@c9d1e2f3" = @("T004@d4e6f7a8","T006@f6a8b9c0","T007@a7b9c0d1","T008@b8c0d1e2")
    "T010@d0e2f3a4" = @("T001@a1f3b2c4")
    "T011@e1f3a4b5" = @("T010@d0e2f3a4")
    "T012@f2a4b5c6" = @("T009@c9d1e2f3","T011@e1f3a4b5")
    "T013@a3b5c6d7" = @("T012@f2a4b5c6")
    "T014@b4c6d7e8" = @("T013@a3b5c6d7")
}

# Additional cross-phase gates per dude-spec-import-to-beads (Phase N+1 depends on all of Phase N)
$phaseGateDeps = @{
    "T004@d4e6f7a8" = @("T002@b2c4d5e6")
    "T005@e5f7a8b9" = @("T004@d4e6f7a8")
    "T007@a7b9c0d1" = @("T006@f6a8b9c0")
    "T008@b8c0d1e2" = @("T006@f6a8b9c0")
    "T010@d0e2f3a4" = @("T009@c9d1e2f3")
}

$idMap = @{}
foreach ($t in $tasks) {
    $key = $t.Key
    $pmark = if ($t.Parallel) { "[P] " } else { "" }
    $title = "$key $pmark[Shared] $($t.Title)"
    $sourceDeps = $explicitDeps[$key]
    $depsLine = if ($sourceDeps.Count -eq 0) { "—" } else { ($sourceDeps -join ", ") }
    $desc = @"
spec: $specPath
Task: $key [Shared] $($t.Title)
Story: Shared — single end-to-end pipeline (spec uses Scenarios A–G, not prioritized US stories)
Files: $($t.Files)
Phase: $($t.Phase)
deps: $depsLine
Source: specs/001-teams-traffic-light/tasks.md

$($t.Body)
"@
    $issueId = New-Issue -Title $title -Description $desc -Priority "1" -Labels @("feature:teams-traffic-light","phase:$($t.Phase)","shared")
    $idMap[$key] = $issueId
    Write-Host "$key -> $issueId"
}

# Wire dependencies (explicit + phase-gate). bd dep add <dependent> <blocker>
$linkCount = 0
foreach ($key in $idMap.Keys) {
    $blockers = @()
    if ($explicitDeps.ContainsKey($key)) { $blockers += $explicitDeps[$key] }
    if ($phaseGateDeps.ContainsKey($key)) { $blockers += $phaseGateDeps[$key] }
    $blockers = $blockers | Select-Object -Unique
    foreach ($b in $blockers) {
        if (-not $idMap.ContainsKey($b)) { throw "Missing blocker mapping for $b" }
        $dependent = $idMap[$key]
        $blocker = $idMap[$b]
        & bd dep add $dependent $blocker --json | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "bd dep add $dependent $blocker failed" }
        $linkCount++
    }
}
Write-Host "Linked $linkCount dependency edges."

# Output the mapping for reference
$idMap | ConvertTo-Json | Set-Content -Path .beads\task-id-map.json -Encoding UTF8
Write-Host "Saved task ID map to .beads\task-id-map.json"
