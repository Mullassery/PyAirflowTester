"""
PyAirflowTester CLI: Command-line interface for artifact and runtime analysis.
"""

import io
import json
import logging
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Dict

import click
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from pyairflowtester import _family
from pyairflowtester.analyzer import AirflowConnectionError, Analyzer, UnknownResourceError
from pyairflowtester.dag_parser import DagParser
from pyairflowtester.report import ReportGenerator
from pyairflowtester.scanner import Scanner

# Configure logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

console = Console()


@click.group()
@click.version_option()
def main():
    """PyAirflowTester: Unified Airflow + dbt Reliability Platform"""
    pass


@main.command()
@click.argument("path", type=click.Path(exists=True), default=".")
@click.option(
    "--dags",
    type=click.Path(exists=True),
    help="Path to Airflow DAGs directory",
)
@click.option(
    "--dbt",
    type=click.Path(exists=True),
    help="Path to dbt project directory",
)
@click.option(
    "--airflow-cfg",
    type=click.Path(exists=True),
    help="Path to airflow.cfg for configuration auditing",
)
@click.option(
    "--format",
    type=click.Choice(["json", "html", "markdown", "sarif", "paif"]),
    default="json",
    help="Output format; 'paif' is the family's Pipeline Assurance Interchange Format "
    "(written to --output, or stdout).",
)
@click.option(
    "--output",
    type=click.Path(),
    default=None,
    help="Output file path",
)
@click.option(
    "--severity",
    type=click.Choice(["critical", "high", "medium", "low", "info"]),
    default="medium",
    help="Minimum severity level to report (PAIF output always carries every finding)",
)
@click.option(
    "--fail-on",
    type=click.Choice(["critical", "high", "medium", "low", "info", "never"]),
    default="never",
    show_default=True,
    help="Exit 1 when a finding is at least this severe.",
)
def scan(path, dags, dbt, airflow_cfg, format, output, severity, fail_on):
    """
    Scan Airflow DAGs and dbt projects for issues.

    Performs static analysis to detect configuration issues, anti-patterns,
    and potential reliability risks before deployment.
    """
    import sys

    if format == "paif":
        # stdout carries the PAIF document; progress goes to stderr.
        console.file = sys.stderr
    console.print("[bold cyan]PyAirflowTester Scanner[/bold cyan]")
    console.print(f"Target: {path}\n")

    manifest = Path(dbt) / "target" / "manifest.json" if dbt else None
    scanner = Scanner(dbt_manifest=manifest)

    # Scan DAGs if path provided
    if dags:
        console.print("[yellow]Scanning Airflow DAGs...[/yellow]")
        dag_violations = scanner.scan_dags(Path(dags))
        console.print(f"  Found {len(dag_violations)} violations\n")
    else:
        dag_violations = []

    # Scan dbt if path provided
    if dbt:
        console.print("[yellow]Scanning dbt project...[/yellow]")
        dbt_violations = scanner.scan_dbt(Path(dbt))
        console.print(f"  Found {len(dbt_violations)} violations\n")
        console.print(
            "[yellow]DBT001-DBT003 are deprecated: dbt project analysis belongs to "
            "PyDBTGuard ('pydbtguard check'). They still run here but are not "
            "exported as PAIF. --dbt is still used to check dbt selectors in DAG "
            "tasks (AFW021).[/yellow]\n"
        )
    else:
        dbt_violations = []

    # Scan airflow.cfg if path provided
    if airflow_cfg:
        console.print("[yellow]Scanning Airflow configuration...[/yellow]")
        config_violations = scanner.scan_config(Path(airflow_cfg))
        console.print(f"  Found {len(config_violations)} violations\n")
    else:
        config_violations = []

    all_violations = dag_violations + dbt_violations + config_violations

    if format == "paif":
        from pyairflowtester._paif import SEVERITIES, otel_span
        from pyairflowtester.paif_report import build_document

        doc = build_document(
            all_violations,
            dags_dir=Path(dags) if dags else None,
            config_path=Path(airflow_cfg) if airflow_cfg else None,
            dbt_dir=Path(dbt) if dbt else None,
            command=["pyairflowtester", *sys.argv[1:]],
        )
        with otel_span("pyairflowtester.scan", doc):
            pass
        try:
            doc.write(output)
        except OSError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(2)
        console.print(f"{len(doc.findings)} findings written as PAIF")
        if fail_on != "never":
            limit = SEVERITIES.index(fail_on)
            if any(SEVERITIES.index(f["severity"]) <= limit for f in doc.findings):
                sys.exit(1)
        return

    # Which dbt models each DAG task builds: written to the JSON report so
    # dependency graphs (PyBlastRadius) can link DAG tasks to dbt models.
    extra = {}
    if dags and format == "json":
        from pyairflowtester.dbt_wiring import Manifest, dbt_tasks

        dbt_manifest = None
        if manifest is not None:
            try:
                dbt_manifest = Manifest.load(manifest)
            except ValueError as exc:
                console.print(f"[red]{exc}[/red]")
                sys.exit(2)
        tasks, task_errors = dbt_tasks(Path(dags), dbt_manifest)
        extra = {"dags_dir": str(Path(dags).resolve()), "dbt_tasks": tasks}
        if task_errors:
            extra["dbt_task_errors"] = task_errors

    if not all_violations:
        console.print("[green]✓ No violations found![/green]")
        # Still write the report: a missing file reads as "never ran".
        if format and output:
            ReportGenerator().generate(format, [], Path(output), extra)
            console.print(f"\n[green]Report generated:[/green] {output}")
        return

    # Filter by severity
    from pyairflowtester.models import SEVERITY_WEIGHTS

    min_weight = SEVERITY_WEIGHTS.get(severity, 0)
    filtered = [
        v
        for v in all_violations
        if SEVERITY_WEIGHTS.get(v.get("severity", "info"), 0) >= min_weight
    ]

    # Display results
    _display_violations(filtered)

    # Generate report if format specified
    if format and output:
        generator = ReportGenerator()
        report_path = generator.generate(format, filtered, Path(output), extra)
        console.print(f"\n[green]Report generated:[/green] {report_path}")

    if fail_on != "never":
        from pyairflowtester.models import SEVERITY_WEIGHTS as _W

        if any(_W.get(v.get("severity", "info"), 0) >= _W[fail_on] for v in all_violations):
            sys.exit(1)


def _scan_all(scanner, root: Path):
    """Scan the DAGs and dbt models under ``root``."""
    dags_dir = root / "dags"
    dbt_dir = root / "dbt"
    return scanner.scan_dags(dags_dir if dags_dir.exists() else root) + scanner.scan_dbt(
        dbt_dir if dbt_dir.exists() else root
    )


def _export_git_ref(path: Path, ref: str, dest: Path) -> Path:
    """Write ``path`` as it was at git ``ref`` into ``dest``, leaving the checkout alone."""
    if ref.startswith("-"):
        raise click.ClickException(f"Invalid git ref: {ref}")
    # Run from inside `path`, `git archive` exports just that subdirectory.
    result = subprocess.run(
        ["git", "archive", "--format=tar", ref],
        cwd=path if path.is_dir() else path.parent,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise click.ClickException(f"Cannot compare to '{ref}': {detail}")
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        archive.extractall(dest, filter="data")
    return dest if path.is_dir() else dest / path.name


@main.command()
@click.argument("path", type=click.Path(exists=True), default=".")
@click.option(
    "--compare",
    type=str,
    default=None,
    help="Compare to baseline (git branch)",
)
@click.option(
    "--format",
    type=click.Choice(["json", "markdown", "html"]),
    default="markdown",
    help="Output format",
)
def score(path, compare, format):
    """
    Calculate risk scores for DAGs and dbt models.

    Generates multi-dimensional risk scores based on:
    - Failure history and patterns
    - Configuration quality
    - Test coverage
    - Performance metrics
    """
    console.print("[bold cyan]PyAirflowTester Scoring[/bold cyan]")
    console.print(f"Target: {path}\n")

    scanner = Scanner()
    scorer = scanner._get_scorer()

    all_violations = _scan_all(scanner, Path(path))

    # Calculate score
    risk_score = scorer.calculate_risk_score(all_violations)
    risk_level = scorer.categorize_risk(risk_score)

    # Display scorecard
    table = Table(title="Risk Scorecard")
    table.add_column("Metric", style="cyan")
    table.add_column("Score", style="magenta")
    table.add_row("Overall Risk", f"{risk_score:.1f}/100")
    table.add_row("Risk Level", risk_level)
    table.add_row("Total Violations", str(len(all_violations)))

    console.print(table)

    if compare:
        with tempfile.TemporaryDirectory() as tmp:
            baseline_path = _export_git_ref(Path(path), compare, Path(tmp))
            baseline_violations = _scan_all(scanner, baseline_path)
        baseline = scorer.calculate_risk_score(baseline_violations)
        console.print(
            f"\nBaseline {compare}: {baseline:.1f}/100, {len(baseline_violations)} violations"
        )
        console.print(
            f"Change: {risk_score - baseline:+.1f} risk, "
            f"{len(all_violations) - len(baseline_violations):+d} violations"
        )


@main.command("parse-dags")
@click.argument("path", type=click.Path(exists=True), default=".")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Output format",
)
def parse_dags(path, output_format):
    """
    Parse DAG files and report task depth, dynamic DAGs, and external systems.

    PATH may be a single DAG file or a directory of ``*.py`` DAG files.
    """
    parser = DagParser()
    target = Path(path)
    try:
        dags = [parser.parse_file(target)] if target.is_file() else parser.parse_directory(target)
    except (OSError, SyntaxError) as exc:
        raise click.ClickException(f"Failed to parse {target}: {exc}") from exc

    if output_format == "json":
        click.echo(json.dumps({"dags": [dag.to_dict() for dag in dags]}, indent=2))
        return

    table = Table(title=f"Parsed DAGs ({len(dags)})")
    table.add_column("DAG", style="cyan")
    table.add_column("Tasks", justify="right")
    table.add_column("Max Depth", justify="right")
    table.add_column("Dynamic")
    table.add_column("External Dependencies")

    for dag in dags:
        table.add_row(
            dag.dag_id,
            str(dag.task_count),
            str(dag.max_task_depth),
            "yes" if dag.dynamic_dag_detected else "no",
            ", ".join(dag.external_dependencies) or "-",
        )

    console.print(table)


@main.command()
@click.option("--category", type=str, default=None, help="Filter by category")
@click.option("--severity", type=str, default=None, help="Filter by severity")
@click.option("--execution-mode", type=str, default=None, help="Filter by execution mode")
def rules(category, severity, execution_mode):
    """
    List all available rules.

    Rules are organized by category (reliability, performance, etc.) and
    execution mode (static, runtime, correlation).
    """
    console.print("[bold cyan]PyAirflowTester Rules[/bold cyan]\n")

    from pyairflowtester.rules import get_all_rules

    all_rules = get_all_rules()

    # Filter
    filtered_rules = all_rules
    if category:
        filtered_rules = [r for r in filtered_rules if r.get("category") == category]
    if severity:
        filtered_rules = [r for r in filtered_rules if r.get("severity") == severity]
    if execution_mode:
        filtered_rules = [r for r in filtered_rules if r.get("execution_mode") == execution_mode]

    # Display
    table = Table(title=f"Available Rules ({len(filtered_rules)})")
    table.add_column("ID", style="cyan")
    table.add_column("Name", style="green")
    table.add_column("Severity", style="magenta")
    table.add_column("Category", style="yellow")
    table.add_column("Mode")

    for rule in filtered_rules:
        table.add_row(
            rule.get("id", ""),
            rule.get("name", ""),
            rule.get("severity", ""),
            rule.get("category", ""),
            rule.get("execution_mode", ""),
        )

    console.print(table)


def _airflow_options(command):
    """How to find the metadata database, and how far back to look."""
    for option in (
        click.option(
            "--days",
            type=click.FloatRange(min=0, min_open=True),
            default=30,
            show_default=True,
            help="Look at runs started in this many days.",
        ),
        click.option(
            "--airflow-db",
            help="Metadata database address. Others can see a password given here; the "
            "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN variable avoids that.",
        ),
        click.option(
            "--airflow-home",
            type=click.Path(exists=True, file_okay=False),
            help="Airflow home directory, to read the address from its airflow.cfg.",
        ),
    ):
        command = option(command)
    return command


@main.command()
@_airflow_options
def connect(airflow_home, airflow_db, days):
    """
    Check that Airflow's run history can be read, and show what is in it.

    The database is only read. Use `pyairflowtester runtime` to analyze it.
    """
    try:
        with Analyzer(airflow_home, airflow_db, days=days) as analyzer:
            found = analyzer.overview()
    except AirflowConnectionError as exc:
        raise click.ClickException(str(exc)) from exc
    runs = ", ".join(f"{n} {state}" for state, n in sorted(found["runs"].items())) or "none"
    click.echo(f"Connected: {found['database']}")
    click.echo(f"DAGs: {found['dags']}")
    click.echo(f"Runs in the last {days:g} days: {runs}")
    click.echo(f"Last run: {found['last_run'] or 'never'}")


@main.command()
@_airflow_options
@click.option("--dag", "dag_id", help="Only this DAG: each failed run and where it began.")
@click.option("--blast-radius", help="What is downstream of this DAG, DAG.TASK or dbt node.")
@click.option(
    "--dags",
    type=click.Path(exists=True, file_okay=False),
    help="DAGs folder: scan it, and show which findings are on DAGs that fail.",
)
@click.option(
    "--dbt",
    type=click.Path(exists=True, file_okay=False),
    help="dbt project folder, for its manifest and latest test results.",
)
@click.option(
    "--dbt-results",
    type=click.Path(exists=True),
    multiple=True,
    help="Kept run_results file, or a folder of them. Flaky dbt tests need a history.",
)
@click.option("--limit", type=click.IntRange(min=1), default=20, show_default=True)
@click.option("--format", "output_format", type=click.Choice(["text", "json"]), default="text")
def runtime(
    airflow_home,
    airflow_db,
    days,
    dag_id,
    blast_radius,
    dags,
    dbt,
    dbt_results,
    limit,
    output_format,
):
    """
    Analyze what really failed, from Airflow's and dbt's own history.

    Shows the tasks that fail most, failures that stop other tasks, flaky
    tasks and dbt tests, and static findings on DAGs that do fail. The
    metadata database is only read.
    """
    try:
        with Analyzer(
            airflow_home, airflow_db, days=days, dbt_project=dbt, dbt_results=dbt_results
        ) as analyzer:
            report: Dict[str, Any] = {"overview": analyzer.overview()}
            if blast_radius:
                report["blast_radius"] = _blast_radius(analyzer, blast_radius)
            elif dag_id:
                report["failed_runs"] = analyzer.analyze_dag_failures(dag_id)[:limit]
                report["hotspots"] = [
                    h for h in analyzer.detect_hotspots() if h["dag_id"] == dag_id
                ][:limit]
            else:
                report["hotspots"] = analyzer.detect_hotspots(limit)
                report["cascades"] = analyzer.analyze_cascade_failures()[:limit]
                if dags:
                    report["correlation"] = analyzer.correlate(
                        Scanner(Path(dbt) / "target" / "manifest.json" if dbt else None).scan_dags(
                            Path(dags)
                        ),
                        dags,
                    )
                if dbt_results or (dbt and (Path(dbt) / "target" / "run_results.json").is_file()):
                    report["dbt_test_failures"] = analyzer.get_dbt_test_failures()[:limit]
                    report["flaky_dbt_tests"] = analyzer.detect_flaky_tests()[:limit]
    except (AirflowConnectionError, ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    if output_format == "json":
        click.echo(json.dumps(report, indent=2))
    else:
        _display_runtime(report, days, limit)


def _blast_radius(analyzer, source):
    """A DAG, a task or a dbt node: whichever has this name."""
    kinds = ["dag", "task"] + (["model"] if analyzer.manifest else [])
    for kind in kinds:
        try:
            return analyzer.calculate_blast_radius(source, kind)
        except UnknownResourceError:
            continue
    raise UnknownResourceError(f"No DAG, DAG.TASK or dbt node is called {source!r}")


def _display_runtime(report, days, limit):
    console = Console()

    def short(at):
        return str(at or "")[:16].replace("T", " ")

    def table(title, columns, rows, empty):
        if not rows:
            console.print(f"[green]{empty}[/green]")
            return
        t = Table(title=title)
        for column in columns:
            t.add_column(column, overflow="fold")
        for row in rows[:limit]:
            t.add_row(*(escape(", ".join(v) if isinstance(v, list) else str(v)) for v in row))
        console.print(t)

    runs = report["overview"]["runs"]
    console.print(
        f"{sum(runs.values())} runs in the last {days:g} days, {runs.get('failed', 0)} failed.\n"
    )
    if "blast_radius" in report:
        found = report["blast_radius"]
        console.print(f"Downstream of {found['source_type']} {escape(found['source'])}:")
        for name in ("dags", "tasks", "dbt_nodes"):
            console.print(f"  {name.replace('_', ' ')}: {escape(', '.join(found[name]) or 'none')}")
        if found["observed"]:
            seen = found["observed"]
            console.print(
                f"Seen in this period: {seen['failed_runs']} failed runs, "
                f"{seen['blocked_tasks']} tasks kept from running."
            )
        return
    if "failed_runs" in report:
        table(
            "Failed runs",
            ["Run", "Started (UTC)", "Began with", "Also failed", "Never ran"],
            [
                (r["run_id"], short(r["started"]), r["root_causes"], r["also_failed"], r["blocked"])
                for r in report["failed_runs"]
            ],
            "No failed runs.",
        )
    table(
        "Failing tasks",
        [
            "Task",
            "Failed runs",
            "Saved by retry",
            "Tasks blocked",
            "Minutes lost",
            "Last failure (UTC)",
        ],
        [
            (
                f"{h['dag_id']}.{h['task_id']}",
                f"{h['failed_runs']} of {h['runs']}",
                h["recovered_runs"],
                h["blocked_tasks"],
                f"{h['seconds_lost'] / 60:.1f}",
                short(h["last_failure"]),
            )
            for h in report["hotspots"]
        ],
        "No task failed.",
    )
    if report.get("cascades"):
        table(
            "Failures that stopped other tasks",
            ["Task", "Runs", "Never ran", "DAGs waiting for these"],
            [
                (
                    f"{c['dag_id']}.{c['task_id']}",
                    c["cascading_runs"],
                    c["blocked_tasks"],
                    c["dags_waiting"],
                )
                for c in report["cascades"]
            ],
            "",
        )
    if "correlation" in report:
        joined = report["correlation"]
        table(
            "Findings on DAGs that fail (not proof that one causes the other)",
            ["Rule", "Severity", "File", "Failed runs", "Finding"],
            [
                (
                    f["rule_id"],
                    f["severity"],
                    f["file"],
                    f"{f['observed']['failed_runs']} of {f['observed']['runs']}",
                    f["message"],
                )
                for f in joined["findings"]
                if f["observed"]["failed_runs"]
            ],
            "No finding is on a DAG that failed.",
        )
        if joined["unexplained"]:
            names = ", ".join(u["dag_id"] for u in joined["unexplained"])
            console.print(f"Failing without any finding: {escape(names)}")
    if "dbt_test_failures" in report:
        table(
            "dbt tests that did not pass",
            ["Test", "Status", "When", "Message"],
            [
                (f["test"], f["status"], short(f["at"]), f["message"] or "")
                for f in report["dbt_test_failures"]
            ],
            "Every dbt test passed.",
        )
        if report["flaky_dbt_tests"]:
            table(
                "dbt tests that keep changing",
                ["Test", "Failed", "Changes", "Failing now"],
                [
                    (
                        f["test"],
                        f"{f['failed_runs']} of {f['runs']}",
                        f["flips"],
                        "yes" if f["failing_now"] else "no",
                    )
                    for f in report["flaky_dbt_tests"]
                ],
                "",
            )


@main.command()
@click.option(
    "--dags",
    type=click.Path(exists=True),
    help="Path to Airflow DAGs directory (same as `pyairflowtester dependency build --dags`)",
)
@click.option(
    "--dbt-manifest",
    type=click.Path(exists=True),
    help="Path to dbt manifest.json",
)
@click.option("--host", type=str, default="127.0.0.1", help="Host to bind the server to")
@click.option("--port", type=int, default=8080, help="Port to bind the server to")
def serve(dags, dbt_manifest, host, port):
    """
    Launch the web dashboard.

    Builds the dependency graph from --dags/--dbt-manifest (same sources as
    `pyairflowtester dependency build`) and serves DashboardBuilder output as
    a browsable HTML dashboard at http://HOST:PORT/.

    Requires the optional `web` extra:

        pip install pyairflowtester[web]
    """
    try:
        import uvicorn
    except ImportError:
        console.print("[red]✗ The web dashboard requires optional dependencies.[/red]")
        console.print("Install them with: [bold]pip install pyairflowtester\\[web][/bold]")
        raise SystemExit(1)

    from pyairflowtester.web.app import build_app_from_sources

    console.print("[bold cyan]PyAirflowTester Web Dashboard[/bold cyan]")
    console.print(
        f"Building dependency graph (dags={dags or '-'}, dbt_manifest={dbt_manifest or '-'})\n"
    )

    app = build_app_from_sources(dags=dags, dbt_manifest=dbt_manifest)
    node_count = len(app.state.graph.nodes)
    console.print(f"[green]Graph ready:[/green] {node_count} node(s)")
    console.print(f"Serving at [green]http://{host}:{port}[/green]  (Ctrl+C to stop)\n")

    uvicorn.run(app, host=host, port=port)


def _display_violations(violations):
    """Display violations in rich table format."""
    if not violations:
        return

    table = Table(title=f"Violations Found ({len(violations)})")
    table.add_column("Rule", style="cyan")
    table.add_column("Severity", style="magenta")
    table.add_column("Resource", style="green")
    table.add_column("Message")

    for v in violations[:20]:  # Show first 20
        severity = v.get("severity", "info")
        severity_style = {
            "critical": "red",
            "high": "red",
            "medium": "yellow",
            "low": "blue",
            "info": "white",
        }.get(severity, "white")

        table.add_row(
            v.get("rule_id", ""),
            f"[{severity_style}]{severity}[/{severity_style}]",
            v.get("affected_resource", ""),
            v.get("message", "")[:50],
        )

    if len(violations) > 20:
        table.add_row("...", "...", "...", f"... and {len(violations) - 20} more")

    console.print(table)


# Register the dependency-intelligence command group (graph build/impact/
# blast-radius/etc.). This was previously defined but never attached to the
# main CLI group, so `pyairflowtester dependency ...` did not work.
from pyairflowtester.dependency_intelligence.cli import register_dependency_cli  # noqa: E402

register_dependency_cli(main)


def _deprecated(command: str, owner: str) -> None:
    click.echo(
        f"Note: 'pyairflowtester {command}' is deprecated; this capability belongs to "
        f"{owner} in the Data Pipeline Reliability & Quality family. It keeps working "
        "for now.",
        err=True,
    )


@main.command("openlineage")
@click.argument("events", nargs=-1, type=click.Path(exists=True))
@click.option("--db", "db_path", type=click.Path(), default="airflow-runtime-lineage.sqlite")
@click.option("--format", "output_format", type=click.Choice(["text", "json"]), default="text")
def openlineage(events, db_path, output_format):
    """Ingest OpenLineage JSON/NDJSON runtime events into a local store.

    Deprecated: OpenLineage ingestion belongs to PyBlastRadius
    ('pyblastradius' OpenLineage discovery), which builds the cross-system graph.
    """
    _deprecated("openlineage", "PyBlastRadius (OpenLineage discovery)")
    import json as _json

    from pyairflowtester.openlineage import ingest_files

    try:
        summary = ingest_files(events, db_path)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    if output_format == "json":
        click.echo(_json.dumps(summary.to_dict(), indent=2))
    else:
        click.echo(
            f"runs={summary.runs} jobs={summary.jobs} "
            f"datasets={summary.datasets} edges={summary.edges}"
        )
        click.echo(f"store: {db_path}")


@main.command("columns")
@click.argument("sql_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--dialect", default=None, help="SQLGlot dialect (e.g. snowflake, bigquery, duckdb)")
@click.option("--format", "output_format", type=click.Choice(["text", "json"]), default="text")
def columns(sql_file, dialect, output_format):
    """Show column-level SQL lineage (output columns -> source columns)."""
    import json as _json

    from pyairflowtester.column_lineage import LineageUnavailable, analyze_file

    try:
        lineage = analyze_file(sql_file, dialect=dialect)
    except LineageUnavailable as exc:
        raise click.ClickException(str(exc)) from exc
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if output_format == "json":
        click.echo(_json.dumps(lineage.to_dict(), indent=2))
        return
    click.echo(f"sources: {', '.join(lineage.sources) or '(none)'}")
    for output, sources in lineage.outputs.items():
        click.echo(f"  {output} <- {', '.join(sources) or '(unknown)'}")
    for warning in lineage.warnings:
        click.echo(f"  warning: {warning}")


@main.command("family")
@click.option("--json", "as_json", is_flag=True, help="Print the report as JSON.")
@click.option("--inbox", metavar="DIR", help="Findings inbox to read (default: PAIF_OUTPUT_DIR).")
@click.option(
    "--no-probe",
    is_flag=True,
    help="Do not run '<tool> --version' for tools found only on PATH.",
)
def family_command(as_json: bool, inbox: "str | None", no_probe: bool) -> None:
    """Show which family tools are installed, what they cover, and their latest reports."""
    code = _family.run("PyAirflowTester", inbox=inbox, as_json=as_json, probe=not no_probe)
    click.get_current_context().exit(code)


if __name__ == "__main__":
    main()
