"""Runtime analysis: what really failed, from Airflow's own history.

``Analyzer`` reads the Airflow metadata database (read-only) and, when given,
dbt's ``run_results.json`` files. It answers which tasks fail, which failures
take others down with them, and which static findings sit on DAGs that do fail.

Failed attempts come from ``task_instance_history`` (Airflow 2.10 and later)
or ``task_fail`` (earlier). Before 2.10 the state of a retried attempt is only
known as "failed". Airflow deletes this history when a DAG is deleted or with
``airflow db clean``, and nothing here can tell a quiet DAG from a cleaned one.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple

from pyairflowtester import dbt_history
from pyairflowtester.airflow_db import (
    AirflowConnectionError,
    MetadataDB,
    find_database,
    when,
)
from pyairflowtester.dbt_wiring import _BUILT, _VERB, Manifest, resource_id
from pyairflowtester.models import SEVERITY_WEIGHTS

__all__ = ["AirflowConnectionError", "Analyzer", "UnknownResourceError"]

DBT_BUILDS = {"run", "build", "seed", "snapshot"}


class UnknownResourceError(ValueError):
    """Asked about a DAG, task or dbt node that is not there."""


def _text(value: Any) -> Optional[str]:
    at = when(value)
    return at.isoformat() if at else None


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _reach(start: Iterable[str], edges: Mapping[str, Iterable[str]]) -> Set[str]:
    """Everything downstream of ``start``, without ``start`` itself unless in a loop."""
    seen: Set[str] = set()
    todo = list(start)
    while todo:
        for other in edges.get(todo.pop(), ()):
            if other not in seen:
                seen.add(other)
                todo.append(other)
    return seen


class Analyzer:
    """Correlates run history with DAG structure, dbt and static findings.

    Call :meth:`connect` first, or use it as a context manager. ``days`` limits
    every answer to runs started in that period.
    """

    def __init__(
        self,
        airflow_home: Optional[str] = None,
        airflow_db: Optional[str] = None,
        *,
        days: float = 30,
        dbt_project: "Path | str | None" = None,
        dbt_results: Iterable["Path | str"] = (),
        now: Optional[datetime] = None,
    ):
        """
        Args:
            airflow_home: Airflow home directory, to find the database from.
            airflow_db: Database address, as in ``sql_alchemy_conn``.
            days: How far back to look.
            dbt_project: dbt project folder; its ``target`` gives the manifest
                and the latest test results.
            dbt_results: Kept ``run_results`` files, or folders of them.
            now: The end of the period; the present unless given.
        """
        if days <= 0:
            raise ValueError("days must be more than 0")
        self.airflow_home = airflow_home
        self.airflow_db = airflow_db
        self.days = days
        self.since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
        self.dbt_project = Path(dbt_project) if dbt_project else None
        self.dbt_results = [Path(p) for p in dbt_results]
        self.db_connection: Optional[MetadataDB] = None
        self._dags: Dict[str, Mapping[str, Any]] = {}
        self._history: Optional[List[Dict[str, Any]]] = None
        self._manifest: Optional[Manifest] = None

    # ---- Connecting ----

    def connect(self) -> bool:
        """Open the metadata database. Raises ``AirflowConnectionError`` when it cannot."""
        self.close()
        self.db_connection = MetadataDB.open(find_database(self.airflow_home, self.airflow_db))
        return True

    def close(self) -> None:
        if self.db_connection:
            self.db_connection.close()
        self.db_connection = None
        self._dags, self._history = {}, None

    def __enter__(self) -> "Analyzer":
        self.connect()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @property
    def db(self) -> MetadataDB:
        if self.db_connection is None:
            raise AirflowConnectionError("Not connected: call connect() first")
        return self.db_connection

    def overview(self) -> Dict[str, Any]:
        """What there is to analyze, so that "no failures" can be told from "no runs"."""
        counts = self.db.rows(
            "SELECT state, count(*) AS n FROM dag_run WHERE start_date >= :since GROUP BY state",
            since=self.since,
        )
        last = self.db.rows("SELECT max(start_date) AS at FROM dag_run")[0]["at"]
        return {
            "database": self.db.url,
            "days": self.days,
            "dags": self.db.rows("SELECT count(DISTINCT dag_id) AS n FROM serialized_dag")[0]["n"],
            "runs": {str(r["state"]): r["n"] for r in counts},
            "last_run": _text(last),
        }

    # ---- DAG structure, as the scheduler last stored it ----

    def _dag(self, dag_id: str) -> Mapping[str, Any]:
        if dag_id not in self._dags:
            self._dags[dag_id] = self.db.dag_data(dag_id)
        return self._dags[dag_id]

    def _tasks(self, dag_id: str) -> Dict[str, Mapping[str, Any]]:
        tasks = {}
        for task in self._dag(dag_id).get("tasks") or []:
            task = task.get("__var", task)
            tasks[task["task_id"]] = task
        return tasks

    def _edges(self, dag_id: str) -> Dict[str, List[str]]:
        return {
            task_id: list(task.get("downstream_task_ids") or task.get("_downstream_task_ids") or [])
            for task_id, task in self._tasks(dag_id).items()
        }

    def _known(self, dag_id: str, task_id: Optional[str] = None) -> None:
        """Raise unless this DAG, and task, is stored or has run."""
        where, params = "dag_id = :dag_id", {"dag_id": dag_id}
        if not self._dag(dag_id) and not self.db.rows(
            f"SELECT 1 AS x FROM dag_run WHERE {where} LIMIT 1", **params
        ):
            raise UnknownResourceError(f"This Airflow has no DAG {dag_id!r}")
        if task_id is None or task_id in self._tasks(dag_id):
            return
        where, params = where + " AND task_id = :task_id", {**params, "task_id": task_id}
        if not self.db.rows(f"SELECT 1 AS x FROM task_instance WHERE {where} LIMIT 1", **params):
            raise UnknownResourceError(f"DAG {dag_id!r} has no task {task_id!r}")

    def _all_dags(self) -> List[str]:
        return [r["dag_id"] for r in self.db.rows("SELECT DISTINCT dag_id FROM serialized_dag")]

    def _dag_links(self) -> List[Dict[str, Optional[str]]]:
        """DAGs that start or wait for one another: which task of which DAG leads where."""
        links: List[Dict[str, Optional[str]]] = []
        makes: Dict[str, List[Tuple[str, Optional[str]]]] = defaultdict(list)
        takes: Dict[str, List[str]] = defaultdict(list)
        for dag_id in self._all_dags():
            for task_id, task in self._tasks(dag_id).items():
                for outlet in (task.get("outlets") or []) + (
                    (task.get("partial_kwargs") or {}).get("outlets") or []
                ):
                    outlet = outlet.get("__var", outlet) if isinstance(outlet, dict) else {}
                    if outlet.get("uri"):
                        makes[outlet["uri"]].append((dag_id, task_id))
            for link in self._dag(dag_id).get("dag_dependencies") or []:
                kind, key = link.get("dependency_type"), str(link.get("dependency_id"))
                source, target = link.get("source"), link.get("target")
                if kind == "trigger" and source == dag_id:
                    links.append({"from": dag_id, "task": key, "to": target, "by": "trigger"})
                elif kind == "sensor" and target == dag_id:
                    waits = self._tasks(dag_id).get(key, {})
                    ids = waits.get("external_task_ids") or [waits.get("external_task_id")]
                    links += [
                        {"from": source, "task": w, "to": dag_id, "by": "sensor"} for w in ids
                    ]
                elif kind in ("dataset", "asset") and target == dag_id:
                    takes[_uri(link)].append(dag_id)
        for uri, consumers in takes.items():
            for maker, by_task in makes.get(uri, []):
                links += [{"from": maker, "task": by_task, "to": c, "by": uri} for c in consumers]
        return links

    # ---- Run history ----

    def _attempts(self) -> List[Dict[str, Any]]:
        """Every failed attempt and blocked task in the period.

        ``final`` attempts are how the task ended in that run; the others were
        tried again. ``blocked`` tasks never ran, because of one upstream.
        """
        if self._history is not None:
            return self._history
        columns = "t.dag_id, t.task_id, t.run_id, t.map_index, t.start_date, t.end_date, t.duration"
        runs = "JOIN dag_run r ON r.dag_id = t.dag_id AND r.run_id = t.run_id"
        out = [
            {**r, "final": True, "blocked": r["state"] == "upstream_failed"}
            for r in self.db.rows(
                f"SELECT {columns}, t.state, t.try_number, t.max_tries, t.operator, "
                f"r.start_date AS run_started FROM task_instance t {runs} "
                "WHERE r.start_date >= :since AND t.state IN ('failed', 'upstream_failed')",
                since=self.since,
            )
        ]
        if "task_instance_history" in self.db.tables:
            earlier = self.db.rows(
                f"SELECT {columns}, t.try_number, n.state AS ended, r.start_date AS run_started "
                f"FROM task_instance_history t {runs} "
                "JOIN task_instance n ON n.dag_id = t.dag_id AND n.task_id = t.task_id "
                "AND n.run_id = t.run_id AND n.map_index = t.map_index "
                # The last attempt can be in both tables: count it once.
                "WHERE r.start_date >= :since AND t.state IN ('failed', 'up_for_retry') "
                "AND NOT (n.state = 'failed' AND n.try_number = t.try_number)",
                since=self.since,
            )
        elif "task_fail" in self.db.tables:
            earlier = [
                r
                for r in self.db.rows(
                    f"SELECT {columns}, n.state AS ended, n.start_date AS last_start, "
                    f"r.start_date AS run_started FROM task_fail t {runs} "
                    "JOIN task_instance n ON n.dag_id = t.dag_id AND n.task_id = t.task_id "
                    "AND n.run_id = t.run_id AND n.map_index = t.map_index "
                    "WHERE r.start_date >= :since",
                    since=self.since,
                )
                if not (r["ended"] == "failed" and when(r["start_date"]) == when(r["last_start"]))
            ]
        else:
            earlier = []
        out += [{**r, "final": False, "blocked": False} for r in earlier]
        for row in out:
            for key in ("start_date", "end_date", "run_started"):
                row[key] = when(row[key])
        self._history = out
        return out

    def _finished_runs(self) -> Dict[Tuple[str, str], int]:
        """In how many runs each task ran to an end, either way."""
        return {
            (r["dag_id"], r["task_id"]): r["n"]
            for r in self.db.rows(
                "SELECT t.dag_id, t.task_id, count(DISTINCT t.run_id) AS n FROM task_instance t "
                "JOIN dag_run r ON r.dag_id = t.dag_id AND r.run_id = t.run_id "
                "WHERE r.start_date >= :since AND t.state IN ('success', 'failed') "
                "GROUP BY t.dag_id, t.task_id",
                since=self.since,
            )
        }

    def _causes(self, dag_id: str, failed: Set[str], blocked: Set[str]) -> Dict[str, List[str]]:
        """Which failed task blocked which tasks in one run.

        A blocked task is put down to its nearest failed tasks upstream. One the
        stored DAG no longer has can only be put down to a run's single failure.
        """
        edges = self._edges(dag_id)
        out: Dict[str, List[str]] = {task: [] for task in failed}
        for task in failed:
            through = {k: v for k, v in edges.items() if k == task or k in blocked}
            out[task] = sorted(_reach([task], through) & blocked)
        lost = blocked - {b for found in out.values() for b in found}
        if lost and len(failed) == 1:
            only = next(iter(failed))
            out[only] = sorted({*out[only], *lost})
        return out

    def _failed_runs(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        runs: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for a in self._attempts():
            if a["final"]:
                run = runs.setdefault(
                    (a["dag_id"], a["run_id"]),
                    {"started": a["run_started"], "failed": set(), "blocked": set()},
                )
                run["blocked" if a["blocked"] else "failed"].add(a["task_id"])
        for (dag_id, _), run in runs.items():
            run["causes"] = self._causes(dag_id, run["failed"], run["blocked"])
        return runs

    # ---- Questions ----

    def analyze_dag_failures(self, dag_id: str) -> List[Dict[str, Any]]:
        """Each failed run of this DAG, newest first, with the tasks it began with.

        ``root_causes`` failed with no failed task upstream. ``also_failed`` ran
        after one anyway, because of its trigger rule. ``blocked`` never ran.
        """
        self._known(dag_id)
        found = self.db.rows(
            "SELECT run_id, run_type, start_date, end_date FROM dag_run WHERE dag_id = :dag_id "
            "AND state = 'failed' AND start_date >= :since ORDER BY start_date DESC",
            dag_id=dag_id,
            since=self.since,
        )
        edges, runs = self._edges(dag_id), self._failed_runs()
        out = []
        for row in found:
            run = runs.get((dag_id, row["run_id"]), {"failed": set(), "blocked": set()})
            after = {t for f in run["failed"] for t in _reach([f], edges)} & run["failed"]
            out.append(
                {
                    "run_id": row["run_id"],
                    "run_type": row["run_type"],
                    "started": _text(row["start_date"]),
                    "ended": _text(row["end_date"]),
                    # Empty when the run itself failed, for example by its timeout.
                    "root_causes": sorted(run["failed"] - after),
                    "also_failed": sorted(after),
                    "blocked": sorted(run["blocked"]),
                }
            )
        return out

    def analyze_task_failures(self, dag_id: str, task_id: str) -> List[Dict[str, Any]]:
        """Each failed attempt of this task, newest first, and whether a retry saved it."""
        self._known(dag_id, task_id)
        found = [
            a
            for a in self._attempts()
            if (a["dag_id"], a["task_id"]) == (dag_id, task_id) and not a["blocked"]
        ]
        return [
            {
                "run_id": a["run_id"],
                "map_index": a["map_index"] if a["map_index"] >= 0 else None,
                "try_number": a.get("try_number"),
                "started": _text(a["start_date"]),
                "duration_seconds": a["duration"],
                "final": a["final"],
                "recovered": not a["final"] and a["ended"] == "success",
            }
            for a in sorted(found, key=lambda a: a["start_date"] or a["run_started"], reverse=True)
        ]

    def detect_hotspots(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Tasks that fail, the ones that fail most runs and block most work first.

        ``recovered_runs`` failed and then passed on a retry: such a task is
        flaky, and hides it. ``failure_rate`` is over runs in which it ran.
        """
        finished = self._finished_runs()
        spots: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for a in self._attempts():
            if a["blocked"]:
                continue
            s = spots.setdefault(
                (a["dag_id"], a["task_id"]),
                {"failed": set(), "saved": set(), "n": 0, "lost": 0.0, "last": None, "once": set()},
            )
            s["n"] += 1
            s["lost"] += float(a["duration"] or 0)
            at = a["end_date"] or a["start_date"] or a["run_started"]
            s["last"] = max(filter(None, (s["last"], at)), default=None)
            if a["final"]:
                s["failed"].add(a["run_id"])
                if a["max_tries"] == 0:
                    s["once"].add(a["run_id"])
            elif a["ended"] == "success":
                s["saved"].add(a["run_id"])
        blocked: Dict[Tuple[str, str], int] = defaultdict(int)
        for (dag_id, _), run in self._failed_runs().items():
            for task_id, tasks in run["causes"].items():
                blocked[dag_id, task_id] += len(tasks)
        out = []
        for (dag_id, task_id), s in spots.items():
            runs = finished.get((dag_id, task_id), 0)
            out.append(
                {
                    "dag_id": dag_id,
                    "task_id": task_id,
                    "runs": runs,
                    "failed_runs": len(s["failed"]),
                    "failure_rate": round(len(s["failed"]) / runs, 3) if runs else None,
                    "recovered_runs": len(s["saved"] - s["failed"]),
                    "failed_attempts": s["n"],
                    "failed_without_retries": len(s["once"]),
                    "blocked_tasks": blocked[dag_id, task_id],
                    "seconds_lost": round(s["lost"], 1),
                    "last_failure": _text(s["last"]),
                }
            )
        out.sort(
            key=lambda h: (
                -h["failed_runs"],
                -h["blocked_tasks"],
                -h["recovered_runs"],
                h["dag_id"],
                h["task_id"],
            )
        )
        return out[:limit]

    def analyze_cascade_failures(self) -> List[Dict[str, Any]]:
        """Failures that kept other tasks from running, the widest first."""
        found: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for (dag_id, _), run in self._failed_runs().items():
            for task_id, blocked in run["causes"].items():
                if blocked:
                    c = found.setdefault((dag_id, task_id), {"runs": 0, "n": 0, "tasks": set()})
                    c["runs"] += 1
                    c["n"] += len(blocked)
                    c["tasks"].update(blocked)
        links = self._dag_links() if found else []
        out = []
        for (dag_id, task_id), c in found.items():
            stopped = {task_id, *c["tasks"]}
            out.append(
                {
                    "dag_id": dag_id,
                    "task_id": task_id,
                    "cascading_runs": c["runs"],
                    "blocked_total": c["n"],
                    "blocked_tasks": sorted(c["tasks"]),
                    # These wait for one of the stopped tasks, or for the whole DAG.
                    "dags_waiting": sorted(
                        {
                            str(k["to"])
                            for k in links
                            if k["from"] == dag_id and (k["task"] is None or k["task"] in stopped)
                        }
                    ),
                }
            )
        return sorted(out, key=lambda c: (-c["blocked_total"], c["dag_id"], c["task_id"]))

    # ---- dbt ----

    @property
    def manifest(self) -> Optional[Manifest]:
        if self._manifest is None and self.dbt_project:
            self._manifest = Manifest.load(self.dbt_project / "target" / "manifest.json")
        return self._manifest

    def _dbt_history(self) -> List[dbt_history.Invocation]:
        paths = list(self.dbt_results)
        latest = self.dbt_project / "target" / "run_results.json" if self.dbt_project else None
        if latest and latest.is_file():
            paths.append(latest)
        if not paths:
            raise ValueError(
                "No dbt results to read: give a dbt project that has run, or kept run_results files"
            )
        return [i for i in dbt_history.load_history(paths) if i.at >= self.since]

    def get_dbt_test_failures(self) -> List[Dict[str, Any]]:
        """Each dbt test that failed, errored or warned, newest first."""
        return dbt_history.test_failures(self._dbt_history(), self.manifest)

    def detect_flaky_tests(self) -> List[Dict[str, Any]]:
        """dbt tests that went from passing to failing and back. Needs kept results."""
        return dbt_history.flaky_tests(self._dbt_history(), self.manifest)

    def _dbt_work(self) -> List[Dict[str, Any]]:
        """Tasks that run dbt, with the nodes they select when there is a manifest."""
        from pyairflowtester.rules.pipeline import dbt_selectors

        out, manifest = [], self.manifest
        for dag_id in self._all_dags():
            for task_id, task in self._tasks(dag_id).items():
                commands = [s for s in _strings(task) if _VERB.search(s)]
                if not commands:
                    continue
                verbs = {m.group(1) for c in commands for m in _VERB.finditer(c)}
                nodes: Set[str] = set()
                for command in commands:
                    if manifest is None:
                        break
                    selectors = dbt_selectors(command)
                    if not selectors and "--selector" not in command:
                        nodes |= set(manifest.nodes)  # no selection is everything
                    for selector in selectors:
                        nodes |= manifest.select(selector)[0]
                kept = {n for n in nodes if n.split(".")[0] in _BUILT}
                out.append({"dag_id": dag_id, "task_id": task_id, "verbs": verbs, "nodes": kept})
        return out

    # ---- Reach ----

    def calculate_blast_radius(self, source: str, source_type: str = "dag") -> Dict[str, Any]:
        """What is downstream of a DAG, a task (``dag_id.task_id``) or a dbt ``model``.

        Follows task order, DAGs that trigger, wait for or consume from one
        another, and the dbt nodes tasks build. ``observed`` is what failures
        of the source really did in the period; the rest is what they could do.
        """
        if source_type not in ("dag", "task", "model"):
            raise ValueError("source_type must be dag, task or model")
        tasks: Set[Tuple[str, str]] = set()
        models: Set[str] = set()
        observed: Optional[Dict[str, Any]] = None
        start: Set[Tuple[str, str]] = set()
        if source_type == "dag":
            self._known(source)
            start = {(source, t) for t in self._tasks(source)}
            spots = [h for h in self.detect_hotspots() if h["dag_id"] == source]
            observed = {
                "failed_runs": len(self.analyze_dag_failures(source)),
                "blocked_tasks": sum(h["blocked_tasks"] for h in spots),
            }
        elif source_type == "task":
            dag_id, task_id = self._split_task(source)
            start = {(dag_id, task_id)}
            spots = [h for h in self.detect_hotspots() if (h["dag_id"], h["task_id"]) in start]
            observed = {
                "failed_runs": sum(h["failed_runs"] for h in spots),
                "blocked_tasks": sum(h["blocked_tasks"] for h in spots),
            }
        else:
            if not self.manifest:
                raise ValueError("A dbt project with target/manifest.json is needed for a model")
            models = {
                uid
                for uid, n in self.manifest.nodes.items()
                if source in (uid, n.get("name"), resource_id(uid, n))
                and uid.split(".")[0] in {*_BUILT, "source"}
            }
            if not models:
                raise UnknownResourceError(f"The dbt manifest has no node {source!r}")
        links, work, nodes = self._dag_links(), self._dbt_work(), self.manifest
        first_models = set(models)
        reached_dags = {source} if source_type == "dag" else set()
        todo = list(start)

        def spoil(changed: Set[str]) -> None:
            """These nodes and all below them are stale, and so is what reads them."""
            below = _reach(changed, nodes.children) if nodes else set()
            fresh = {n for n in changed | below if n.split(".")[0] in {*_BUILT, "exposure"}}
            fresh -= models
            models.update(fresh)
            todo.extend((w["dag_id"], w["task_id"]) for w in work if w["nodes"] & fresh)

        if models and nodes:
            spoil(_reach(models, nodes.children))
        while todo:
            dag_id, task_id = todo.pop()
            if (dag_id, task_id) in tasks:
                continue
            tasks.add((dag_id, task_id))
            todo += [(dag_id, t) for t in self._edges(dag_id).get(task_id, [])]
            for k in links:
                other = str(k["to"])
                if k["from"] == dag_id and k["task"] in (None, task_id):
                    if other not in reached_dags:
                        reached_dags.add(other)
                        todo += [(other, t) for t in self._tasks(other)]
            for w in work:
                if (w["dag_id"], w["task_id"]) == (dag_id, task_id) and w["verbs"] & DBT_BUILDS:
                    spoil(w["nodes"])
        tasks -= start
        models -= first_models
        return {
            "source": source,
            "source_type": source_type,
            "tasks": sorted(f"{d}.{t}" for d, t in tasks),
            "dags": sorted({d for d, _ in tasks} | (reached_dags - {source})),
            "dbt_nodes": sorted(resource_id(m, nodes.nodes.get(m)) for m in models if nodes),
            "observed": observed,
        }

    def _split_task(self, source: str) -> Tuple[str, str]:
        """Both DAG and task ids may contain dots, so try each place."""
        for dot in re.finditer(r"\.", source):
            dag_id, task_id = source[: dot.start()], source[dot.end() :]
            try:
                self._known(dag_id, task_id)
                return dag_id, task_id
            except UnknownResourceError:
                continue
        raise UnknownResourceError(f"This Airflow has no task {source!r} (give dag_id.task_id)")

    # ---- Static findings ----

    def correlate(
        self, violations: Iterable[Mapping[str, Any]], dags_dir: "Path | str"
    ) -> Dict[str, Any]:
        """Join ``Scanner.scan_dags`` findings with what those DAGs did.

        Findings on DAGs that fail come first. That a DAG has a finding and
        also fails does not prove one causes the other. ``unexplained`` lists
        the failing DAGs without any finding, ``never_ran`` the findings on
        DAGs with no run in the period.
        """
        from pyairflowtester.paif_report import dag_ids

        runs = {
            r["dag_id"]: r
            for r in self.db.rows(
                "SELECT dag_id, count(*) AS runs, "
                "sum(CASE WHEN state = 'failed' THEN 1 ELSE 0 END) AS failed FROM dag_run "
                "WHERE start_date >= :since AND state IN ('success', 'failed') GROUP BY dag_id",
                since=self.since,
            )
        }
        spots = self.detect_hotspots()
        in_file: Dict[str, List[str]] = {}
        # Which file each DAG is in, as Airflow knows it: ids built at run time
        # cannot be read from the source.
        stored: Dict[str, Set[str]] = defaultdict(set)
        for dag_id in self._all_dags():
            stored[str(self._dag(dag_id).get("fileloc") or "")].add(dag_id)
        findings, never, found_on = [], [], set()
        for v in violations:
            name = str(v.get("file") or v.get("affected_resource") or "")
            if name not in in_file:
                path = Path(dags_dir) / name
                declared = (
                    set(dag_ids(path.read_text(encoding="utf-8"))) if path.is_file() else set()
                )
                in_file[name] = sorted(
                    declared.union(
                        *(ids for at, ids in stored.items() if f"/{at}".endswith(f"/{name}"))
                    )
                )
            ids = in_file[name]
            found_on.update(ids)
            ran = [d for d in ids if d in runs]
            total = sum(runs[d]["runs"] for d in ran)
            failed = sum(int(runs[d]["failed"]) for d in ran)
            entry = {**v, "dag_ids": ids}
            if not ran:
                never.append(entry)
                continue
            entry["observed"] = {
                "runs": total,
                "failed_runs": failed,
                "failure_rate": round(failed / total, 3),
                "recovered_runs": sum(h["recovered_runs"] for h in spots if h["dag_id"] in ran),
                "failing_tasks": [
                    f"{h['dag_id']}.{h['task_id']}"
                    for h in spots
                    if h["dag_id"] in ran and h["failed_runs"]
                ],
            }
            findings.append(entry)
        findings.sort(
            key=lambda f: (
                -f["observed"]["failure_rate"] * SEVERITY_WEIGHTS.get(f.get("severity", ""), 0),
                -SEVERITY_WEIGHTS.get(f.get("severity", ""), 0),
                f["observed"]["runs"] * -1,
            )
        )
        return {
            "findings": findings,
            "never_ran": never,
            "unexplained": [
                {"dag_id": d, "runs": r["runs"], "failed_runs": int(r["failed"])}
                for d, r in sorted(runs.items())
                if r["failed"] and d not in found_on
            ],
        }


def _uri(link: Mapping[str, Any]) -> str:
    """The dataset or asset a dependency is about; Airflow 3 wraps it in JSON."""
    raw = str(link.get("dependency_id"))
    try:
        return str(json.loads(raw)["uri"])
    except (ValueError, KeyError, TypeError):
        return raw
