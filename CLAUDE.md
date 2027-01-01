# ADARE (Automated Desktop Analysis framework for Reproducible Experiments)

Framework for detecting forensic artifact changes across OS/software versions using automated GUI actions in VMs.

## Architecture
- **adare/** – Host client: manages projects, VMs, experiments
- **adarevm/** – Guest agent: runs inside VM, executes playbooks via WebSocket
- **adare-cv-server/** – External GUI automation server (screenshot analysis with staged detection)
- **adare-ntfs/** – Optional Rust module that reads the disk of a stopped Windows guest (host-side backend; `make test-ntfs`)
- **adarelib/** – Shared utilities & test functions
- **docsrc/** – Documentation

## CV Server

`find_icon` suggests places on a reduced screenshot and compares each in color at full resolution
(`verified_search.py`, hit from 0.9). If nothing is found, `near_miss` names the most similar place.
`copies.py` marks places that show the same picture; the host clicks the top left one. The former search
(Canny, template, ORB, SIFT stages, weighted and merged) still runs with `ADARE_ICON_SEARCH=stages`.

- `make bench` counts right and wrong clicks of both searches on drawn screens and measures the time.
- Threads: `ADARE_CV_THREADS`, `ADARE_CV_MAX_THREADS`, `ADARE_CV_PARALLEL_STAGES`.
- Code (`adare-cv-server/`): `server.py` (tools, stages), `verified_search.py`, `copies.py`,
  `feature_matching.py` (matchers of the stages), `scale_search.py` (scales, threads), `result_cache.py`.
- `tests/test_find_icon_golden.py` pins the results of the stages: re-record only for an intended change.
- A failed search raises `TargetResolutionError` on the host; it never counts as "not found".

## Playbook Execution Model
**Database-driven approach** for scalability and forensic auditability:

### On Experiment Load (`adare experiment load`)
1. Parse playbook YAML file
2. Store **original YAML content** in `Playbook.original_yaml_content` (for variables/tests)
3. Serialize actions to `PlaybookItem` database models (JSON format)
4. Hash validation for integrity enforcement
5. On re-ingest (playbook set / reload), items an `ActionExecution` references are kept with
   `superseded = true` (audit trail), the rest deleted; "current playbook" queries filter
   `superseded = false` (`PlaybookApi.get_playbook_items`)

### On Experiment Execution (`adare experiment run`)
1. **Load actions from PlaybookItem database models** (no YAML parsing)
2. Reconstruct action objects via deserialization
3. Parse variables/tests from stored YAML (complex structures kept as YAML)
4. Execute using reconstructed Playbook object

### Benefits
- ✅ No YAML parsing overhead during execution
- ✅ Database-level caching and query optimization
- ✅ Complete audit trail with FK relationships to ActionExecution
- ✅ Integrity validation prevents tampering
- ✅ Scalable for analytics and web interfaces

## Database Schema Migrations

`create_all()` never ALTERs existing tables, so adding a column to an existing model needs a
migration or installs break with `no such column: ...`. `database/migrations/runner.py` applies
pending migrations automatically after every `create_all` (ledger table `schema_migration`);
`adare db migrate` / `db status` are the explicit commands.

Adding one: idempotent `upgrade(conn)` in `database/migrations/<name>.py` (never open a DB API
inside it — that recurses), then append a `Migration(...)` to `MIGRATIONS` — append only, never
reorder. Full recipe: `docsrc/source/architecture/database-migrations.rst`.

Database APIs share one engine per database file for the process (`database/api/base.py`), and
schema creation + migrations run once per file. Call `dispose_engines()` before deleting a database
file. Nested `with api:` blocks on one instance join the outer session; only the outermost commits.

## Test Execution Performance

### Testfunction Caching
**Problem**: Discovering testfunctions imports their Python modules, which is too slow to repeat for every test.

**Solution**: The agent loads the uploaded collections once per upload (`TestToolsMixin._load_testfunctions`).
- Loading starts in a worker thread right after `upload_testfunctions`; the first test waits for it if needed.
- A new upload replaces the loaded testfunctions and deletes the old directory. No VM restart is needed.
- A failed upload keeps the previous testfunctions.
- If a module fails to import during the preload, the first test loads again.

**Cost**: measured on a development Mac for all 17 collections: 0.2 s, or 1.5 s without bytecode, mostly
pandas/openpyxl for `excel`. Not measured in a guest.

### Test Timeouts
Tests support configurable timeouts via the `timeout` field:

**Default**: 120 seconds (2 minutes) - conservative with testfunction caching
- Most cached tests complete in <5 seconds
- Complex operations (Excel parsing, file operations) may need 30-60 seconds
- Default provides safety margin while catching truly hung operations

**YAML Configuration**:
```yaml
tests:
  - name: test_simple_file
    function: standard.file_exists
    # Uses default 120s timeout
    parameter:
      dst: /path/to/file

  - name: test_large_excel
    function: excel.validate_columns
    timeout: 300  # Override for very large files (5 minutes)
    parameter:
      dst: /path/to/huge.xlsx
```

**Timeout Flow**:
1. Action timeout (playbook YAML) overrides Test timeout (testfunction default)
2. WebSocket adds 10-second buffer for communication overhead
3. VM executes test within timeout limit

## Testing
- uv manages environments and the lock; the Makefile is the one place commands are written, and CI
  only calls make targets. Run tasks as `make <target>` (`make help`); a new task = a new target
  that CI calls, never a command copied into a workflow
- Unit suite: `make test` (extra pytest flags via `PYTEST_ARGS=...`; `live_vm` tests are deselected by default — never opt into them without being asked, they boot real VMs)
- Windows ARM devices or graphics driver changed: `ADARE_WINDOWS_ARM_IMAGE=<image> pytest tests/unit -m live_vm -k windows_arm` (in `adare/`, needs an idle host) starts Windows several times and looks for crashes and a second screen
- The root `tests/conftest.py` sets `ADARE_HOME` to a temp dir before adare is imported, so tests never touch `~/.adare`; code must resolve state paths via `config/configdirectory.py` (never `Path.home() / '.adare'`), and directories are created by `ensure_directories()` at CLI/webapi startup, not at import
- Guest code runs on the guests' Python 3.10, in `.venv-guest` (outside the 3.13 workspace, pinned by `requirements-guest-test.txt`; re-pin with `make lock-guest`): `make test-agent`, `make test-testfunctions-guest` and `make test-adarelib-guest` (CI job `guest`, Linux + Windows). Testfunction tests must not use `tests/conftest.py` or import `adare` (load modules via `adarelib.helper.module`). `adarevm/tests/test_contract.py` keeps the dispatch table equal to `adarelib`'s `Tool` enum
- Also `make test-testfunctions` (host Python, no libvirt needed), `make test-cv`, `make test-cov` (unit suite + coverage floor `COV_MIN`: raise it as coverage grows, never lower it), `make test-install` (real `make install` + `make update`)
- CI (`.github/workflows/tests.yml`) runs on every push/PR to dev and main: lint (+ `make ci-hygiene`: actionlint, gitleaks, large files, conflict markers, ruff/mypy pins in sync), unit (Linux with coverage floor, macOS), guest, CV server, docs (`make docs` fails on Sphinx warnings), install on Linux/macOS/Windows; keep it green
- Releases: tag `<package>-v<version>` on main → `release.yml` (`make release-check`, Tests, `make build`, GitHub Release; no PyPI). Steps in CHANGELOG.md's versioning policy; scripts tested in `adare/tests/unit/scripts/`
- Live-VM smoke (`live-smoke.yml`, `make smoke-live ENV=...`, `DESKTOP=1` adds `scripts/live_checks` for desktop guests) runs only on release tags and `workflow_dispatch`, on the self-hosted `adare-live` runner. Never add a `pull_request` trigger to it (public repo)
- Every built-in testfunction needs tests in `tests/unit/testfunctions/test_<collection>.py` and a reference page (enforced by `test_testfunction_coverage.py`)
- Experiments / interactive mode against real VMs are otherwise manual

## Code Quality
- `make lint` is CI's `lint` job: `ruff format --check` and `scripts/quality_ratchet.py`
  (which also fails on any mypy error in `adare.core`)
- The ratchet budgets legacy debt in `quality-baseline.json` (ruff per rule, mypy per error code,
  files >1000 lines). New debt fails; after paying some down run `make lint-baseline`. Never raise
  a budget (`--allow-increase`) to get a change through - fix the new violation instead
- `make lint-fix` applies formatting + safe autofixes. Review pyupgrade rewrites of runtime-evaluated
  annotations (class bodies, attrs/cattrs dicts): `Optional[any]` -> `any | None` crashed at import
- Guest-side code (adarevm, adarelib, testfunctions and their tests) is pinned to py310 in ruff's
  `per-file-target-version`; don't use 3.11+ syntax there
- ruff/mypy are pinned exactly in the `lint` group; bumping them = `make lint-baseline` in the same PR
- Lockfile-only Dependabot PRs get their budgets re-measured by `dependabot-baseline.yml`
  (`make lint-baseline-deps`, may raise them): library type changes move mypy counts without code changes
- `uv.lock` is committed and CI sets `UV_LOCKED=1`. Plain `uv sync` strips extras from `.venv`; use
  `make sync` (make targets sync `--inexact`, so they never strip anything). After a Homebrew libvirt upgrade: `uv lock -P libvirt-python`
- Record user-visible changes under **Unreleased** in `CHANGELOG.md`

## Guidelines
- Prefix temp logs with `CLAUDE:`
- Keep files <1000 lines
- Update docs when adding features
- Review flow & fix errors after changes
- Web API handlers never call a sync service on the event loop: plain `def` handlers, or `await asyncio.to_thread(...)` in async ones (services run their own `asyncio.run`; enforced by `tests/unit/adare/webapi/test_async_boundary.py`)
- never catch generic exception (with except Exception) - use more specific Excpetion that are expected instead