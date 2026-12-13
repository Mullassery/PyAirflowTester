"""PAIF output and the data-pipeline rules (AFW016-AFW021)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from pyairflowtester.cli import main
from pyairflowtester.rules.pipeline import (
    CatchupWithoutLimitRule,
    DbtSelectorRule,
    DynamicStartDateRule,
    NonIdempotentClockRule,
    PiiInLogsRule,
    PiiInXComRule,
    dbt_selectors,
)

SCHEMA = json.loads((Path(__file__).parent / "paif-1.0.schema.json").read_text())

DAG = """
import logging
from datetime import datetime
import pendulum
from airflow import DAG
from airflow.operators.bash import BashOperator
from airflow.operators.python import PythonOperator

log = logging.getLogger(__name__)


def extract(**context):
    cutoff = datetime.now()
    row = {"email": "x", "amount": 1}
    log.info("loaded customer %s", row["email"])
    log.info("loaded %d rows", len([row]))
    context["ti"].xcom_push(key="customer_email", value=row["email"])


with DAG(dag_id="orders_daily", start_date=datetime.now(), catchup=True, schedule="@daily") as dag:
    t1 = PythonOperator(task_id="extract", python_callable=extract)
    t2 = BashOperator(task_id="dbt", bash_command="dbt run --select stg_orderz+ tag:finance --target prod")
    t1 >> t2
"""

CLEAN = """
import pendulum
from airflow import DAG

with DAG(
    dag_id="clean",
    start_date=pendulum.datetime(2026, 1, 1, tz="UTC"),
    catchup=True,
    max_active_runs=1,
    schedule="@daily",
) as dag:
    pass
"""


def _ids(violations):
    return [v["rule_id"] for v in violations]


def test_clock_and_start_date_are_told_apart():
    clock = NonIdempotentClockRule().evaluate(DAG, "orders.py")
    start = DynamicStartDateRule().evaluate(DAG, "orders.py")
    assert [v["line"] for v in clock] == [13]
    assert [v["line"] for v in start] == [20]
    assert NonIdempotentClockRule().evaluate(CLEAN, "c.py") == []
    assert DynamicStartDateRule().evaluate(CLEAN, "c.py") == []


def test_catchup_needs_max_active_runs():
    assert _ids(CatchupWithoutLimitRule().evaluate(DAG, "o.py")) == ["AFW018"]
    assert CatchupWithoutLimitRule().evaluate(CLEAN, "c.py") == []


def test_pii_in_logs_and_xcom_but_not_counts():
    logs = PiiInLogsRule().evaluate(DAG, "o.py")
    assert len(logs) == 1 and logs[0]["personal_fields"] == ["email"]
    xcom = PiiInXComRule().evaluate(DAG, "o.py")
    assert "customer_email" in xcom[0]["personal_fields"]


def test_dbt_selectors_are_parsed():
    assert dbt_selectors("dbt run --select stg_orderz+ tag:finance --target prod") == [
        "stg_orderz+",
        "tag:finance",
    ]
    assert dbt_selectors("dbt build -s +orders --exclude x") == ["+orders"]
    assert dbt_selectors("echo hello") == []


def _manifest(tmp_path: Path) -> Path:
    manifest = {
        "nodes": {
            "model.p.stg_orders": {
                "name": "stg_orders",
                "tags": ["finance"],
                "original_file_path": "models/staging/stg_orders.sql",
            }
        },
        "sources": {"source.p.raw.orders": {"source_name": "raw", "name": "orders"}},
    }
    path = tmp_path / "target" / "manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(manifest))
    return path


def test_dbt_selector_must_match_a_node(tmp_path):
    rule = DbtSelectorRule(_manifest(tmp_path))
    found = rule.evaluate(DAG, "o.py")
    assert [v["selector"] for v in found] == ["stg_orderz+"]
    ok = 'cmd = "dbt build --select +stg_orders path:models/staging source:raw tag:finance state:modified+"'
    assert rule.evaluate(ok, "o.py") == []
    assert DbtSelectorRule(None).evaluate(DAG, "o.py") == []  # no manifest: rule is skipped


def test_scan_paif_exports_every_finding(tmp_path):
    jsonschema = pytest.importorskip("jsonschema")
    dags = tmp_path / "dags"
    dags.mkdir()
    (dags / "orders.py").write_text(DAG)
    _manifest(tmp_path / "dbt")
    out = tmp_path / "af.paif.json"
    result = CliRunner().invoke(
        main,
        [
            "scan",
            "--dags",
            str(dags),
            "--dbt",
            str(tmp_path / "dbt"),
            "--format",
            "paif",
            "--output",
            str(out),
            "--severity",
            "critical",
        ],
        env={"TRACEPARENT": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
    )
    assert result.exit_code == 0, result.output
    doc = json.loads(out.read_text())
    jsonschema.validate(doc, SCHEMA)
    rules = {f["rule_id"] for f in doc["findings"]}
    # --severity only trims the console; PAIF keeps the low findings too
    assert {"AIRFLOW.AFW013", "AIRFLOW.AFW016", "AIRFLOW.AFW019", "AIRFLOW.AFW021"} <= rules
    assert not any(r.startswith("AIRFLOW.DBT") for r in rules)  # owned by PyDBTGuard
    pii = next(f for f in doc["findings"] if f["rule_id"] == "AIRFLOW.AFW019")
    assert pii["resource"]["id"] == "airflow.dag:orders_daily"
    assert pii["privacy"]["personal_data"] is True
    assert pii["resource"]["location"]["line"] == 15
    assert doc["trace"]["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    fingerprints = [f["fingerprint"] for f in doc["findings"]]
    assert len(fingerprints) == len(set(fingerprints))


def test_scan_fail_on_and_inbox(tmp_path, monkeypatch):
    dags = tmp_path / "dags"
    dags.mkdir()
    (dags / "orders.py").write_text(DAG)
    monkeypatch.setenv("PAIF_OUTPUT_DIR", str(tmp_path / "inbox"))
    result = CliRunner().invoke(
        main,
        [
            "scan",
            "--dags",
            str(dags),
            "--format",
            "paif",
            "--output",
            str(tmp_path / "x.json"),
            "--fail-on",
            "high",
        ],
    )
    assert result.exit_code == 1
    assert len(list((tmp_path / "inbox").glob("pyairflowtester-*.paif.json"))) == 1
    legacy = CliRunner().invoke(main, ["scan", "--dags", str(dags)])
    assert legacy.exit_code == 0  # default --fail-on never keeps the old behaviour


def test_deprecated_commands_name_the_owner():
    result = CliRunner().invoke(main, ["dependency", "--help"])
    assert result.exit_code == 0
    assert "PyBlastRadius" in result.output
