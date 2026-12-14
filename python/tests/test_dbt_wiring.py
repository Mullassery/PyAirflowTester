"""Which dbt models each DAG task builds (scan JSON ``dbt_tasks``)."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner
from pyairflowtester.cli import main
from pyairflowtester.dbt_wiring import Manifest, dbt_tasks

MANIFEST = {
    "nodes": {
        "model.shop.stg_orders": {
            "name": "stg_orders",
            "resource_type": "model",
            "tags": [],
            "original_file_path": "models/staging/stg_orders.sql",
            "fqn": ["shop", "staging", "stg_orders"],
        },
        "model.shop.orders": {
            "name": "orders",
            "resource_type": "model",
            "tags": ["finance"],
            "original_file_path": "models/marts/orders.sql",
            "fqn": ["shop", "marts", "orders"],
        },
        "model.shop.revenue": {
            "name": "revenue",
            "resource_type": "model",
            "tags": ["finance"],
            "original_file_path": "models/marts/revenue.sql",
            "fqn": ["shop", "marts", "revenue"],
        },
        "seed.shop.countries": {"name": "countries", "resource_type": "seed", "tags": []},
        "test.shop.not_null_orders_id": {"name": "not_null_orders_id", "resource_type": "test"},
    },
    "sources": {
        "source.shop.raw.orders": {
            "name": "orders",
            "source_name": "raw",
            "resource_type": "source",
        },
    },
    "exposures": {"exposure.shop.dash": {"name": "dash", "resource_type": "exposure"}},
    "child_map": {
        "source.shop.raw.orders": ["model.shop.stg_orders"],
        "model.shop.stg_orders": ["model.shop.orders", "test.shop.not_null_orders_id"],
        "model.shop.orders": ["model.shop.revenue", "exposure.shop.dash"],
        "seed.shop.countries": ["model.shop.orders"],
    },
}


def _names(manifest, selector):
    nodes, ok = manifest.select(selector)
    return ok, sorted(uid.split(".")[-1] for uid in nodes)


def test_selector_syntax():
    m = Manifest(MANIFEST)
    assert _names(m, "stg_orders") == (True, ["stg_orders"])
    assert _names(m, "stg_orders+") == (
        True,
        ["dash", "not_null_orders_id", "orders", "revenue", "stg_orders"],
    )
    assert _names(m, "stg_orders1+") == (True, [])
    assert _names(m, "+orders") == (
        True,
        ["countries", "orders", "orders", "stg_orders"],
    )  # + raw.orders
    assert _names(m, "1+revenue") == (True, ["orders", "revenue"])
    assert _names(m, "tag:finance") == (True, ["orders", "revenue"])
    assert _names(m, "path:models/marts") == (True, ["orders", "revenue"])
    assert _names(m, "source:raw.orders+")[1][:2] == ["dash", "not_null_orders_id"]
    assert _names(m, "fqn:shop.staging.*") == (True, ["stg_orders"])
    assert _names(m, "tag:finance,orders+") == (True, ["orders", "revenue"])
    assert _names(m, "*orders") == (True, ["orders", "stg_orders"])
    assert _names(m, "state:modified+") == (False, [])


def test_dbt_tasks_resolve_to_built_models(tmp_path):
    dags = tmp_path / "dags"
    dags.mkdir()
    (dags / "shop.py").write_text(
        "from airflow import DAG\n"
        "from airflow.operators.bash import BashOperator\n"
        "with DAG(dag_id='shop_daily') as dag:\n"
        "    build = BashOperator(task_id='build',\n"
        "                         bash_command='dbt build --select stg_orders+ --target prod')\n"
        "    check = BashOperator(task_id='check', bash_command='dbt test -s tag:finance')\n"
        "    later = BashOperator(task_id='later',\n"
        "                         bash_command='dbt run --select state:modified+')\n"
        "other = DAG('nightly')\n"
        "seed = BashOperator(task_id='seed',\n"
        "                    bash_command='dbt seed --select countries', dag=other)\n"
    )
    (dags / "broken.py").write_text("dbt = 'dbt run'\ndef (:\n")
    tasks, errors = dbt_tasks(dags, Manifest(MANIFEST))
    by_task = {t["task_id"]: t for t in tasks}
    # run/build create models only: no tests, sources or exposures
    assert by_task["build"]["dag_id"] == "shop_daily"
    assert by_task["build"]["verbs"] == ["build"]
    assert by_task["build"]["nodes"] == [
        "dbt.model:orders",
        "dbt.model:revenue",
        "dbt.model:stg_orders",
    ]
    assert by_task["check"]["verbs"] == ["test"]
    assert by_task["check"]["nodes"] == ["dbt.model:orders", "dbt.model:revenue"]
    assert by_task["later"]["unresolved"] == ["state:modified+"] and by_task["later"]["nodes"] == []
    assert by_task["seed"]["dag_id"] == "nightly" and by_task["seed"]["nodes"] == [
        "dbt.seed:countries"
    ]
    assert errors and errors[0].startswith("broken.py")


def test_scan_json_carries_dbt_tasks_even_without_violations(tmp_path):
    dags = tmp_path / "dags"
    dags.mkdir()
    (dags / "shop.py").write_text(
        "from airflow import DAG\n"
        "from airflow.operators.bash import BashOperator\n"
        "with DAG(dag_id='shop_daily', catchup=False, schedule=None) as dag:\n"
        "    build = BashOperator(task_id='build',\n"
        "                         bash_command='dbt run --select orders', retries=2)\n"
    )
    dbt = tmp_path / "dbt"
    (dbt / "target").mkdir(parents=True)
    (dbt / "target" / "manifest.json").write_text(json.dumps(MANIFEST))
    out = tmp_path / "report.json"
    result = CliRunner().invoke(
        main,
        ["scan", "--dags", str(dags), "--dbt", str(dbt), "--format", "json", "--output", str(out)],
    )
    assert result.exit_code == 0, result.output
    report = json.loads(out.read_text())
    assert report["dags_dir"] == str(Path(dags).resolve())
    assert report["dbt_tasks"][0]["nodes"] == ["dbt.model:orders"]
