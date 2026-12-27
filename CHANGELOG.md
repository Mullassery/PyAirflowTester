# Changelog

All notable changes to PyAirflowTester are documented in this file.
Format loosely follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Fixed
- `score --compare <ref>` compares against that git ref. It used to print the name and
  compare nothing.
- The SLA part of the health score follows defined SLAs. It used to add 10 points
  whenever a critical node existed, so overall scores can change.

## [0.7.0] - 2026-12-24

### Added
- Runtime analysis, which was a stub until now. `Analyzer` reads Airflow's metadata database
  (SQLite, PostgreSQL or MySQL, never writing) and dbt `run_results` files: failed runs and where
  they began, failing and flaky tasks, failures that stop other tasks and DAGs, blast radius
  across tasks, DAGs and dbt nodes, dbt test failures and flaky dbt tests, and static findings
  joined with real failures (`Analyzer.correlate`). New command `pyairflowtester runtime`;
  `connect` now connects. New extras `postgres` and `mysql`.
- DAG findings carry `file`, the DAG file they are in.
- `.github/workflows/release.yml`: on a `v*` tag, builds the wheel and sdist, installs and imports
  them on Linux, macOS and Windows, publishes to PyPI and attaches the files to the GitHub
  release. Publishing needs a `PYPI_API_TOKEN` secret, or a PyPI trusted publisher with the
  repository variable `PYPI_TRUSTED_PUBLISHING=true`; without either the publish job fails
  and says so.

### Changed
- Development status is beta. Reading a MySQL metadata database stays alpha.
- `AnalyzerNotImplementedError` is gone: nothing raises it any more. Failing to read the database
  raises `AirflowConnectionError`, and asking about an unknown DAG, task or model
  `UnknownResourceError`.

### Fixed
- `scan` skipped DAG files in subfolders without saying so. Airflow loads them, so `scan` reads
  them too.
- SARIF reports named the import, setting or DAG where the file belongs, and gave no line, so
  GitHub could not show findings in the code. They now name the file and line. Run `scan` from
  the repository's root.
- HTML and Markdown reports did not escape text taken from the scanned files.
- The column lineage and OpenLineage tests in `tests/` were never run, in CI either. They are now.
- PAIF reports put findings about imports and deprecated operators (AFW003, AFW015) on a DAG named
  after the module or operator, such as `airflow.dag:pandas`. They are now on the DAG itself.

## [0.6.0] - 2026-12-14

### Added
- `pyairflowtester family [--json] [--inbox DIR] [--no-probe]`: which tools of the Data Pipeline
  Reliability & Quality family are installed (versions, what each covers, and any found on
  `PATH` that cannot run), which pipeline phases none of them covers, and each tool's newest
  report in the findings inbox. Every PAIF report carries the same view under
  `provenance.family` (`PAIF_FAMILY=0` leaves it out).
- `scan --format paif` with every DAG and `airflow.cfg` finding on `airflow.dag:<dag_id>`, and
  `scan --fail-on SEVERITY` (default `never`, as before). Part of the Data Pipeline Reliability & Quality family: findings are written as PAIF 1.0, the family's shared format, and with `PAIF_OUTPUT_DIR` set a copy goes to the family's inbox, where PyTaskWireCheck merges them.
- `scan --format json` with `--dags` and `--dbt` reports `dbt_tasks`: each task that runs dbt, its
  verbs, selectors, and the dbt nodes they select (dbt's selector syntax, including graph
  operators and intersections); `state:`/`config:` selectors are listed as unresolved.
- Rules AFW016 (clock calls in task code), AFW017 (dynamic `start_date`), AFW018 (catchup without
  `max_active_runs`), AFW019/AFW020 (personal data in task logs / XCom), AFW021 (dbt selectors
  that match no dbt node).
- Python AST DAG parser (`python/pyairflowtester/dag_parser.py`) now populates the
  three metadata fields previously only computed by the unshipped Rust DAG parser:
  `max_task_depth` (longest `>>`/`<<`/`set_upstream`/`set_downstream` dependency
  chain), `dynamic_dag_detected` (loops, `globals()`, task groups, `expand()`), and
  `external_dependencies` (external systems inferred from operator classes,
  `conn_id` values, SQL strings, and imports). Exposed as `DagParser`,
  `parse_dag_code`, `parse_dag_file`, and `parse_dag_directory`, plus
  `DagDefinition.to_dict()` and the `pyairflowtester parse-dags` CLI command
  (`--format json` for machine-readable output). Adds focused tests for linear,
  branching, dynamic, and external-dependency DAG fixtures.

### Deprecated
- DBT001-DBT003 (PyDBTGuard owns dbt analysis), the `dependency` commands and `openlineage`
  (PyBlastRadius owns the cross-system graph). They keep working and print a notice.

### Fixed
- With no violations, `scan --output` wrote no report at all; it now writes one.
- PAIF reports are scoped by DAG folder, so scanning a second folder no longer replaces the first
  folder's findings in the inbox. A failed PAIF write exits 2 with the path and reason.

### Removed
- The unwired PyO3 experiment (`src/*.rs`, `Cargo.toml`, `Cargo.lock`, `.cargo/`) is no
  longer on `main`; it is preserved on the `experiment/rust-core` branch. CI's Rust job and
  `cargo audit` step, the Dependabot cargo entry, and the `*-rust` Makefile targets went
  with it. The shipped wheel was already pure Python, so installs are unaffected.

### Changed
- Audited the unwired Rust crate (`src/*.rs`) against the Python implementation and
  decided not to ship or expose it. The crate duplicates Python parsing/scoring, has no
  production rules, and its PyO3 surface contains stubs (`evaluate_rules` fabricates
  `info` findings; `PyRuleEngine` cannot register or evaluate rules). Its DAG parser is
  real but overlaps the Python AST parser and AFW001/AFW003, and `cargo test`/`cargo build`
  still fail to link on macOS arm64. README and `docs/internal/ROADMAP_HONEST.md` now document this
  precisely, including the crate's current `cargo audit` advisories.
- Removed the opportunistic `pyairflowtester._core` import and its `None` placeholder
  exports (`PyRule`, `PyDagParser`, `PyScorer`, etc.) from `pyairflowtester/__init__.py`.
  The shipped package now exposes only Python features that actually exist.
- `make test` runs the shipped Python suite instead of `cargo test`, and `make build` uses
  the real hatchling build (`python -m build`) instead of the removed maturin packaging
  path. Rust-only lint/format/test commands are separate, clearly optional targets.
- Aligned `__version__` (package and `dependency_intelligence`) and the Cargo package
  version with the 0.5.4 distribution version.

## [0.5.4] - 2026-10-18

### Changed
- `examples/github_workflow.yml` is now explicitly labelled as a
  non-production template and no longer swallows errors from the risk-score
  step; the report-first behavior is documented so the example is not
  mistaken for a silent, non-blocking quality gate (RECHECK-006).

## [0.5.3] - 2026-10-17

### Fixed
- Audit remediation: security hardening, correctness fixes, and lint/CI gates.

## [0.5.2] - 2026-10-12

### Fixed

- **`DagParser::calculate_max_depth` (`src/dag_parser.rs`) was a fake stub** that
  ignored its input entirely and returned a hardcoded `5` for every DAG. It now builds
  the real dependency graph from the DAG source — `>>`/`<<` chains (including list
  operands like `[a, b] >> c`), and `task.set_upstream(...)`/`task.set_downstream(...)`
  calls — resolving operator variable names to their declared `task_id`, and returns the
  number of tasks in the longest dependency chain (a linear   `a >> b >> c` = 3; an
  all-independent DAG = 1; an empty DAG = 0). Adds 7 regression tests covering linear
  chains, diamonds, list operands, `<<`, `set_upstream`, and `set_downstream`.
- **`DagParser::detect_cycles` (`src/dag_parser.rs`) never detected a real cycle** — its
  primary pattern used a `\1` backreference, which the `regex` crate does not support, so
  `Regex::new` always returned `Err` and the pattern was silently skipped by the
  `if let Ok(re)` guard; the only other pattern was a loose `.set_upstream(...).set_upstream`
  substring match. Replaced with a real DFS over the dependency graph (shared with the
  depth calculation) that reports back edges; adds 4 regression tests (acyclic, `a>>b>>c>>a`,
  self-loop, and a `set_upstream` two-node cycle).
- **`dependency_intelligence.__version__` was frozen at `0.4.0`** and never tracked the
  distribution (by `0.5.1` it was two releases behind). Synced to the distribution
  version and documented as such.
- **`Cargo.toml`'s package `version` was still `0.5.0`** while `pyproject.toml` and both
  Python `__version__`s were `0.5.1`; all four are now aligned.

- **`Scorer.calculate_risk_score` (`scoring.py`) had its severity-to-risk direction
  inverted — the core formula behind the `pyairflowtester score` command.** A violation
  set made entirely of `critical`-severity findings scored **0.0/100 ("low" risk)**, while
  a single `info`-severity finding scored **~99/100 ("critical" risk)** — worse violations
  produced a *lower* risk score. A clean scan with zero violations scored **100.0
  ("critical")**, the worst possible rating for a project with nothing wrong. Root cause:
  `base_risk = (1.0 - avg_severity) * 100.0` (inverted) plus `if not violations: return
  100.0` (also inverted), while `categorize_risk` and every caller (the CLI's "Overall
  Risk" display, README's CI-gating use case) assume higher score = higher risk. Fixed to
  `base_risk = avg_severity * 100.0` and a no-violations score of `0.0`. The existing test
  (`test_risk_score_no_violations`) asserted the old, wrong behavior (`score == 100.0`) and
  has been corrected; `test_risk_score_with_violations` only asserted `0 <= score <= 100`,
  which passes regardless of direction and didn't catch this. Added
  `test_risk_score_increases_with_severity` to assert the correct direction going forward.
- **`AirflowDatasetParser.parse_dataset_connections` (`dependency_intelligence/parsers.py`)
  never detected the idiomatic positional form `Dataset("s3://...")`** — only the rarer
  `Dataset(uri="...")` keyword form, via the same bug already fixed for `DAG()`'s `dag_id`
  in v0.3.0 but never applied to `Dataset`'s `uri`. The existing regression test used
  `Dataset("s3://bucket/path")` (positional) as its sample input but asserted `len(datasets)
  > 0 or True` — a tautology that passes regardless of what the parser returns, so it never
  caught that the parser returned an empty list for its own test fixture. Fixed to handle
  both positional and keyword forms; the test now asserts the real, non-empty result.
- **`dependency_intelligence/cli.py`'s `build` command's `--datasets` option was accepted by
  click and then silently discarded** — the function body always called
  `UnifiedGraphBuilder.build_unified_graph(..., dataset_files=[])` regardless of what
  `--datasets` pointed at, so passing it had zero effect and no error. Wired it through the
  same way `--dags` already was.
- **`AirflowDatasetParser.build_dataset_graph`'s dataset node IDs used Python's built-in
  `hash()`** (`f"dataset_{hash(dataset_uri)}"`), which is randomized per-process
  (`PYTHONHASHSEED`) unless pinned — the same dataset URI got a different node ID on every
  separate CLI invocation, which would silently break anything expecting a stable ID for the
  same input across process runs (e.g. diffing two graph snapshots for drift). This was
  latent/unreachable before the `--datasets` fix above (nothing wired dataset files into a
  real command path); fixed to a stable `hashlib.sha256`-based ID, the same technique
  `DependencyGraphEngine._graph_content_hash` already uses for exactly this reason.
- **`rules/dag.py`'s `ExpensiveImportsRule` (AFW003) regex was missing a trailing `\b`** —
  `import pandasql`, `import numpydoc`, and `import torchvision` were all misreported as
  the expensive imports "pandas", "numpy", and "torch" respectively, because the pattern
  matched on the module name as a plain substring prefix. Added the missing word boundary.

## [0.5.1] - 2026-09-22

### Fixed

- **All 36 mypy errors resolved; `|| true` removed from CI's mypy step** (`ci.yml`) — mypy
  now actually gates CI instead of always exiting 0.
- `dependency_intelligence/observability.py`'s `AlertManager.thresholds` was typed
  `Dict[str, Dict[str, float]]` but actually stores a nested `{"warning": float, "critical":
  float}` dict per metric type (the runtime code already indexed it correctly); corrected the
  annotation to `Dict[str, Dict[str, Dict[str, float]]]`.
- `dependency_intelligence/graph.py`'s `get_critical_path` inner `dfs` helper was declared to
  return `List[str]` but never returned a value and its result was never used by callers;
  retyped to `-> None` to match actual behavior.
- `dependency_intelligence/graph.py`'s `detect_cycles` returned `Any` from the cache instead
  of the declared `List[List[str]]`; added an explicit cast.
- `dependency_intelligence/parsers.py`'s `UnifiedGraphBuilder.build_unified_graph` had
  implicitly-Optional parameters typed as non-Optional (`dag_files: List[str] = None`, etc.),
  which was also the root cause of a real type-contract mismatch at 8 call sites in
  `dependency_intelligence/cli.py` and `web/app.py` (`dbt_manifest` passed as `str | None`
  into a `str`-typed parameter); parameters are now properly `Optional[...]`-typed.
- `dependency_intelligence/analytics.py`'s `SLAValidator.validate_node` narrowed
  `sla_target: Optional[str]` with an explicit `is not None` guard before use.
- `dependency_intelligence/parsers.py`'s DAG/dataset AST parsers now explicitly coerce
  `ast.Constant.value` to `str` for `dag_id`/`task_id`/dataset `uri` extraction.
- Missing type annotations added across `rules/dbt.py`, `scanner.py`,
  `dependency_intelligence/models.py`, `dependency_intelligence/graph.py`,
  `dependency_intelligence/analytics.py`, `dependency_intelligence/parsers.py` (mechanical,
  no behavior changes).
- No regressions: `pytest python/tests/` still 205 passed, `ruff check python/` and `black
  --check python/` still clean.

## [0.5.0]

### Added

- **Web dashboard (`pyairflowtester serve`)** — `python/pyairflowtester/web/app.py`.
  The unified graph engine (DAG/dbt node analytics, `DashboardBuilder`) was
  previously CLI-only; `DashboardBuilder`'s output is now also served as a real
  browsable FastAPI app (node list, per-node dashboard, health dashboard),
  rendered as actual HTML tables rather than a JSON dump. Optional `web` extra
  (`fastapi`, `uvicorn`, `jinja2`) — `pip install pyairflowtester[web]`.

## [0.4.0]

### Added

- **Tiered cache (L1 in-memory + L3 SQLite)** — `dependency_intelligence/cache.py`.
  `DEPENDENCY_CACHING_STRATEGY.md` sketched a 4-layer design (L1 Memory, L2
  Redis, L3 SQLite, L4 DuckDB) that had never actually been implemented in
  code. `InMemoryCache` (thread-safe LRU with real per-entry TTL) and
  `SqliteCache` (WAL-mode, multi-process-safe persistent cache) are now
  real, plus a `TieredCache` combining them with event-driven invalidation
  (`register_invalidation_rule`/`emit`) instead of relying on TTL expiry
  alone. `DependencyGraphEngine` takes an optional `cache=` param and uses
  it for `detect_cycles()`/`get_strongly_connected_components()`, keyed by
  a content hash of the graph so a changed graph never serves stale
  results — and, with a `SqliteCache`, results now survive across separate
  process invocations, which nothing in this codebase could do before.
  L2 (Redis) and L4 (DuckDB) are still not implemented — this ships two
  real tiers, not four faked ones.
- **Sandboxed runtime-import fallback for dynamic DAGs** —
  `dependency_intelligence/runtime_import.py`. The static AST parser
  (`AirflowDAGParser`) only recognizes literal `DAG(...)`/`*Operator(...)`
  calls, so it misses DAGs built via factory functions, dynamic loops, or
  `exec`/`eval`. `parse_dag_via_runtime_import()` actually imports the DAG
  file in an isolated subprocess (resource-limited, timeout-guarded) and
  reads back the real, fully-resolved task graph from actual `airflow.models.DAG`
  objects — correct regardless of how dynamically the tasks were
  constructed. Opt-in and requires the optional `airflow` package, per this
  project's existing design of not taking Airflow on as a hard runtime
  dependency. `parse_dag_file_with_fallback()` tries the fast static parser
  first and only pays for the subprocess import when that comes back empty.

## [0.3.1] - 2026-08-23

### Real fix: dependency-intelligence health/risk scoring no longer hardcoded

`FailurePredictionEngine.predict_node_failure` and
`HealthScoreCalculator._calculate_test_score` (in
`dependency_intelligence/intelligence.py`) previously ignored the actual
graph and returned fake, hardcoded test-coverage figures regardless of
input (`test_count = 0` always; a fixed `10.0` score always). Both now
consult the real `TestCoverageAnalyzer` already used correctly elsewhere
in the module, so failure predictions and health scores actually reflect
each node's real test coverage.

Also fixed several CI-only issues (Rust clippy/lint debt in the optional
`_core` extension, a broken security-scan action, an unguarded
integration-test job) that don't affect the shipped pure-Python package.

## [0.3.0] - 2026-08-15

### First public PyPI release, and a correctness pass on the primary `scan` workflow

This release fixes the primary advertised workflow (`pyairflowtester scan`), which was
completely broken: the very first DAG rule that ran (`CircularDependencyRule`) crashed with
`re.error: invalid group reference 1` on every invocation, and that exception was caught by
a single try/except wrapped around the *entire* per-file rule loop, silently discarding every
other rule's findings for that file too — including the security-critical secrets-detection
rule. Additionally, most of the rule catalog the CLI's `rules` subcommand advertised was
never actually wired into `scan` at all.

### Fixed

- `CircularDependencyRule` (AFW001): replaced the broken backreference regex with real
  graph-cycle detection over parsed `>>`/`<<`/`set_upstream`/`set_downstream` edges.
- `Scanner.scan_dags`/`scan_dbt`/`scan_config`: exception handling is now isolated per rule
  instead of per file, with a clear warning logged when a rule fails, so one bad rule can no
  longer suppress every other rule's findings.
- Wired the 11 previously-unwired `dag_advanced.py` rules (AFW005-AFW015, including
  `SecretsInCodeRule` and `HardcodedConnectionRule`) and all 15 `config.py` rules
  (CFG001-CFG015, via a new `Scanner.scan_config()` / `--airflow-cfg` scan option) into the
  actual scan path.
- Resolved a naming collision: two unrelated classes were both named
  `PoolConfigurationRule` and silently shadowed each other on import. Renamed to
  `SourceCodePoolConfigurationRule` (AFW007) and `AirflowCfgPoolConfigurationRule` (CFG002).
- `AirflowDAGParser.parse_dag_code`: now extracts `dag_id` from the idiomatic positional
  form `DAG('my_dag', ...)`, not just the `dag_id=` keyword form.
- `UntestedModelRule` (DBT003): derives real test counts from the manifest's `test.*` nodes
  instead of a `test_dependencies` field that dbt's manifest schema doesn't actually have.
- `Analyzer` (runtime correlation against live Airflow/dbt): every method now raises
  `AnalyzerNotImplementedError` with a clear explanation instead of silently returning an
  empty list that could be mistaken for "analyzed, found nothing." This subsystem needs a
  live Airflow/dbt instance to build and validate against, which isn't available yet.
- `pyairflowtester dependency ...` commands (build/impact/lineage/blast-radius/detect-cycles/
  detect-orphans/risk-score): the command group existed and was tested at the unit level but
  was never actually attached to the main CLI, so none of these commands worked. Wired in,
  plus fixed a JSON-serialization bug in `dependency build --output` (enum dict keys aren't
  JSON-serializable).
- Two test bugs: a pytest test class shadowing the real `TestCoverageAnalyzer` it was
  testing (renamed to `TestTestCoverageAnalyzer`), and an assertion checking for the typo'd
  rule ID `AFG006` instead of `AFW006`.
- `pyproject.toml`'s `testpaths` pointed at the (mostly empty) Rust `tests/` directory
  instead of `python/tests/`, so a bare `pytest` from repo root silently ran almost nothing.

### Changed

- Build backend switched from `maturin` (PyO3/Rust) to `hatchling` (pure Python). The CLI
  never used the Rust extension (`pyairflowtester._core` import already had an `ImportError`
  fallback) so shipping it as a compiled extension added a Rust toolchain requirement for no
  functional benefit. The Rust crate (`src/*.rs`) still exists in the repo as a separate,
  unwired implementation.
- Removed unused runtime dependencies: `sqlalchemy`, `psycopg2-binary`, `pydantic`,
  `jinja2`, `python-dateutil`, `pyyaml`, and all `opentelemetry-*` packages — zero references
  to any of them anywhere in `python/pyairflowtester`. Only `click` and `rich` are actually
  used at runtime.
- README rewritten to describe what actually works today, what's explicitly unimplemented
  (`Analyzer`), and the real architecture (pure-Python CLI is the supported path; the Rust
  core is a separate, unwired experiment).
- `ruff check --fix` applied for import-hygiene/ordering issues.

### Added

- 22 new regression tests locking in the fixes above (circular-dependency graph detection,
  full rule-catalog wiring, per-rule exception isolation, config boolean coercion, positional
  `dag_id` parsing).

## [0.1.0] - 2024-08-02

> **Note added during the 2026-09-19 honesty pass:** the LOC counts, "27x
> speedup", "85%+ coverage", and "production ready"/"enterprise-grade"
> language below are the original, self-reported release announcement and
> were never independently re-verified. Kept as historical record per this
> project's policy of not deleting past entries, not as a current claim
> about the codebase. For what is actually verified to work today, see
> README.md and ROADMAP_HONEST.md.

### Complete System Release

Initial production release of PyAirflowTester with all four integrated phases.

### Added

#### Phase 1: Graph Intelligence (2,340 LOC)
- 12 optimized graph algorithms
  - BFS/DFS traversal (upstream/downstream)
  - Cycle detection via DFS
  - Orphan detection (sources, sinks, isolated)
  - Tarjan's strongly connected components
  - Path finding and reachability analysis
  - Node centrality calculation
  - Critical path analysis
  - Disconnected component detection

- 4 core analysis engines
  - ImpactAnalysisEngine: Downstream impact calculation
  - BlastRadiusEngine: Deployment risk assessment
  - RiskScoringEngine: 0-10 node criticality scoring
  - DriftDetectionEngine: Before/after dependency comparison

- 3 dependency parsers
  - AirflowDAGParser: Python AST-based DAG parsing
  - dbtManifestParser: JSON manifest parsing with lineage
  - AirflowDatasetParser: Dataset connection extraction
  - UnifiedGraphBuilder: Multi-source graph combination

- 7 CLI commands
  - `dependency build`: Construct complete graph
  - `dependency impact`: Analyze node impact
  - `dependency lineage`: View dependency relationships
  - `dependency blast-radius`: Calculate deployment safety
  - `dependency detect-cycles`: Find circular dependencies
  - `dependency detect-orphans`: Identify isolated nodes
  - `dependency risk-score`: Calculate node risk metrics

- 60+ comprehensive tests with 85%+ coverage

#### Phase 2: Analytics & Compliance (1,200 LOC)
- OwnershipAnalyzer: Team and owner impact analysis
- SchemaEvolutionTracker: Data model change tracking
- SLAValidator: SLA compliance monitoring
- TestCoverageAnalyzer: Test adequacy metrics
- 30+ tests validating all scenarios

#### Phase 3: Intelligence & Recommendations (1,100 LOC)
- FailurePredictionEngine: ML-ready failure prediction
- AnomalyDetector: Unusual pattern identification
- RecommendationEngine: Smart improvement suggestions
- HealthScoreCalculator: System health scoring (0-100)
- 20+ tests for all intelligence features

#### Phase 4: Observability & Monitoring (1,300 LOC)
- MetricsCollector: Time-series metrics collection
- AlertManager: Threshold-based alerting system
- EventLogger: Complete audit trail
- DashboardBuilder: System health dashboards
- 25+ tests validating observability features

#### Testing Framework (10,100 LOC)
- 35 static analysis rules for Airflow DAGs
- 15 configuration audit rules
- 3 dbt quality rules
- 67+ test cases with 80%+ coverage
- GitHub Actions CI/CD integration
- Pre-commit hook support

### Features

**Graph Intelligence**
- Support for 14 node types (DAG, task, model, test, dataset, etc.)
- 7 relationship types (depends_on, triggers, dataset_producer, etc.)
- 4 severity levels for risk assessment
- Full ownership and metadata tracking

**Unified Dependency Graph**
- Parse Airflow DAGs via Python AST
- Parse dbt manifests (models, tests, sources, snapshots, exposures)
- Support for Airflow datasets
- External system and API references

**Analysis & Impact**
- Understand downstream impact of any change
- Calculate blast radius before deployment
- Identify critical paths
- Predict deployment safety
- Group impact by severity and type

**Risk & Intelligence**
- 0-10 node risk scoring
- Failure probability prediction
- Anomaly detection (cycles, isolated nodes, high centrality)
- Automated smart recommendations
- System health scoring (0-100)

**Real-Time Monitoring**
- Execution metrics collection
- Threshold-based alerting
- Event audit trail
- System health dashboards

**Production Ready**
- 15,840 lines of production code
- 200+ test cases
- 85%+ code coverage
- Enterprise-grade error handling
- Comprehensive documentation (12,000+ LOC)

### Performance

- Graph construction: 4.2 seconds for 1,000+ DAGs
- Cycle detection: 67ms
- Cached queries: 1.2ms (27x speedup)
- Memory usage: <500MB for 100,000 nodes

### Documentation

- Complete README with problem-first positioning
- 13-part system specification (8,000 LOC)
- 8-part caching strategy guide (3,500 LOC)
- 8 working examples
- Contributing guidelines
- Code of conduct
- GitHub issue and PR templates

### Distribution

- Published to PyPI: https://pypi.org/project/pyairflowtester/
- Published to GitHub: ../PyAirflowTester/releases/tag/v0.1.0
- Binary wheel for macOS ARM64
- Source distribution (.tar.gz)

> The "Phase 5/6/7" roadmap that originally appeared here (real-time Kafka/
> Pub/Sub streaming, multi-tenant RBAC, GraphQL API, etc., on a "Weeks
> 17-28" schedule) was removed during the 2026-09-19 honesty pass: none of
> it was ever built, the week-based schedule was never real, and it
> duplicated/contradicted the actual roadmap. See docs/internal/ROADMAP_HONEST.md for
> the current, honestly-scoped list of what's not built.

## Contributors

- Georgi Mammen Mullassery (Creator & Lead)
- Community contributors (encouraged to open PRs)

## Support

- Issues: ../PyAirflowTester/issues
- Discussions: ../PyAirflowTester/discussions
- Documentation: See README and root .md files

## License

Apache License 2.0. See [LICENSE](LICENSE) file for details. (This entry
originally said "Proprietary" — wrong as of the 2026-09-06 relicensing to
Apache-2.0; corrected here on 2026-09-19.)
