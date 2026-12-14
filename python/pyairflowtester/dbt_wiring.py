"""Which dbt nodes each Airflow task builds.

A task such as ``BashOperator(task_id="dbt", bash_command="dbt run --select
stg_orders+")`` builds dbt models chosen by a selector. This module finds those
tasks in DAG files and resolves their selectors against ``manifest.json``, so
the scan report can say "this task builds these models". Dependency graphs
(PyBlastRadius) use it to connect a DAG task to the models downstream of it.

Selector support follows dbt's node selection syntax: model names,
``tag:``, ``path:``, ``source:``, ``fqn:``, ``resource_type:``, shell-style
wildcards, ``+`` before/after (with an optional depth such as ``2+``), ``@``,
and comma intersection. Methods that need state or config (``state:``,
``config:``, ``result:``, ...) cannot be resolved from a manifest alone; the
task is then reported with ``unresolved`` instead of a guess.

``verbs`` says what a task does with its ``nodes``: ``run``, ``build``,
``seed`` and ``snapshot`` create them; ``test`` only reads them.

Ids match the family's PAIF ids: ``dbt.model:<name>``,
``dbt.source:<source>.<table>``, ``dbt.<kind>:<name>``.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from pyairflowtester.rules.pipeline import dbt_selectors

_RESOLVABLE = {"tag", "path", "source", "fqn", "resource_type"}
_BUILT = {"model", "seed", "snapshot"}
_VERB = re.compile(r"\bdbt\s+(run|build|test|seed|snapshot)\b")
_DEPTH = re.compile(r"^(\d*)\+")
_DEPTH_AFTER = re.compile(r"\+(\d*)$")


def resource_id(unique_id: str, node: Optional[Mapping[str, Any]] = None) -> str:
    """PAIF id of a dbt node, the same as PyDBTGuard's."""
    parts = unique_id.split(".")
    kind = parts[0]
    if kind == "source":
        return "dbt.source:" + ".".join(parts[-2:])
    name = (node or {}).get("name") or parts[-1]
    return f"dbt.{kind}:{name}"


class Manifest:
    """The parts of ``manifest.json`` selection needs."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        self.nodes: Dict[str, Mapping[str, Any]] = {}
        for section in ("nodes", "sources", "exposures", "metrics", "semantic_models"):
            for uid, node in (data.get(section) or {}).items():
                self.nodes[uid] = node
        self.children: Dict[str, List[str]] = dict(data.get("child_map") or {})
        self.parents: Dict[str, List[str]] = dict(data.get("parent_map") or {})
        if not self.children:
            for child, parents in self.parents.items():
                for parent in parents:
                    self.children.setdefault(parent, []).append(child)
        if not self.parents:
            for parent, children in self.children.items():
                for child in children:
                    self.parents.setdefault(child, []).append(parent)

    @classmethod
    def load(cls, path: Path) -> "Manifest":
        try:
            return cls(json.loads(Path(path).read_text(encoding="utf-8")))
        except FileNotFoundError as exc:
            raise ValueError(f"{path}: no such manifest; run 'dbt parse' or 'dbt compile'") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"{path}: not a readable dbt manifest ({exc})") from exc

    # -- base selection --------------------------------------------------

    def _base(self, part: str) -> Optional[Set[str]]:
        """Nodes one selector part names, or None when it cannot be resolved."""
        if ":" in part:
            method, _, value = part.partition(":")
            if method not in _RESOLVABLE:
                return None
            return {
                uid for uid, node in self.nodes.items() if self._method(method, value, uid, node)
            }
        out = set()
        for uid, node in self.nodes.items():
            name = node.get("name") or ""
            path = node.get("original_file_path") or node.get("path") or ""
            if node.get("resource_type") == "source":
                continue  # sources are selected with source:, not by bare name
            if node.get("resource_type") == "test" and part != name:
                continue  # a bare name selects tests only by their own name
            if (
                fnmatch.fnmatchcase(name, part)
                or path == part
                or path.startswith(part.rstrip("/") + "/")
            ):
                out.add(uid)
            elif "." in part and fnmatch.fnmatchcase(".".join(node.get("fqn") or []), part):
                out.add(uid)
        return out

    @staticmethod
    def _method(method: str, value: str, uid: str, node: Mapping[str, Any]) -> bool:
        if method == "tag":
            return any(fnmatch.fnmatchcase(t, value) for t in node.get("tags") or [])
        if method == "path":
            path = node.get("original_file_path") or node.get("path") or ""
            return (
                fnmatch.fnmatchcase(path, value)
                or path.startswith(value.rstrip("/") + "/")
                or path == value
            )
        if method == "source":
            if node.get("resource_type") != "source":
                return False
            full = f"{node.get('source_name')}.{node.get('name')}"
            return fnmatch.fnmatchcase(full, value) or fnmatch.fnmatchcase(
                str(node.get("source_name")), value
            )
        if method == "fqn":
            return fnmatch.fnmatchcase(".".join(node.get("fqn") or []), value)
        if method == "resource_type":
            return node.get("resource_type") == value
        return False

    def _walk(
        self, start: Iterable[str], edges: Mapping[str, List[str]], depth: Optional[int]
    ) -> Set[str]:
        seen: Set[str] = set()
        frontier = list(start)
        level = 0
        while frontier and (depth is None or level < depth):
            nxt = []
            for uid in frontier:
                for other in edges.get(uid, []):
                    if other not in seen:
                        seen.add(other)
                        nxt.append(other)
            frontier = nxt
            level += 1
        return seen

    # -- full selection --------------------------------------------------

    def select_part(self, part: str) -> Optional[Set[str]]:
        at = part.startswith("@")
        if at:
            part = part[1:]
        before = _DEPTH.match(part)
        after = _DEPTH_AFTER.search(part)
        core = part[before.end() if before else 0 : after.start() if after else len(part)]
        base = self._base(core)
        if base is None:
            return None
        selected = set(base)
        if before:
            selected |= self._walk(
                base, self.parents, int(before.group(1)) if before.group(1) else None
            )
        if after or at:
            depth = int(after.group(1)) if after and after.group(1) else None
            down = self._walk(base, self.children, None if at else depth)
            selected |= down
            if at:
                selected |= self._walk(base | down, self.parents, None)
        return selected

    def select(self, selector: str) -> Tuple[Set[str], bool]:
        """Nodes a selector picks, and whether every part could be resolved."""
        result: Optional[Set[str]] = None
        resolved = True
        for part in selector.split(","):
            part = part.strip()
            if not part:
                continue
            picked = self.select_part(part)
            if picked is None:
                resolved = False
                continue
            result = picked if result is None else result & picked
        return (result or set()), resolved


# -- finding dbt tasks in DAG files -------------------------------------------


def _const(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):  # f-string: keep the literal parts
        return "".join(
            v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
    return None


def _dag_id_of(call: ast.Call) -> Optional[str]:
    func = call.func
    name = (
        func.id
        if isinstance(func, ast.Name)
        else func.attr
        if isinstance(func, ast.Attribute)
        else ""
    )
    if name != "DAG":
        return None
    for kw in call.keywords:
        if kw.arg == "dag_id":
            return _const(kw.value)
    return _const(call.args[0]) if call.args else None


class _Finder(ast.NodeVisitor):
    def __init__(self) -> None:
        self.stack: List[str] = []
        self.dag_vars: Dict[str, str] = {}
        self.tasks: List[Dict[str, Any]] = []

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Call):
            dag_id = _dag_id_of(node.value)
            if dag_id:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.dag_vars[target.id] = dag_id
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        pushed = 0
        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                dag_id = _dag_id_of(item.context_expr)
                if dag_id:
                    self.stack.append(dag_id)
                    pushed += 1
        self.generic_visit(node)
        for _ in range(pushed):
            self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        is_dag = any(
            (isinstance(d, ast.Name) and d.id == "dag")
            or (isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id == "dag")
            or (isinstance(d, ast.Attribute) and d.attr == "dag")
            for d in node.decorator_list
        )
        if is_dag:
            self.stack.append(node.name)
        self.generic_visit(node)
        if is_dag:
            self.stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        task_id = None
        dag_kw = None
        commands: List[str] = []
        for kw in node.keywords:
            if kw.arg == "task_id":
                task_id = _const(kw.value)
            elif kw.arg == "dag" and isinstance(kw.value, ast.Name):
                dag_kw = self.dag_vars.get(kw.value.id)
            else:
                text = _const(kw.value)
                if text and "dbt " in text:
                    commands.append(text)
        for arg in node.args:
            text = _const(arg)
            if text and "dbt " in text:
                commands.append(text)
        if task_id and commands:
            self.tasks.append(
                {
                    "dag_id": dag_kw or (self.stack[-1] if self.stack else None),
                    "task_id": task_id,
                    "line": node.lineno,
                    "commands": commands,
                }
            )
        self.generic_visit(node)


def dbt_tasks(
    dags_dir: Path, manifest: Optional[Manifest]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Every task that runs dbt, with the nodes it builds.

    Returns ``(tasks, errors)``; a DAG file that cannot be parsed is an error
    entry, not a silent skip.
    """
    tasks: List[Dict[str, Any]] = []
    errors: List[str] = []
    for path in sorted(Path(dags_dir).rglob("*.py")):
        rel = str(path.relative_to(dags_dir))
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{rel}: {exc}")
            continue
        if "dbt " not in source:
            continue
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            errors.append(f"{rel}: line {exc.lineno}: {exc.msg}")
            continue
        finder = _Finder()
        finder.visit(tree)
        file_dags = list(dict.fromkeys(finder.dag_vars.values()))
        for task in finder.tasks:
            if task["dag_id"] is None and len(file_dags) == 1:
                task["dag_id"] = file_dags[0]
            commands = task.pop("commands")
            selectors = [s for cmd in commands for s in dbt_selectors(cmd)]
            verbs = sorted({m.group(1) for cmd in commands for m in _VERB.finditer(cmd)})
            entry: Dict[str, Any] = {"file": rel, **task, "verbs": verbs, "selectors": selectors}
            if manifest is not None:
                picked: Set[str] = set()
                unresolved = []
                for selector in selectors:
                    nodes, ok = manifest.select(selector)
                    picked |= nodes
                    if not ok:
                        unresolved.append(selector)
                # Models, seeds and snapshots: what a run/build creates and
                # a test task checks. Sources and exposures are not built.
                entry["nodes"] = sorted(
                    resource_id(uid, manifest.nodes.get(uid))
                    for uid in picked
                    if (manifest.nodes.get(uid) or {}).get("resource_type", uid.split(".")[0])
                    in _BUILT
                )
                if unresolved:
                    entry["unresolved"] = unresolved
            tasks.append(entry)
    return tasks, errors
