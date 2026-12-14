"""Data-pipeline rules for DAG code: idempotency, late runs, privacy, dbt wiring.

AFW016  Non-idempotent clock in task code     (idempotency, high)
AFW017  Dynamic start_date                    (orchestration, high)
AFW018  Catchup without max_active_runs       (orchestration, medium)
AFW019  Personal data written to task logs    (privacy, high)
AFW020  Personal data pushed to XCom          (privacy, medium)
AFW021  dbt selector matches no dbt node      (orchestration, high; needs --dbt)

These read Python source with ``ast`` and never import or execute it.
"""

from __future__ import annotations

import ast
import json
import re
import shlex
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

_CLOCK_CALLS = {
    ("datetime", "now"),
    ("datetime", "utcnow"),
    ("datetime", "today"),
    ("date", "today"),
    ("time", "time"),
    ("pendulum", "now"),
    ("pendulum", "today"),
    ("timezone", "utcnow"),
}
_LOG_METHODS = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}

# Fallback when PyPrivacyCore (the family's shared classifier) is missing.
_PII = re.compile(
    r"(^|_)(e_?mail|phone|mobile|msisdn|first_?name|last_?name|full_?name|surname|"
    r"ssn|passport|national_id|tax_id|address|street|postcode|zip_?code|"
    r"ip_?address|device_id|dob|birth_?date|date_of_birth|iban|card_?number|"
    r"health|diagnosis|religion|ethnicity)($|_)"
)


def looks_personal(name: str) -> bool:
    try:
        from pyprivacycore import classify_field  # type: ignore[import-not-found]
    except ImportError:
        return bool(_PII.search(name.lower()))
    return bool(classify_field(name).category != "unclassified")


def _parse(source: str) -> Optional[ast.Module]:
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return ""


def _names_in(node: ast.AST) -> Set[str]:
    """Variable, attribute and literal subscript names used in an expression."""
    names: Set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            names.add(sub.attr)
        elif (
            isinstance(sub, ast.Subscript)
            and isinstance(sub.slice, ast.Constant)
            and isinstance(sub.slice.value, str)
        ):
            names.add(sub.slice.value)
        elif isinstance(sub, ast.FormattedValue):
            names |= _names_in(sub.value)
    return names


def _violation(
    rule: "PipelineRule", file_name: str, message: str, remediation: str, line: int, **extra: Any
) -> Dict[str, Any]:
    out = {
        "rule_id": rule.id,
        "severity": rule.severity,
        "affected_resource": file_name,
        "message": message,
        "remediation": remediation,
        "line": line,
    }
    out.update(extra)
    return out


class PipelineRule:
    id = ""
    name = ""
    severity = "medium"
    category = "reliability"
    execution_mode = "static"

    def evaluate(self, source_code: str, file_name: str = "") -> List[Dict[str, Any]]:
        tree = _parse(source_code)
        return [] if tree is None else list(self.check(tree, file_name))

    def check(
        self, tree: ast.Module, file_name: str
    ) -> Iterable[Dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError


def _start_date_values(tree: ast.Module) -> Set[int]:
    """ids of expressions passed as start_date (keyword or default_args key)."""
    ids: Set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "start_date":
            ids |= {id(n) for n in ast.walk(node.value)}
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "start_date":
                    ids |= {id(n) for n in ast.walk(value)}
    return ids


def _clock_calls(tree: ast.Module) -> Iterable[ast.Call]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = _dotted(node.func.value).split(".")[-1]
            if (owner, node.func.attr) in _CLOCK_CALLS:
                yield node


class NonIdempotentClockRule(PipelineRule):
    id = "AFW016"
    name = "Non-idempotent Clock"
    severity = "high"
    category = "idempotency"

    def check(self, tree, file_name):
        start = _start_date_values(tree)
        for call in _clock_calls(tree):
            if id(call) in start:
                continue
            yield _violation(
                self,
                file_name,
                f"{_dotted(call.func)}() makes the task depend on when it runs: a retry or backfill "
                "processes a different slice of data",
                "Use the run's logical interval ({{ data_interval_start }}/{{ data_interval_end }}, "
                "or context['data_interval_start']) so reruns are idempotent and late data lands in "
                "the right window.",
                call.lineno,
            )


class DynamicStartDateRule(PipelineRule):
    id = "AFW017"
    name = "Dynamic start_date"
    severity = "high"
    category = "orchestration"

    def check(self, tree, file_name):
        start = _start_date_values(tree)
        for call in _clock_calls(tree):
            if id(call) in start:
                yield _violation(
                    self,
                    file_name,
                    f"start_date uses {_dotted(call.func)}(), so the schedule moves every time the DAG is parsed",
                    "Use a fixed date, e.g. pendulum.datetime(2026, 1, 1, tz='UTC').",
                    call.lineno,
                )


class CatchupWithoutLimitRule(PipelineRule):
    id = "AFW018"
    name = "Catchup Without max_active_runs"
    severity = "medium"
    category = "orchestration"

    def check(self, tree, file_name):
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            kwargs = {k.arg: k.value for k in node.keywords if k.arg}
            catchup = kwargs.get("catchup")
            if (
                isinstance(catchup, ast.Constant)
                and catchup.value is True
                and "max_active_runs" not in kwargs
            ):
                yield _violation(
                    self,
                    file_name,
                    "catchup=True with no max_active_runs: re-enabling or backfilling the DAG starts "
                    "every missed interval at once",
                    "Set max_active_runs (often 1 for incremental loads, so windows are applied in order).",
                    node.lineno,
                )


class PiiInLogsRule(PipelineRule):
    id = "AFW019"
    name = "Personal Data in Logs"
    severity = "high"
    category = "privacy"

    def check(self, tree, file_name):
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_log = (isinstance(func, ast.Name) and func.id == "print") or (
                isinstance(func, ast.Attribute)
                and func.attr in _LOG_METHODS
                and re.search(r"log", _dotted(func.value), re.IGNORECASE)
            )
            if not is_log:
                continue
            personal = sorted({n for arg in node.args for n in _names_in(arg) if looks_personal(n)})
            if personal:
                yield _violation(
                    self,
                    file_name,
                    f"Task logs include personal data ({', '.join(personal)}); Airflow keeps task logs "
                    "outside your data retention and erasure processes",
                    "Log counts or hashed ids instead of values.",
                    node.lineno,
                    personal_fields=personal,
                )


class PiiInXComRule(PipelineRule):
    id = "AFW020"
    name = "Personal Data in XCom"
    severity = "medium"
    category = "privacy"

    def check(self, tree, file_name):
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "xcom_push"
            ):
                continue
            names: Set[str] = set()
            for kw in node.keywords:
                names |= _names_in(kw.value)
                if (
                    kw.arg == "key"
                    and isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, str)
                ):
                    names.add(kw.value.value)
            for arg in node.args:
                names |= _names_in(arg)
            personal = sorted(n for n in names if looks_personal(n))
            if personal:
                yield _violation(
                    self,
                    file_name,
                    f"XCom carries personal data ({', '.join(personal)}); XCom values sit in the "
                    "metadata database until cleared",
                    "Pass a reference (table, partition, object key) through XCom, not the values.",
                    node.lineno,
                    personal_fields=personal,
                )


_DBT_SELECT = re.compile(r"\bdbt\s+(?:run|build|test|seed|snapshot)\b(?P<rest>[^\"'\n]*)")


def dbt_selectors(command: str) -> List[str]:
    match = _DBT_SELECT.search(command)
    if not match:
        return []
    try:
        tokens = shlex.split(match.group("rest"))
    except ValueError:
        tokens = match.group("rest").split()
    out: List[str] = []
    take = False
    for token in tokens:
        if token in ("-s", "--select", "-m", "--models"):
            take = True
            continue
        if token.startswith("-"):
            take = False
            continue
        if take:
            out.append(token)
    return out


class DbtSelectorRule(PipelineRule):
    """A DAG task that runs dbt must select nodes that exist in the manifest."""

    id = "AFW021"
    name = "dbt Selector Matches Nothing"
    severity = "high"
    category = "orchestration"

    def __init__(self, manifest_path: Optional[Path] = None) -> None:
        self.names: Set[str] = set()
        self.tags: Set[str] = set()
        self.paths: List[str] = []
        if manifest_path and manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for node in list((manifest.get("nodes") or {}).values()):
                self.names.add(node.get("name", ""))
                self.tags.update(node.get("tags") or [])
                self.paths.append(node.get("original_file_path") or "")
            for src in (manifest.get("sources") or {}).values():
                self.names.add(f"{src.get('source_name')}.{src.get('name')}")

    def _matches(self, selector: str) -> bool:
        if any(ch in selector for ch in "*?[@"):
            return True  # graph/wildcard selectors: not resolvable statically
        for part in selector.split(","):
            part = part.strip("+").strip()
            if ":" in part:
                method, _, value = part.partition(":")
                value = value.strip("+")
                if method == "tag" and value in self.tags:
                    continue
                if method == "path" and any(p.startswith(value.rstrip("/")) for p in self.paths):
                    continue
                if method in ("source",) and any(n.startswith(value) for n in self.names):
                    continue
                if method in ("tag", "path", "source"):
                    return False
                continue  # other methods (config:, state:, ...) are not checked
            if part not in self.names and not any(
                p.startswith(part.rstrip("/")) for p in self.paths
            ):
                return False
        return True

    def check(self, tree, file_name):
        if not self.names:
            return
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and "dbt " in node.value
            ):
                for selector in dbt_selectors(node.value):
                    if not self._matches(selector):
                        yield _violation(
                            self,
                            file_name,
                            f"dbt selector '{selector}' matches no model, tag, path or source in the manifest: "
                            "the task succeeds while building nothing",
                            "Fix the selector, or regenerate manifest.json if the model was renamed.",
                            node.lineno,
                            selector=selector,
                        )


def pipeline_rules(manifest_path: Optional[Path] = None) -> List[PipelineRule]:
    return [
        NonIdempotentClockRule(),
        DynamicStartDateRule(),
        CatchupWithoutLimitRule(),
        PiiInLogsRule(),
        PiiInXComRule(),
        DbtSelectorRule(manifest_path),
    ]


RULE_CATALOG = [
    {
        "id": r.id,
        "name": r.name,
        "severity": r.severity,
        "category": r.category,
        "execution_mode": "static",
    }
    for r in pipeline_rules()
]
