"""Reports written by a real scan."""

import json
from pathlib import Path

from click.testing import CliRunner
from pyairflowtester.cli import main
from pyairflowtester.report import ReportGenerator

DAG = """from datetime import datetime
from airflow import DAG
import pandas as pd
with DAG("orders", start_date=datetime.now(), schedule="@daily") as dag:
    pass
"""


def _project(tmp_path: Path) -> None:
    (tmp_path / "dags" / "team").mkdir(parents=True)
    (tmp_path / "dags" / "team" / "my orders.py").write_text(DAG)
    (tmp_path / "dags" / ".venv").mkdir()
    (tmp_path / "dags" / ".venv" / "other.py").write_text(DAG)
    (tmp_path / "airflow.cfg").write_text("[webserver]\nrbac = False\n")


def test_sarif_points_at_the_file_and_line(tmp_path, monkeypatch):
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    args = ["scan", "--dags", "dags", "--airflow-cfg", "airflow.cfg"]
    done = CliRunner().invoke(main, [*args, "--format", "sarif", "--output", "o.sarif"])
    assert done.exit_code == 0, done.output
    results = json.loads(Path("o.sarif").read_text())["runs"][0]["results"]
    places = {
        (r["ruleId"], p["artifactLocation"]["uri"], p["region"]["startLine"])
        for r in results
        for p in [r["locations"][0]["physicalLocation"]]
    }
    assert ("AFW003", "dags/team/my%20orders.py", 1) in places
    assert ("AFW017", "dags/team/my%20orders.py", 4) in places
    assert {uri for _, uri, _ in places} == {"dags/team/my%20orders.py", "airflow.cfg"}


def test_sarif_for_a_scan_elsewhere_gives_the_whole_path(tmp_path, monkeypatch):
    _project(tmp_path)
    (tmp_path / "here").mkdir()
    monkeypatch.chdir(tmp_path / "here")
    path = tmp_path / "airflow.cfg"
    assert ReportGenerator._uri({"path": str(path)}) == path.resolve().as_uri()


def test_html_and_markdown_escape_scanned_text(tmp_path):
    found = [{"rule_id": "X", "affected_resource": "<script>a</script>", "message": "a | b"}]
    page = ReportGenerator().generate("html", found, tmp_path / "o.html").read_text()
    assert "<script>" not in page and "&lt;script&gt;" in page
    text = ReportGenerator().generate("markdown", found, tmp_path / "o.md").read_text()
    assert "a \\| b" in text
