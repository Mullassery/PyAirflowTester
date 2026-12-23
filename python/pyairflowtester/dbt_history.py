"""dbt test history from ``run_results.json`` files.

dbt overwrites ``target/run_results.json`` on every invocation, so a history
exists only where those files are kept, for example by a CI job that copies
each one aside. This module reads as many as it is given.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from pyairflowtester.airflow_db import when
from pyairflowtester.dbt_wiring import Manifest, resource_id

FAILED = {"fail", "error"}
PASSED = {"pass", "warn"}


@dataclass
class Invocation:
    """One dbt command and what became of each test in it."""

    id: str
    at: datetime
    path: str
    tests: Dict[str, Mapping[str, Any]] = field(default_factory=dict)


def load_history(paths: Iterable[Path]) -> List[Invocation]:
    """Invocations found in these files and folders, oldest first, each once."""
    files: List[Path] = []
    for path in map(Path, paths):
        if path.is_dir():
            files += sorted(p for p in path.rglob("*.json") if "run_results" in p.name)
        elif path.is_file():
            files.append(path)
        else:
            raise ValueError(f"{path}: no such file or folder")
    found: Dict[str, Invocation] = {}
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            meta = data["metadata"]
            invocation = Invocation(
                id=str(meta.get("invocation_id") or path),
                at=when(meta["generated_at"]) or datetime.now(timezone.utc),
                path=str(path),
                tests={
                    r["unique_id"]: r
                    for r in data["results"]
                    if r["unique_id"].startswith(("test.", "unit_test."))
                },
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"{path}: not a readable dbt run_results file ({exc})") from exc
        found[invocation.id] = invocation
    return sorted(found.values(), key=lambda i: i.at)


def _names(uid: str, manifest: Optional[Manifest]) -> Dict[str, Any]:
    node = manifest.nodes.get(uid) if manifest else None
    # test.<project>.<name>.<hash>; one written as SQL has no hash.
    entry: Dict[str, Any] = {
        "unique_id": uid,
        "test": (node or {}).get("name") or uid.split(".", 2)[-1].rsplit(".", 1)[0],
    }
    if manifest and node:
        entry["checks"] = sorted(
            resource_id(p, manifest.nodes.get(p)) for p in manifest.parents.get(uid, [])
        )
    return entry


def test_failures(
    history: Iterable[Invocation], manifest: Optional[Manifest] = None
) -> List[Dict[str, Any]]:
    """Each time a test did not pass, newest first. Warnings are included as such."""
    out = []
    for invocation in history:
        for uid, result in invocation.tests.items():
            status = result.get("status")
            if status in FAILED or status == "warn":
                out.append(
                    {
                        **_names(uid, manifest),
                        "status": status,
                        "failures": result.get("failures"),
                        "message": result.get("message"),
                        "at": invocation.at.isoformat(),
                        "invocation_id": invocation.id,
                    }
                )
    return sorted(out, key=lambda f: f["at"], reverse=True)


def flaky_tests(
    history: Iterable[Invocation], manifest: Optional[Manifest] = None, min_flips: int = 2
) -> List[Dict[str, Any]]:
    """Tests whose result keeps changing.

    A flip is a pass followed by a failure, or the reverse. One flip is a test
    that broke or was fixed; two or more came back on their own. That points at
    the test or at late data, but cannot tell them apart: only the results are
    known here, not what the data was.
    """
    results: Dict[str, List[bool]] = {}
    for invocation in history:
        for uid, result in invocation.tests.items():
            status = result.get("status")
            if status in FAILED or status in PASSED:  # skipped says nothing
                results.setdefault(uid, []).append(status in PASSED)
    out = []
    for uid, passed in results.items():
        flips = sum(a != b for a, b in zip(passed, passed[1:]))
        if flips >= min_flips:
            out.append(
                {
                    **_names(uid, manifest),
                    "runs": len(passed),
                    "failed_runs": passed.count(False),
                    "flips": flips,
                    "flip_rate": round(flips / (len(passed) - 1), 3),
                    "failing_now": not passed[-1],
                }
            )
    return sorted(out, key=lambda t: (-t["flip_rate"], -t["runs"], t["unique_id"]))
