"""Turn `pyairflowtester scan` results into one PAIF document.

PyAirflowTester owns *Airflow DAG and configuration checks* in the Data
Pipeline Reliability & Quality family. Every DAG and config finding is
exported; nothing is filtered by ``--severity`` (that only shortens the
console view), so a team report sees all of it.

The three dbt rules (DBT001-DBT003) are not exported: dbt project analysis is
owned by PyDBTGuard (``pydbtguard check``), and exporting both would report
the same gap twice.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from pyairflowtester import __version__
from pyairflowtester._paif import PaifDocument
from pyairflowtester.dag_parser import dag_files

TOOL = "PyAirflowTester"
DEPRECATED_RULES = {"DBT001", "DBT002", "DBT003"}

_CATEGORY = {
    "reliability": "orchestration",
    "performance": "performance",
    "maintainability": "configuration",
    "security": "security",
    "compliance": "retention",
    "idempotency": "idempotency",
    "orchestration": "orchestration",
    "privacy": "privacy",
}
_DAG_ID = re.compile(r"""(?:dag_id\s*=\s*|DAG\(\s*)["']([^"']+)["']""")
_DAG_DECORATOR = re.compile(r"@dag\b[^\n]*\n\s*def\s+([A-Za-z_][A-Za-z0-9_]*)")


def dag_ids(source: str) -> List[str]:
    found = _DAG_ID.findall(source) or _DAG_DECORATOR.findall(source)
    return list(dict.fromkeys(found))


def _categories() -> Dict[str, str]:
    from pyairflowtester.rules import get_all_rules

    return {r["id"]: r["category"] for r in get_all_rules()}


def build_document(
    violations: Iterable[Mapping[str, Any]],
    *,
    dags_dir: Optional[Path] = None,
    config_path: Optional[Path] = None,
    dbt_dir: Optional[Path] = None,
    command: Iterable[str] = (),
) -> PaifDocument:
    from pyairflowtester._paif import scope_from

    inputs: List[str] = []
    if dags_dir:
        inputs += [str(p) for p in dag_files(dags_dir)]
    if config_path:
        inputs.append(str(config_path))
    manifest = dbt_dir / "target" / "manifest.json" if dbt_dir else None
    if manifest and manifest.exists():
        inputs.append(str(manifest))
    doc = PaifDocument(
        TOOL,
        __version__,
        rule_set_version=__version__,
        command=list(command),
        inputs=inputs,
        # One report per DAG folder (or config file): the family inbox keeps
        # the latest per tool, command and scope.
        scope=scope_from(
            mode="batch",
            key="airflow.dags:" + str((dags_dir or config_path or Path(".")).resolve()),
        ),
    )
    categories = _categories()
    ids_by_file: Dict[str, List[str]] = {}
    config_names = {config_path.name} if config_path else set()
    for v in violations:
        rule = str(v.get("rule_id", "UNKNOWN"))
        if rule in DEPRECATED_RULES:
            continue
        target = str(v.get("file") or v.get("affected_resource") or "")
        path: Optional[str] = None
        if rule.startswith("CFG") or target in config_names:
            rid = "airflow.config:" + (
                config_path.name if config_path else (target or "airflow.cfg")
            )
            path = str(config_path) if config_path else None
        else:
            file_path = (dags_dir / target) if dags_dir and target else None
            if target not in ids_by_file:
                try:
                    ids_by_file[target] = (
                        dag_ids(file_path.read_text(encoding="utf-8")) if file_path else []
                    )
                except OSError:
                    ids_by_file[target] = []
            ids = ids_by_file[target]
            name = ids[0] if len(ids) == 1 else Path(target).stem or "unknown"
            rid = "airflow.dag:" + name
            path = str(file_path) if file_path else target or None
        category = _CATEGORY.get(categories.get(rule, ""), "orchestration")
        evidence = {k: v[k] for k in ("selector", "personal_fields", "line") if k in v}
        if rid.startswith("airflow.dag:") and len(ids_by_file.get(target, [])) > 1:
            evidence["dag_ids_in_file"] = ids_by_file[target]
        privacy = None
        if category == "privacy":
            privacy = {"personal_data": True, "categories": []}
        severity = str(v.get("severity", "medium"))
        doc.add(
            "AIRFLOW." + rule,
            severity if severity in ("critical", "high", "medium", "low", "info") else "medium",
            category,
            rid,
            str(v.get("message") or rule),
            evidence=evidence,
            recommendation=v.get("remediation"),
            privacy=privacy,
            # The message names what is wrong (a call, a selector, a field),
            # so it keeps findings of one rule in one DAG apart, and stays
            # stable when code moves to another line.
            discriminator=str(v.get("message") or ""),
            path=path,
            line=v.get("line") if isinstance(v.get("line"), int) else None,
        )
    return doc
