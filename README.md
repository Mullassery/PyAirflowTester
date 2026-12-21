# PyAirflowTester

<!-- badges:start -->
[![PyPI Version](https://img.shields.io/pypi/v/pyairflowtester?logo=pypi&logoColor=white)](https://pypi.org/project/pyairflowtester/)
[![PyPI Downloads](https://img.shields.io/pypi/dm/pyairflowtester?label=downloads%2Fmonth&logo=pypi&logoColor=white)](https://pypistats.org/packages/pyairflowtester)
[![Python Versions](https://img.shields.io/pypi/pyversions/pyairflowtester?logo=python&logoColor=white)](https://pypi.org/project/pyairflowtester/)
[![License](https://img.shields.io/github/license/Mullassery/PyAirflowTester)](https://github.com/Mullassery/PyAirflowTester/blob/main/LICENSE)

[![CI](https://github.com/Mullassery/PyAirflowTester/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Mullassery/PyAirflowTester/actions/workflows/ci.yml)

[![GitHub Stars](https://img.shields.io/github/stars/Mullassery/PyAirflowTester?style=social)](https://github.com/Mullassery/PyAirflowTester/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/Mullassery/PyAirflowTester?style=social)](https://github.com/Mullassery/PyAirflowTester/forks)
[![Last Commit](https://img.shields.io/github/last-commit/Mullassery/PyAirflowTester)](https://github.com/Mullassery/PyAirflowTester/commits/main)
[![Open Issues](https://img.shields.io/github/issues/Mullassery/PyAirflowTester)](https://github.com/Mullassery/PyAirflowTester/issues)
<!-- badges:end -->

Static analysis, dependency intelligence, and risk scoring for Airflow DAGs and dbt projects.

> **Not to be confused with [PyDBTGuard](../PyDBTGuard) or [PyBeamGuard](../PyBeamGuard):** PyAirflowTester validates Airflow DAGs (and dbt runs); PyDBTGuard analyzes dbt manifests; PyBeamGuard analyzes Beam/Dataflow pipelines.

## Which project do I need?

Part of the Mullassery open-source family. These tools have similar names — here is the short version of who does what:

| If you need to… | Use |
| --- | --- |
| Build a repository's dependency graph and match it against vulnerability advisories (Python, Rust, Node, containers) | [PyDeepMesh](../PyDeepMesh) |
| Understand *why* a Python dependency exists, who added it, and whether it is actually used | [PyDependencyCheck](../PyDependencyCheck) |
| Statically analyze a **dbt** project (risky tests, test blast radius, cost) | [PyDBTGuard](../PyDBTGuard) |
| Statically analyze **Apache Beam / Dataflow** pipelines (cost, hot keys, reliability) | [PyBeamGuard](../PyBeamGuard) |
| Validate **Airflow** DAGs and dbt runs | [PyAirflowTester](../PyAirflowTester) |
| Simulate cascading-failure **blast radius** across infrastructure, data pipelines, and AI systems | [PyBlastRadius](../PyBlastRadius) |
| Check the **quality of the data itself** at runtime (schema, drift, anomalies) | [StatGuardian](../StatGuardian) |
| Discover **devices, services, and vulnerabilities on a network** | [PyNetworkIntel](../PyNetworkIntel) |
| Discover and score **API security** risk (real traffic, agent/MCP, Cedar policy) | [PyAPICheck](../PyAPICheck) |
| Trace and root-cause **AI agent** failures | [PyAgentHound](../PyAgentHound) |
| Diagnose **RAG retrieval** failures | [PyVectorHound](../PyVectorHound) |
| Orchestrate **local, dependency-aware tasks** (DAG scheduler + content-addressed cache) | [PyTaskWireCheck](../PyTaskWireCheck) |

[Browse all projects →](../Mullassery-profile)

## What it is

PyAirflowTester helps you catch reliability and security issues before deployment by statically analyzing Airflow DAGs, dbt manifests, and `airflow.cfg`. It builds a unified dependency graph to understand blast radius and impact, computes aggregate risk scores, and exports findings in formats suitable for CI (including SARIF for GitHub code scanning).

## Features / Highlights

- **Static analysis**: 33 rules covering DAGs, dbt manifests, and Airflow configuration (secrets, SLAs, cycles, config issues, etc.).
- **Parsed DAG metadata**: AST-based task depth (longest dependency chain), dynamic-DAG detection (loops, `globals()`, task groups, dynamic task mapping), and external systems referenced by operator classes, `conn_id`, SQL, or imports.
- **Unified dependency graph**: Combines Airflow DAG edges with dbt lineage from `manifest.json`.
- **Impact & blast radius**: Understand what breaks downstream if a node changes.
- **Risk scoring**: Aggregate 0-100 risk score with filtering by severity.
- **CI-friendly**: JSON, HTML, and SARIF output for GitHub code scanning.
- **Web dashboard**: Optional FastAPI/uvicorn dashboard (`serve`) to visualize graph and findings.
- **Library API**: Dependency intelligence primitives for programmatic use (impact, blast radius, risk, observability helpers).

## Who it's for / Use cases

- **CI gating**: Fail builds on critical findings or low risk scores.
- **Pre-deployment checks**: Assess blast radius before changing high-impact nodes.
- **Security reviews**: Catch hardcoded secrets, risky configs, and missing guardrails.
- **dbt + Airflow alignment**: See end-to-end dependencies across orchestration and transformation.
- **Technical debt tracking**: Identify orphans, cycles, and untested/high-importance nodes.

## What it is not

- **Not a live runtime correlator**: The `Analyzer`/`connect` path for correlating against live Airflow metadata or dbt run history is explicitly stubbed (`AnalyzerNotImplementedError`).
- **Not a test runner**: It analyzes structure and metadata, not executes DAGs or dbt tests.
- **Pure Python only (shipped)**: The installable package is built with hatchling from `python/pyairflowtester` and contains no compiled extension. The old PyO3 experiment is not on `main`; it is kept on the `experiment/rust-core` branch. See [Rust crate status](#rust-crate-status-not-shipped).
- **Alpha maturity**: v0.6.0 - core scanning, graph analysis, and scoring are working; runtime correlation is planned.

## Rust crate status (not shipped)

The PyO3 experiment that used to live in `src/*.rs` was removed from `main` on 2026-12-13 and is preserved, unchanged, on the [`experiment/rust-core`](https://github.com/mullassery/pyairflowtester/tree/experiment/rust-core) branch. It was never built by `pyproject.toml`, imported by the CLI, or installed in the wheel. The audit below (2026-10-20) is why it was not wired in:

| Module | What it contains | Assessment |
| --- | --- | --- |
| `dag_parser.rs` | Regex-based DAG parser: DAG ID, task IDs, `>>`/`<<` and `set_upstream`/`set_downstream` edges, longest task chain, cycle detection, dynamic-DAG detection, expensive imports, external dependencies. 16 unit tests. | Real code, but duplicates the Python AST parser (`dependency_intelligence/parsers.py`), the new `dag_parser.py` metadata parser, and rules AFW001/AFW003. Bare `cargo test` does not link on macOS arm64 in this configuration, so these tests do not run in the supported dev flow. |
| `dbt_parser.rs` | Manifest, catalog, and run-results readers; model/test/lineage extraction. | Real but only constructor tests (3). Duplicates the Python manifest parser and uses substring matching for lineage, which can create false edges. |
| `scoring.rs` | Risk, health, trend, and priority arithmetic. | Duplicates `scoring.py`, and its risk formula still has the pre-0.5.2 inverted severity-to-risk behavior. |
| `rule_engine.rs` | Generic `Rule` trait, enums, and engine. | Framework only; no production rules are implemented. Python has 33 concrete rules. |
| `lib.rs` | PyO3 wrappers. | Not usable as an API: `PyRuleEngine` cannot register or evaluate rules, `evaluate_rules` returns fabricated `info` findings, and `PyScorer` exposes only one method. |

Decision: do not ship or expose it. No Rust-only behavior is both unique and trustworthy. The three metadata fields Python previously lacked (`max_task_depth`, `dynamic_dag_detected`, `external_dependencies`) are now implemented by the Python AST parser in `python/pyairflowtester/dag_parser.py` and are exposed through the public `DagParser`/`DagDefinition` API and the `parse-dags` CLI. Shipping PyO3 would require compiled wheels and a Rust toolchain for no user-facing benefit, and exposing the current stubs would be misleading. Keeping it on `main` made it look like shipped native acceleration and kept CI, `cargo audit` and Dependabot busy on code no user runs, so it now lives only on that branch. Reviving it means a maturin build, per-platform wheels with a pure-Python fallback, and parity tests against the Python implementation.

## Project status

Version 0.6.0. Core commands (`scan`, `score`, `rules`, `dependency ...`, `serve`) are functional. The runtime correlation feature is stubbed (not implemented). See [docs/internal/ROADMAP_HONEST.md](docs/internal/ROADMAP_HONEST.md) for details.

## Installation

```bash
pip install pyairflowtester
```

With web dashboard:

```bash
pip install "pyairflowtester[web]"
```

From source:

```bash
git clone https://github.com/mullassery/pyairflowtester.git
cd pyairflowtester
pip install -e ".[dev]"
```

Requires Python 3.10+.

## Quick start

```bash
# Scan current directory for DAGs, dbt, airflow.cfg
pyairflowtester scan . --dags dags/ --dbt dbt/ --airflow-cfg airflow.cfg

# Get aggregate risk score
pyairflowtester score . --dags dags/

# List all rules
pyairflowtester rules

# Parse DAG metadata: max task depth, dynamic DAGs, external systems
pyairflowtester parse-dags dags/ --format json

# Build dependency graph and analyze blast radius
pyairflowtester dependency build --dags dags/ --dbt-manifest dbt/target/manifest.json
pyairflowtester dependency blast-radius -n dag_my_dag

# Launch web dashboard
pyairflowtester serve --port 8080
```

### Which dbt models each DAG task runs

With `--dags` and `--dbt`, `scan --format json` lists every task whose command runs dbt
under `dbt_tasks`, and the selected dbt nodes come from the project's `target/manifest.json`:

```bash
pyairflowtester scan . --dags dags/ --dbt dbt/ --format json --output scan.json
```

```json
{
  "dags_dir": "/repo/dags",
  "dbt_tasks": [
    {
      "file": "orders_dag.py", "dag_id": "orders_daily", "task_id": "dbt", "line": 19,
      "verbs": ["run"], "selectors": ["stg_orders+"],
      "nodes": ["dbt.model:customers", "dbt.model:orders", "dbt.model:stg_orders"]
    }
  ]
}
```

Selectors follow dbt's syntax (names, `tag:`, `path:`, `source:`, `fqn:`,
`resource_type:`, wildcards, `n+`/`+n`, `@`, and comma intersections). `state:` and
`config:` selectors need a dbt run to resolve, so they are listed under `unresolved`
instead of being guessed. `nodes` lists the models, seeds and snapshots a task builds or
tests, as `dbt.model:<name>`-style ids (the ids PyDBTGuard uses). DAG files that could not
be parsed are listed in `dbt_task_errors`. PyBlastRadius reads this file
(`pyblastradius scan pyairflowtester://report=scan.json`) to link DAG tasks to the models
they build.

### Programmatic usage

```python
from pyairflowtester import DagParser

dag = DagParser().parse_file("dags/my_dag.py")
print(dag.dag_id, dag.max_task_depth, dag.dynamic_dag_detected)
print(dag.external_dependencies)
```

```python
from pyairflowtester.dependency_intelligence import (
    UnifiedGraphBuilder,
    ImpactAnalysisEngine,
    BlastRadiusEngine,
)

graph = UnifiedGraphBuilder.build_unified_graph(
    dag_files=["dags/my_dag.py"],
    dbt_manifest="dbt/target/manifest.json",
)

impact = ImpactAnalysisEngine(graph).analyze("dag_my_dag")
print(f"Impact score: {impact.impact_score:.1%}, impacted: {len(impact.impacted_nodes)}")

blast = BlastRadiusEngine(graph).analyze(["dag_my_dag"])
print(f"Blast radius: {blast.blast_radius} nodes, deployable: {blast.deployable}")
```

## Known issues and deferred work

**Blocked / failed:**
- Runtime correlation via Airflow REST/dbt run_results.

**Rejected / deferred:**
- A test runner.

Full shipped/blocked/rejected detail: [`docs/internal/QUEUE_STATUS.md`](docs/internal/QUEUE_STATUS.md).

## Documentation

- [docs/internal/ROADMAP_HONEST.md](docs/internal/ROADMAP_HONEST.md) - Known limitations and planned work
- [Contributing](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- [Code of conduct](CODE_OF_CONDUCT.md)
- [Changelog](CHANGELOG.md)

## Which family tools are here: `pyairflowtester family`

PyAirflowTester is one of the 16 tools of the Data Pipeline Reliability & Quality family, which hand
findings to each other as PAIF 1.0 files ([who owns what](https://github.com/Mullassery/PyTaskWireCheck/blob/main/docs/family/ownership.md)).
`pyairflowtester family` shows, from what is on this machine:

- which of the other tools are installed (in this Python environment, or on `PATH`), their
  versions and what each one covers; a tool found on `PATH` that cannot run is reported as
  broken, with the reason;
- which pipeline phases none of the installed tools covers, and which tool would;
- each tool's newest report in the findings inbox (`PAIF_OUTPUT_DIR`, or `--inbox DIR`):
  when it ran, which command, and how many findings of each severity.

```bash
pyairflowtester family              # readable report
pyairflowtester family --json       # family-report/1 JSON
pyairflowtester family --no-probe   # do not run '<tool> --version' on the tools found
```

It exits 0, or 2 when `--inbox` names a directory that does not exist. Every PAIF report PyAirflowTester writes carries the
same view, without running anything, under `provenance.family`; `PAIF_FAMILY=0` leaves it
out.

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for details.

## OpenLineage runtime ingestion

Ingest OpenLineage events emitted by Airflow/dbt/Spark into a local SQLite
lineage store:

```bash
pyairflowtester openlineage events.ndjson --db runtime.sqlite
pyairflowtester openlineage events.ndjson --db runtime.sqlite --format json
```

```python
from pyairflowtester.openlineage import ingest_files

summary = ingest_files(["events.ndjson"], "runtime.sqlite")
print(summary.runs, summary.jobs, summary.datasets, summary.edges)
```

JSON arrays, single events and NDJSON are supported. Runs are idempotent by
`(run_id, event_type)`, and job/dataset edges are deduplicated. This is an
adapter over the Apache-2.0 OpenLineage schema, not a fork.

