"""Runtime analysis against history that real Airflows recorded.

The fixtures come from Airflow 2.9.3, 2.10.5 and 3.1.5 running
``fixtures/airflow/shop.py`` six times: ``load`` fails in even runs and stops
what follows, ``cleanup`` runs anyway and fails too, ``flaky`` fails on its
first try every time.
"""

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from pyairflowtester import AirflowConnectionError, Analyzer, Scanner, UnknownResourceError
from pyairflowtester.airflow_db import MetadataDB, find_database, masked
from pyairflowtester.cli import main
from pyairflowtester.paif_report import build_document

HERE = Path(__file__).parent / "fixtures" / "airflow"
NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)
VERSIONS = ["airflow_2_9", "airflow_2_10", "airflow_3_1"]
STOPPED = ["dbt", "publish", "report", "start_next"]


def database(folder: Path, name: str = "airflow_3_1", *more: str) -> str:
    path = folder / "airflow.db"
    with sqlite3.connect(path) as c:
        c.executescript((HERE / f"{name}.sql").read_text())
        for sql in more:
            c.execute(sql)
    c.close()
    return f"sqlite:///{path}"


@pytest.fixture(params=VERSIONS)
def airflow(request, tmp_path):
    with Analyzer(airflow_db=database(tmp_path, request.param), now=NOW) as analyzer:
        yield analyzer


@pytest.fixture
def dbt(tmp_path):
    """stg_orders -> orders -> customers, with a test on orders."""

    def node(name, **more):
        return {"name": name, "resource_type": "model", "fqn": ["p", name], **more}

    target = tmp_path / "dbt" / "target"
    target.mkdir(parents=True)
    edges = {
        "model.p.stg_orders": ["model.p.orders"],
        "model.p.orders": ["model.p.customers", "test.p.unique_orders.abc"],
    }
    nodes = {f"model.p.{n}": node(n) for n in ("stg_orders", "orders", "customers", "other")}
    nodes["test.p.unique_orders.abc"] = node("unique_orders", resource_type="test")
    (target / "manifest.json").write_text(json.dumps({"nodes": nodes, "child_map": edges}))
    return tmp_path / "dbt"


def results(folder: Path, day: int, **tests: str) -> Path:
    path = folder / f"run_results_{day:02}.json"
    found = [
        {"unique_id": f"test.p.{t}.abc", "status": s, "failures": s == "fail", "message": None}
        for t, s in tests.items()
    ]
    meta = {"generated_at": f"2026-12-{day:02}T06:00:00Z", "invocation_id": f"i{day}"}
    path.write_text(json.dumps({"metadata": meta, "results": found}))
    return path


# ---- Airflow history ----


def test_failed_runs_say_where_they_began(airflow):
    failed = airflow.analyze_dag_failures("shop")
    assert [f["run_id"] for f in failed] == ["run_6", "run_4", "run_2"]
    for f in failed:
        assert (f["root_causes"], f["also_failed"], f["blocked"]) == (
            ["load"],
            ["cleanup"],
            STOPPED,
        )
        assert f["started"] < f["ended"] and f["ended"].endswith("+00:00")
    assert airflow.analyze_dag_failures("quiet") == []


def test_hotspots(airflow):
    load, cleanup, flaky = airflow.detect_hotspots()
    assert (load["task_id"], load["runs"], load["failed_runs"]) == ("load", 6, 3)
    assert (load["failure_rate"], load["blocked_tasks"]) == (0.5, 12)
    assert load["failed_without_retries"] == 3 and load["recovered_runs"] == 0
    # It failed too, but stopped nothing.
    assert (cleanup["task_id"], cleanup["failed_runs"], cleanup["blocked_tasks"]) == (
        "cleanup",
        3,
        0,
    )
    assert (flaky["task_id"], flaky["failed_runs"], flaky["recovered_runs"]) == ("flaky", 0, 6)
    assert flaky["failed_attempts"] == 6
    assert len(airflow.detect_hotspots(limit=1)) == 1


def test_task_failures(airflow):
    flaky = airflow.analyze_task_failures("shop", "flaky")
    assert len(flaky) == 6 and all(f["recovered"] and not f["final"] for f in flaky)
    load = airflow.analyze_task_failures("shop", "load")
    assert [f["run_id"] for f in load] == ["run_6", "run_4", "run_2"]
    assert all(f["final"] and not f["recovered"] and f["duration_seconds"] > 0 for f in load)
    assert airflow.analyze_task_failures("shop", "extract") == []


def test_cascades_reach_other_dags(airflow):
    assert airflow.analyze_cascade_failures() == [
        {
            "dag_id": "shop",
            "task_id": "load",
            "cascading_runs": 3,
            "blocked_total": 12,
            "blocked_tasks": STOPPED,
            "dags_waiting": ["consumer", "triggered"],
        }
    ]


def test_blast_radius_follows_triggers_datasets_and_sensors(airflow):
    dag = airflow.calculate_blast_radius("shop")
    assert dag["dags"] == ["consumer", "triggered", "watcher"]
    assert dag["tasks"] == ["consumer.c", "triggered.t", "watcher.wait"]
    assert dag["observed"] == {"failed_runs": 3, "blocked_tasks": 12}
    task = airflow.calculate_blast_radius("shop.publish", "task")
    assert task["tasks"] == ["consumer.c", "shop.start_next", "triggered.t", "watcher.wait"]
    assert airflow.calculate_blast_radius("shop.flaky", "task")["tasks"] == []


def test_what_is_not_there_is_an_error_not_an_empty_answer(airflow):
    for ask in (
        lambda: airflow.analyze_dag_failures("nope"),
        lambda: airflow.analyze_task_failures("shop", "nope"),
        lambda: airflow.calculate_blast_radius("nope"),
        lambda: airflow.calculate_blast_radius("shop.nope", "task"),
    ):
        with pytest.raises(UnknownResourceError):
            ask()
    with pytest.raises(ValueError):
        airflow.calculate_blast_radius("shop", "table")


def test_only_the_period_asked_for(tmp_path):
    url = database(tmp_path)
    with Analyzer(airflow_db=url, days=1, now=NOW + timedelta(days=5)) as analyzer:
        assert analyzer.detect_hotspots() == [] and analyzer.analyze_dag_failures("shop") == []
        seen = analyzer.overview()
        assert (
            seen["runs"] == {} and seen["dags"] == 5 and seen["last_run"].startswith("2026-12-23")
        )
    with pytest.raises(ValueError):
        Analyzer(days=0)


def test_the_last_attempt_is_counted_once(tmp_path):
    """Clearing a failed task copies the attempt to the history as well."""
    copy = (
        "INSERT INTO task_instance_history (task_instance_id, task_id, dag_id, run_id, map_index, "
        "try_number, start_date, duration, state) SELECT 'x' || run_id, task_id, dag_id, run_id, "
        "map_index, try_number, start_date, duration, state FROM task_instance "
        "WHERE task_id = 'load' AND state = 'failed'"
    )
    with Analyzer(airflow_db=database(tmp_path, "airflow_3_1", copy), now=NOW) as analyzer:
        assert analyzer.detect_hotspots()[0]["failed_attempts"] == 3


def test_tasks_the_dag_no_longer_has(tmp_path):
    renamed = "UPDATE task_instance SET task_id = 'old_report' WHERE task_id = 'report'"
    with Analyzer(airflow_db=database(tmp_path, "airflow_3_1", renamed), now=NOW) as analyzer:
        (cascade,) = [c for c in analyzer.analyze_cascade_failures() if c["task_id"] == "load"]
        assert "dbt" in cascade["blocked_tasks"]
        assert len(analyzer.analyze_task_failures("shop", "old_report")) == 0


# ---- Static findings and dbt ----


def test_findings_are_joined_with_what_happened(airflow, tmp_path):
    dags = tmp_path / "dags"
    dags.mkdir()
    (dags / "shop.py").write_text((HERE / "shop.py").read_text())
    (dags / "new.py").write_text("import pandas\nfrom airflow import DAG\nd = DAG('new')\n")
    joined = airflow.correlate(Scanner().scan_dags(dags), dags)
    assert joined["findings"] and {f["file"] for f in joined["findings"]} == {"shop.py"}
    seen = joined["findings"][0]
    assert seen["dag_ids"] == ["consumer", "quiet", "shop", "triggered", "watcher"]
    assert seen["observed"]["failed_runs"] == 3
    assert seen["observed"]["failing_tasks"] == ["shop.load", "shop.cleanup"]
    assert {f["file"] for f in joined["never_ran"]} == {"new.py"}
    assert joined["unexplained"] == []
    nothing = airflow.correlate([], dags)
    assert nothing["unexplained"][0]["dag_id"] == "shop"


def test_import_findings_belong_to_their_dag(tmp_path):
    """The finding names the module; the report used to call that a DAG."""
    (tmp_path / "new.py").write_text("import pandas\nfrom airflow import DAG\nd = DAG('new')\n")
    found = [v for v in Scanner().scan_dags(tmp_path) if v["affected_resource"] == "pandas"]
    assert found and found[0]["file"] == "new.py"
    doc = build_document(found, dags_dir=tmp_path)
    assert "airflow.dag:new" in json.dumps(doc.findings)
    assert "airflow.dag:pandas" not in json.dumps(doc.findings)


def test_dbt_models_in_the_blast_radius(tmp_path, dbt):
    """The dbt task selects orders: its command is read from Airflow itself."""
    with Analyzer(airflow_db=database(tmp_path), dbt_project=dbt, now=NOW) as analyzer:
        task = analyzer.calculate_blast_radius("shop.load", "task")
        assert task["dbt_nodes"] == ["dbt.model:customers", "dbt.model:orders"]
        assert analyzer.calculate_blast_radius("shop.publish", "task")["dbt_nodes"] == []
        model = analyzer.calculate_blast_radius("stg_orders", "model")
        assert model["dbt_nodes"] == ["dbt.model:customers", "dbt.model:orders"]
        assert "shop.dbt" in model["tasks"] and "consumer.c" in model["tasks"]
        assert model["observed"] is None
        last = analyzer.calculate_blast_radius("customers", "model")
        assert last["tasks"] == [] and last["dbt_nodes"] == []
        with pytest.raises(UnknownResourceError):
            analyzer.calculate_blast_radius("nope", "model")


def test_dbt_test_history(tmp_path, dbt):
    kept = tmp_path / "kept"
    kept.mkdir()
    for day, orders, broke in (
        (10, "pass", "pass"),
        (11, "fail", "pass"),
        (12, "pass", "fail"),
        (13, "skipped", "fail"),
        (14, "warn", "fail"),
        (15, "error", "error"),
    ):
        results(kept, day, unique_orders=orders, not_null=broke)
    # The latest is also among the kept ones: the same invocation.
    latest = results(kept, 15, unique_orders="error", not_null="error")
    (dbt / "target" / "run_results.json").write_text(latest.read_text())
    analyzer = Analyzer(dbt_project=dbt, dbt_results=[kept], now=NOW)
    failures = analyzer.get_dbt_test_failures()
    assert len(failures) == 7
    assert failures[0]["at"].startswith("2026-12-15") and failures[0]["status"] == "error"
    assert {f["test"] for f in failures} == {"unique_orders", "not_null"}
    assert failures[-1]["checks"] == ["dbt.model:orders"]
    # The other one broke and stayed broken: that is not flaky.
    (flaky,) = analyzer.detect_flaky_tests()
    assert (flaky["test"], flaky["flips"], flaky["runs"]) == ("unique_orders", 3, 5)
    assert flaky["failing_now"] and flaky["failed_runs"] == 2
    recent = Analyzer(dbt_results=[kept], days=10, now=NOW)
    assert {f["at"][:10] for f in recent.get_dbt_test_failures()} == {"2026-12-14", "2026-12-15"}


def test_bad_dbt_results(tmp_path):
    (tmp_path / "run_results.json").write_text('{"results": []}')
    with pytest.raises(ValueError, match="run_results"):
        Analyzer(dbt_results=[tmp_path]).get_dbt_test_failures()
    with pytest.raises(ValueError, match="No dbt results"):
        Analyzer().detect_flaky_tests()


# ---- Finding and opening the database ----


def test_where_the_database_is_looked_for(tmp_path, monkeypatch):
    for name in ("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN", "AIRFLOW__CORE__SQL_ALCHEMY_CONN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AIRFLOW_HOME", str(tmp_path))
    with pytest.raises(AirflowConnectionError, match="No Airflow metadata database"):
        find_database()
    url = database(tmp_path)
    assert find_database() == f"sqlite:///{(tmp_path / 'airflow.db').resolve()}"
    config = tmp_path / "airflow.cfg"
    config.write_text("[database]\nsql_alchemy_conn_cmd = touch /tmp/never\n")
    with pytest.raises(AirflowConnectionError, match="sql_alchemy_conn_cmd"):
        find_database()
    config.write_text("[core]\nsql_alchemy_conn = postgresql://u:100%25@db/airflow\n")
    assert find_database() == "postgresql://u:100%25@db/airflow"
    monkeypatch.setenv("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN", "mysql://env/airflow")
    assert find_database() == "mysql://env/airflow"
    assert find_database(airflow_home=str(tmp_path)).startswith("postgresql")
    assert find_database(airflow_db=url) == url


def test_nothing_is_written(tmp_path):
    url = database(tmp_path)
    before = (tmp_path / "airflow.db").read_bytes()
    with Analyzer(airflow_db=url, now=NOW) as analyzer:
        analyzer.analyze_cascade_failures()
        with pytest.raises(AirflowConnectionError, match="readonly"):
            analyzer.db.rows("DELETE FROM dag_run")
    assert (tmp_path / "airflow.db").read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["airflow.db"]


def test_a_database_with_a_write_ahead_log(tmp_path):
    """Airflow 3 uses one: readable while Airflow runs, and when it does not."""
    url = database(tmp_path)
    live = sqlite3.connect(tmp_path / "airflow.db")
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("UPDATE dag_run SET state = 'failed' WHERE dag_id = 'quiet'")
    live.commit()
    with Analyzer(airflow_db=url, now=NOW) as analyzer:
        assert len(analyzer.analyze_dag_failures("quiet")) == 1
    live.close()
    tmp_path.chmod(0o555)
    try:
        with Analyzer(airflow_db=url, now=NOW) as analyzer:
            assert len(analyzer.analyze_dag_failures("quiet")) == 1
    finally:
        tmp_path.chmod(0o755)


def test_what_cannot_be_opened_says_why(tmp_path):
    sqlite3.connect(tmp_path / "other.db").close()
    (tmp_path / "text.db").write_text("not a database, but long enough to be read as one" * 30)
    for url, why in (
        (f"sqlite:///{tmp_path}/none.db", "no such SQLite"),
        (f"sqlite:///{tmp_path}/other.db", "not an Airflow metadata database"),
        (f"sqlite:///{tmp_path}/text.db", "not a database"),
        ("oracle://u:secret@db/x", "expected a sqlite"),
    ):
        with pytest.raises(AirflowConnectionError, match=why) as error:
            MetadataDB.open(url)
        assert "secret" not in str(error.value)
    with pytest.raises(AirflowConnectionError, match="connect"):
        Analyzer().detect_hotspots()
    assert masked("postgresql://u:p@ss@db/x") == "postgresql://u:***@db/x"


@pytest.mark.skipif("PYAIRFLOWTESTER_TEST_POSTGRES" not in os.environ, reason="needs PostgreSQL")
@pytest.mark.parametrize("name", VERSIONS)
def test_postgres_gives_the_same_answers(tmp_path, name):
    from sqlalchemy import create_engine, text

    url = os.environ["PYAIRFLOWTESTER_TEST_POSTGRES"]  # emptied here: not a real Airflow's
    script = (HERE / f"{name}.sql").read_text()
    for old, new in (("TIMESTAMP", "timestamptz"), ("DATETIME", "timestamptz"), ("BLOB", "bytea")):
        script = script.replace(f" {old}", f" {new}")
    script = script.replace(" BOOLEAN", " smallint")
    with create_engine(url.replace("postgresql", "postgresql+psycopg2", 1)).begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
        c.connection.cursor().execute("SET TIME ZONE 'UTC';" + script)
    answers = []
    # Whatever driver Airflow itself is set up with.
    for db in (database(tmp_path, name), url.replace("postgresql", "postgresql+asyncpg", 1)):
        with Analyzer(airflow_db=db, now=NOW) as analyzer:
            answers.append(
                (
                    analyzer.overview()["runs"],
                    analyzer.analyze_dag_failures("shop"),
                    analyzer.analyze_task_failures("shop", "flaky"),
                    analyzer.detect_hotspots(),
                    analyzer.analyze_cascade_failures(),
                    analyzer.calculate_blast_radius("shop.load", "task"),
                    analyzer.correlate(Scanner().scan_dags(HERE), HERE),
                )
            )
            with pytest.raises(AirflowConnectionError):
                analyzer.db.rows("DELETE FROM dag_run")
    assert answers[0] == answers[1]


def test_servers_need_their_extra(monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "sqlalchemy", None)
    with pytest.raises(AirflowConnectionError, match=r"pyairflowtester\[postgres\]") as error:
        MetadataDB.open("postgresql+psycopg2://u:secret@db/x")
    assert "secret" not in str(error.value)


# ---- Command line ----


def test_connect_command(tmp_path):
    database(tmp_path)
    days = str((datetime.now(timezone.utc) - NOW).days + 30)
    done = CliRunner().invoke(main, ["connect", "--airflow-home", str(tmp_path), "--days", days])
    assert done.exit_code == 0, done.output
    assert "DAGs: 5" in done.output and "3 failed" in done.output
    missing = CliRunner().invoke(main, ["connect", "--airflow-db", f"sqlite:///{tmp_path}/no.db"])
    assert missing.exit_code == 1 and "no such SQLite" in missing.output


def test_runtime_command(tmp_path, dbt):
    url = database(tmp_path)
    results(dbt / "target", 20, unique_orders="fail").rename(dbt / "target" / "run_results.json")
    days = str((datetime.now(timezone.utc) - NOW).days + 30)

    def run(*more):
        args = ["runtime", "--airflow-db", url, "--days", days, "--format", "json", *more]
        done = CliRunner().invoke(main, args)
        assert done.exit_code == 0, done.output
        return json.loads(done.stdout)

    everything = run("--dags", str(HERE), "--dbt", str(dbt))
    assert everything["hotspots"][0]["task_id"] == "load"
    assert everything["cascades"][0]["blocked_total"] == 12
    assert everything["correlation"]["findings"][0]["observed"]["failed_runs"] == 3
    assert everything["dbt_test_failures"][0]["checks"] == ["dbt.model:orders"]
    assert len(run("--dag", "shop", "--limit", "2")["failed_runs"]) == 2
    assert run("--blast-radius", "shop.load")["blast_radius"]["source_type"] == "task"
    assert (
        run("--blast-radius", "orders", "--dbt", str(dbt))["blast_radius"]["source_type"] == "model"
    )
    for more in ([], ["--dag", "shop"], ["--blast-radius", "shop"], ["--dags", str(HERE)]):
        text = CliRunner().invoke(main, ["runtime", "--airflow-db", url, "--days", days, *more])
        assert text.exit_code == 0 and "failed" in text.output, text.output
    wrong = CliRunner().invoke(main, ["runtime", "--airflow-db", url, "--dag", "nope"])
    assert wrong.exit_code == 1 and "no DAG 'nope'" in wrong.output
