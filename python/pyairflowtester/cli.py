"""
PyAirflowTester CLI: Command-line interface for artifact and runtime analysis.
"""

import json
import logging
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

from pyairflowtester import _family
from pyairflowtester.analyzer import Analyzer, AnalyzerNotImplementedError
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

    # Scan for violations
    dags_dir = Path(path) / "dags"
    dag_violations = scanner.scan_dags(dags_dir if dags_dir.exists() else Path(path))
    dbt_dir = Path(path) / "dbt"
    dbt_violations = scanner.scan_dbt(dbt_dir if dbt_dir.exists() else Path(path))

    all_violations = dag_violations + dbt_violations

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
        console.print(f"\n[yellow]Comparing to baseline: {compare}[/yellow]")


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


@main.command()
@click.option(
    "--airflow-home",
    type=click.Path(exists=True),
    help="Airflow home directory",
)
@click.option(
    "--airflow-db",
    type=str,
    help="Airflow database connection string",
)
def connect(airflow_home, airflow_db):
    """
    Connect to Airflow instance for runtime analysis.

    NOTE: Runtime analysis (the Analyzer subsystem) is not yet implemented.
    This command reports that plainly instead of a fake success message.
    """
    console.print("[bold cyan]PyAirflowTester Runtime Connection[/bold cyan]\n")

    analyzer = Analyzer(airflow_home=airflow_home, airflow_db=airflow_db)
    try:
        analyzer.connect()
    except AnalyzerNotImplementedError as e:
        console.print(f"[red]✗ {e}[/red]")
        raise SystemExit(1)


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
@click.option(
    "--inbox", metavar="DIR", help="Findings inbox to read (default: PAIF_OUTPUT_DIR)."
)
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
