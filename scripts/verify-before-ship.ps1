# Local pre-ship verification gate.
#
# The per-change contract: use before pushing to `main` or before opening a
# PR. No hosted workflow repeats it; the Mac nightly checks `main` afterwards.
#
# Steps:
#   1. byte-compile every .py file under src/, app_web/, tray/, scripts/
#   2. static ratchet: no new duplicate block (jscpd via npx) or unused
#      import/variable (ruff F401,F841) or likely bug/security pattern (curated
#      ruff B/S set, S113 strict) beyond .static-ratchet-baseline.json.
#      Whole tree, never routed; exit 3 (a detector could not run) is NOT
#      CONFIRMED and fails, never a pass or a skip.
#   3. docs ratchet: no new issue reference, dated heading or changelog
#      heading in README.md or docs/**/*.md, and a README no larger than its
#      baseline, beyond .docs-ratchet-baseline.json. Whole tree, never
#      routed; exit 3 (a doc could not be read) is NOT CONFIRMED and fails.
#   4. comment ratchet: no file's count of `#NNN` issue references inside
#      source comments rises beyond .comment-ratchet-baseline.json. Whole
#      tree, never routed; exit 3 (a file could not be scanned) fails.
#   5. structure ratchet: no new file over 1,000 lines, function over 100
#      lines or directory over 40 modules, and no baselined one growing,
#      beyond .structure-ratchet-baseline.json; the root folders must match
#      the `service` shape plus extra_roots. Whole tree, never routed; exit 3
#      (git unusable, an unparseable file, an unknown shape) fails.
#   6. instruction ratchet: no CLAUDE.md / AGENTS.md / skill file gains a prompt-audit
#      lint-rule hit or passes a size cap beyond .instruction-ratchet-baseline.json.
#      Whole tree, never routed; exit 3 (could not measure) fails.
#   7. doc-refs ratchet: no README.md / CLAUDE.md / docs/**/*.md reference to a repo
#      path, module, relative link or loopback port that does not exist, beyond
#      .doc-refs-ratchet-baseline.json. Whole tree, never routed; exit 3 (could not
#      measure) fails.
#   8. dead-code ratchet: no Python function, class or method that nothing in the repo
#      refers to, beyond .dead-code-ratchet-baseline.json. Whole tree, never routed
#      (deleting the last caller strands a definition elsewhere); exit 3 (git
#      unusable, a file that does not parse) fails.
#   9. conventions ratchet: no file's hit count for an enabled rule (`rules` under
#      [conventions_ratchet] in .fleet.toml) rises beyond .conventions-ratchet-baseline.json.
#      Whole tree, never routed; exit 3 (git unusable, a file that does not parse)
#      fails.
#   10. mmd history check (repo-specific, not vendored): no docs/**/*.mmd diagram
#      carries a #NNN issue reference -- the vendored docs ratchet only scans
#      .md files, so a hand-authored diagram is otherwise a blind spot for the
#      same "history belongs in git/issues, not docs" convention. Zero-tolerance,
#      no baseline; exit 3 (a file could not be read) fails.
#   10a. readme model placement check (repo-specific, not vendored): README.md's
#      Setup section never restates two or more per-model (~N GB) sizes in one
#      paragraph -- that placement/rotation list lives only in
#      config/models.yaml. Zero-tolerance, no baseline; exit 3 (README.md could
#      not be read) fails.
#   10b. runtime write ratchet: no file's count of write targets resolving under a
#      code folder (src, app_web, tray, scripts) rises beyond
#      .runtime-write-ratchet-baseline.json. Whole tree, never routed; exit 3 (a
#      new target it cannot resolve) fails.
#   10c. usage track ratchet: no file's count of untracked controls, untracked
#      sheets or built ids in app_web/static rises beyond
#      .usage-track-ratchet-baseline.json, and the usage log is wired. Whole tree,
#      never routed; exit 3 (a file that cannot be read or closed) fails.
#   10d. ux surface ratchet: no surface root without a `data-surface` id, id without an
#      entry in docs/ux-surfaces.yaml, entry no element carries, id on two surfaces, link to
#      no entry, beyond .ux-surface-ratchet-baseline.json; also a map that does not
#      render, and a change that commits the generated docs/ux-surface-map.md. Whole
#      tree, never routed; exit 3 (a file that cannot be read or closed) fails.
#   10e. request budget ratchet: no fixed-rate browser poll that reaches the server, poll
#      under 2 s, undeclared fast server loop, directory walk in a request handler, submit
#      to the shared default pool, or missing request-timing middleware beyond
#      .request-budget-ratchet-baseline.json. Whole tree, never routed; exit 3 (a file that
#      cannot be read, JS that never closes, Python that does not parse) fails.
#   10f. windows only ratchet: no test module gains a use of a Windows-only module,
#      attribute or environment variable, or a planted .exe install lookup, without the
#      `windows_only` marker the Mac nightly excludes, beyond
#      .windows-only-ratchet-baseline.json. Whole tree, never routed; exit 3 (git
#      unusable, a test module that cannot be read or parsed) fails.
#   10g. probe fake ratchet: no declared process, port or listener probe module lacks a
#      test faking each platform's probe output beyond .ratchets/probe-fake.json, and no
#      branch changes one without changing a test that reaches it. A probe-touching diff
#      prints `MAC_NIGHTLY: unverified`, a state of its own and no part of the pass. Whole
#      tree plus the diff, never routed; exit 3 (git unusable, no merge base, a file that
#      cannot be read or parsed) fails.
#   10h. install standard ratchet: no installer module missing, undeclared or behind
#      project-scaffolding's, no [install.migrate] that does not parse, and no
#      docs/install.md without its Install, Update and Migrate sections, beyond
#      .ratchets/install-standard.json. Whole tree, never routed; exit 3 (a module or
#      the playbook cannot be read) fails.
#   10h2. port host ratchet: no script or code file gains a literal port, private host or
#      local hub address beyond .ratchets/port-host.json.
#   10h3. clean tree ratchet: a start of the isolated hub changes no tracked or unignored
#      file beyond .ratchets/clean-tree.json.
#   10i. personal data ratchet: no tracked file gains a local user path, a personal email
#      address, the owner's handle as a value or a word from the machine-local term list
#      beyond .ratchets/personal-data.json (LICENSE excluded). Whole tree, never routed;
#      exit 3 (no term list to read, a file that cannot be read or parsed) fails.
#   11. `pytest -q` (unit tests, no GPU / no real CLIs); stages 11-12 run inside
#      the runtime write probe (--snapshot before, --probe after), which fails on
#      any untracked or ignored file they leave under a code folder. The unit run
#      is recorded in the machine-local run ledger by scripts/unit_ledger.py.
#   11b. test value ratchet (fleet_ratchets.test_value_ratchet): reads that run and
#      fails when a new test module shows no value (the `new-test-value` rule
#      alone); exit 3 (no ledger, no coverage map) fails too.
#   12. e2e, routed by the diff (scripts/e2e_route.py wraps classify_e2e.py and
#      the .fleet.toml [e2e] rules): nothing for a docs/backend-only diff, a
#      smoke target or one surface's slice for a narrow one, otherwise
#      `pytest tests/e2e -q --browser chromium --junitxml=data/e2e-junit.xml`.
#      Anything the router cannot read runs the full suite, never less.
#
# Stops on the first failure.
#
# Verdict line: the last stdout line is `GATE-RESULT: PASS` or `GATE-RESULT: FAIL`
# on every path that can still run code. Never pipe the gate when its exit code
# matters (a pipeline reports its last command's status, so `... | tail -40`
# turns a red run green); a caller that cannot avoid a pipe asserts on that line.
# A run with no such line is not a pass. Exit codes are the failing stage's own.

$ErrorActionPreference = "Stop"

# gate-verdict:begin
# The verdict is the last stdout line of every path that can still run code. A
# terminating error under the "Stop" preference above would otherwise print to
# stderr only and exit 1, leaving a piped caller an empty, apparently clean run,
# so the trap reports it on stdout first. The exit code is the failing stage's
# own (1 for the trap and a missing .venv); the verdict only names pass or fail.
function Write-GateResult($verdict) {
    Write-Host "GATE-RESULT: $verdict"
}

function Complete-Gate([int]$Code) {
    Write-GateResult $(if ($Code -eq 0) { "PASS" } else { "FAIL" })
    exit $Code
}

trap {
    Write-Host ""
    Write-Host "[FAIL] the gate aborted on an unhandled error:" -ForegroundColor Red
    Write-Host ("       {0}" -f $_.Exception.Message) -ForegroundColor Red
    Complete-Gate 1
}
# gate-verdict:end

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    Write-Host "❌ .venv\Scripts\python.exe not found at $Python" -ForegroundColor Red
    Complete-Gate 1
}

# gate-step:begin
function Step($label, $block) {
    Write-Host ""
    Write-Host "▶ $label" -ForegroundColor Cyan
    & $block
    if ($LASTEXITCODE -ne 0) {
        Write-Host "❌ $label failed (exit $LASTEXITCODE)" -ForegroundColor Red
        Complete-Gate $LASTEXITCODE
    }
    Write-Host "✅ $label" -ForegroundColor Green
}
# gate-step:end

Step "byte-compile" {
    & $Python -m compileall -q src app_web tray scripts
}

Step "static ratchet" {
    # The wrapper maps the script's exit 3 to NOT CONFIRMED
    # (tests/unit/ratchets/test_static_ratchet_gate.py pins it); call it, never
    # fleet_ratchets.static_ratchet directly.
    & $Python -m scripts.gates.static_ratchet_gate
}

Step "docs ratchet" {
    # Same shape: the wrapper maps exit 3 (a doc could not be read) to NOT
    # CONFIRMED (tests/unit/ratchets/test_docs_ratchet_gate.py pins it); call it, never
    # fleet_ratchets.docs_ratchet directly.
    & $Python -m scripts.gates.docs_ratchet_gate
}

Step "comment ratchet" {
    # No gate wrapper needed (unlike static/docs ratchet): exit 3 (a file
    # could not be scanned) already propagates as a failure here, same as
    # exit 1/2 — never a pass or a skip.
    & $Python -m fleet_ratchets.comment_ratchet
}

Step "structure ratchet" {
    # Same as the comment ratchet: Step fails on any non-zero exit, so exit 3
    # (git unusable, an unparseable file, an unknown shape) is a failure here,
    # never a pass or a skip.
    & $Python -m fleet_ratchets.structure_ratchet
}

Step "instruction ratchet" {
    # Same as the comment and structure ratchets: Step fails on any non-zero
    # exit, so exit 3 (could not measure) is a failure here, never a pass or a
    # skip.
    & $Python -m fleet_ratchets.instruction_ratchet
}

Step "doc-refs ratchet" {
    # Same as the instruction ratchet: Step fails on any non-zero exit, so
    # exit 3 (could not measure) is a failure here, never a pass or a skip.
    & $Python -m fleet_ratchets.doc_refs_ratchet
}

Step "dead-code ratchet" {
    # Same as the doc-refs ratchet: Step fails on any non-zero exit, so
    # exit 3 (could not measure) is a failure here, never a pass or a skip.
    & $Python -m fleet_ratchets.dead_code_ratchet
}

Step "conventions ratchet" {
    # Same as the dead-code ratchet: Step fails on any non-zero exit, so exit 3
    # (git unusable, a file that does not parse) is a failure here, never a pass
    # or a skip.
    & $Python -m fleet_ratchets.conventions_ratchet
}

Step "runtime write ratchet" {
    # Same as the conventions ratchet: Step fails on any non-zero exit, so exit 3
    # (a new write target it cannot resolve) is a failure here, never a pass or
    # a skip.
    & $Python -m fleet_ratchets.runtime_write_ratchet
}

Step "usage track ratchet" {
    # Same as the runtime write ratchet: Step fails on any non-zero exit, so exit 3
    # (a file that cannot be read, or JS that never closes) is a failure here, never
    # a pass or a skip.
    & $Python -m fleet_ratchets.usage_track_ratchet
}

Step "ux surface ratchet" {
    # Same as the usage track ratchet: Step fails on any non-zero exit, so exit 3
    # (a file that cannot be read, or JS that never closes) is a failure here, never
    # a pass or a skip.
    & $Python -m fleet_ratchets.ux_surface_ratchet
}

Step "design lint ratchet" {
    # Design lint: a new design-system contract finding, or a vendored UI file edited here, fails the ship; exit 3 (not confirmed) fails too.
    & $Python -m fleet_ratchets.design_lint_ratchet
}

Step "request budget ratchet" {
    # Same as the ux surface ratchet: Step fails on any non-zero exit, so exit 3
    # (git unusable, a file that cannot be read, JS that never closes, Python that
    # does not parse) is a failure here, never a pass or a skip.
    & $Python -m fleet_ratchets.request_budget_ratchet
}

Step "windows only ratchet" {
    # Same as the request budget ratchet: Step fails on any non-zero exit, so exit 3
    # (git unusable, a test module that cannot be read or parsed) is a failure here,
    # never a pass or a skip.
    & $Python -m fleet_ratchets.windows_only_ratchet
}

Step "probe fake ratchet" {
    # Same as the windows only ratchet: Step fails on any non-zero exit, so exit 3
    # (git unusable, no merge base, a file that cannot be read or parsed) is a failure
    # here, never a pass or a skip.
    & $Python -m fleet_ratchets.probe_fake_ratchet
}

Step "install standard ratchet" {
    # Same as the probe fake ratchet: Step fails on any non-zero exit, so exit 3
    # (an installer module or the playbook cannot be read, or the migration module
    # does not load) is a failure here, never a pass or a skip.
    & $Python -m fleet_ratchets.install_standard_ratchet
}

Step "port host ratchet" {
    # Called directly: any non-zero exit fails, so exit 3 (git unusable, a file that cannot
    # be read or parsed) stops the gate.
    & $Python -m fleet_ratchets.port_host_ratchet
}

Step "clean tree ratchet" {
    # Boots the isolated e2e hub once on a free port. Exit 3 (the smoke could not start or
    # stop) is a failure here, never a pass or a skip.
    & $Python -m fleet_ratchets.clean_tree_ratchet
}

Step "mmd history check" {
    # Repo-specific, not vendored: docs_ratchet.py (vendored) only scans .md
    # files by its own suffix check, so a hand-authored .mmd diagram never
    # gets the "no issue references" convention applied to it. Same Step
    # semantics as the ratchets above: exit 3 (a file could not be read) is a
    # failure here, never a pass or a skip.
    & $Python scripts/gates/mmd_history_check.py
}

Step "readme model placement check" {
    # Repo-specific, not vendored: catches README.md's Setup section
    # restating per-model/per-host sizes that belong only in
    # config/models.yaml. Same Step semantics as the checks above: exit 3
    # (README.md could not be read) is a failure here, never a pass or a skip.
    & $Python scripts/gates/readme_model_placement_check.py
}

Step "glossary ratchet" {
    # Called directly: any non-zero exit fails, so exit 3 (not confirmed) stops the gate.
    & $Python -m fleet_ratchets.glossary_ratchet
}

Step "personal data ratchet" {
    # Called directly, like the glossary ratchet: any non-zero exit fails, so exit 3 (no
    # term list to read, a file that cannot be read) is never a pass or a skip.
    & $Python -m fleet_ratchets.personal_data_ratchet
}

Step "security ratchet" {
    # Maintained scanners (ruff bandit codes, Semgrep, pip-audit, gitleaks) keyed into one baseline. Called
    # directly: any non-zero exit fails, so exit 3 (a listed scanner missing or silent) stops the gate.
    & $Python -m fleet_ratchets.security_ratchet
}

# Runtime write probe, first half: what already sits untracked or ignored under
# the code folders, so the probe after the test runs names only what they wrote.
$runtimeSnapshot = Join-Path ([IO.Path]::GetTempPath()) "runtime-write-snapshot-$PID.json"
Step "runtime write probe (snapshot)" {
    & $Python -m fleet_ratchets.runtime_write_ratchet --snapshot $runtimeSnapshot
}

# The unit run is recorded in the run ledger, which the test value ratchet reads right
# after. The ledger is this machine's history, shared by every worktree, so it sits
# outside the tree. The browser suite stays out: it is diff-routed, so a run without
# it would drop its modules from the baseline.
$tvState = & $Python -c "from src.runtime_data import runtime_data_dir; print(runtime_data_dir('local-llm-hub') / 'test-value')"
if ($LASTEXITCODE -ne 0 -or -not $tvState) {
    Write-Host "[FAIL] the test value state folder could not be resolved (src.runtime_data)" -ForegroundColor Red
    Complete-Gate 1
}
$tvLedger = Join-Path $tvState "gate-unit-ledger.jsonl"
$tvMap = Join-Path $tvState "test-value-coverage-map.json"
$tvRun = [guid]::NewGuid().ToString("N")

Step "pytest (unit)" {
    & $Python scripts/unit_ledger.py run --ledger $tvLedger --label gate --run-id $tvRun -- $Python -m pytest -q -p scripts.unit_ledger_pytest --ignore=tests/e2e
}

Step "test value ratchet" {
    # Runs after the tests it reads. Any non-zero exit fails, so exit 3 (not confirmed) stops the gate.
    & $Python -m fleet_ratchets.test_value_ratchet --rules new-test-value --ledger $tvLedger --run-id $tvRun --coverage-map $tvMap --probe-dir scripts/spawn_probe
}

# Diff-proportionate e2e: the router prints E2E_* lines and owns the
# fail-safe (scripts/e2e_route.py). The only doubt left here is the wrapper
# itself dying before it prints a tier, which also runs the whole suite.
$tier = "full"; $e2eTarget = "tests/e2e"; $e2eBrowsers = "chromium"
$routeReason = "e2e router gave no verdict -- running the full suite (fail-safe)"
$routeOut = & $Python -m scripts.e2e_route
$routeExit = $LASTEXITCODE
$kv = @{}
foreach ($line in $routeOut) {
    if ($line -match '^(E2E_[A-Z_]+)=(.*)$') { $kv[$matches[1]] = $matches[2] }
}
if ($routeExit -eq 0 -and $kv["E2E_TIER"]) {
    $tier = $kv["E2E_TIER"]
    $e2eTarget = $kv["E2E_PYTEST_TARGET"]
    $e2eBrowsers = $kv["E2E_BROWSERS"]
    $routeReason = $kv["E2E_REASON"]
}

if ($tier -eq "skip") {
    Write-Host ""
    Write-Host "▶ pytest (e2e) · skipped, diff touches no e2e surface" -ForegroundColor Cyan
    Write-Host "   reason: $routeReason" -ForegroundColor DarkGray
    Write-Host "✅ pytest (e2e) skipped" -ForegroundColor Green
} else {
    Write-Host ""
    Write-Host "e2e routing: $tier" -ForegroundColor Cyan
    Write-Host "   reason: $routeReason" -ForegroundColor DarkGray
    # A surface slice over several modules arrives space-joined; pytest needs
    # each as its own argument.
    $e2eArgs = @($e2eTarget -split '\s+' | Where-Object { $_ })
    foreach ($b in ($e2eBrowsers -split ',' | Where-Object { $_ })) {
        $e2eArgs += @("--browser", $b)
    }
    Step "pytest (e2e · ${tier}: $e2eTarget · $e2eBrowsers)" {
        # JUnit record of the run: /e2e-audit reads per-test seconds from it
        # ([e2e] junit_xml in .fleet.toml). Git-ignored, overwritten each run.
        & $Python -m pytest @e2eArgs -q --junitxml=data/e2e-junit.xml
    }

    if ($tier -eq "static") {
        Write-Host "[SKIP] request budget on webkit - an inert-asset diff runs only the smoke target" -ForegroundColor DarkGray
    } else {
        # The Mac nightly runs the request-budget tests on WebKit, which the Chromium
        # slice above never does. 0 passed; 4 (WebKit not installed) and 5 (the repo
        # has no budget test) are "not run", printed as such and never as a pass;
        # anything else, 3 (not confirmed) included, fails the gate.
        Write-Host ""
        Write-Host "▶ request budget on webkit" -ForegroundColor Cyan
        & $Python "scripts/tools/webkit_budget_check.py"
        $webkitBudget = $LASTEXITCODE
        if ($webkitBudget -eq 0) {
            Write-Host "✅ request budget on webkit" -ForegroundColor Green
        } elseif ($webkitBudget -eq 4) {
            Write-Host "[NOT RUN] request budget on webkit - WebKit is not installed here, so the nightly's engine was not checked" -ForegroundColor Yellow
        } elseif ($webkitBudget -eq 5) {
            Write-Host "[NOT RUN] request budget on webkit - no request-budget test in this repo" -ForegroundColor Yellow
        } else {
            Write-Host "❌ request budget on webkit failed (exit $webkitBudget)" -ForegroundColor Red
            Complete-Gate 1
        }
    }
}

Step "runtime write probe" {
    # Second half: any file the unit and e2e runs left under a code folder.
    & $Python -m fleet_ratchets.runtime_write_ratchet --probe $runtimeSnapshot
}

Write-Host ""
Write-Host "🚀 all green" -ForegroundColor Green
Complete-Gate 0
