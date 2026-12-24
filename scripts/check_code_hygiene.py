#!/usr/bin/env python3
"""Static code hygiene gate for src/oa_knowledge (syntax, routes, NameErrors, silent excepts)."""

from __future__ import annotations

import ast
import builtins
import sys
from pathlib import Path
from typing import NamedTuple


class HygieneFinding(NamedTuple):
    path: str
    rule: str
    detail: str
    line: int | None = None


_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


def _bound_names_in_target(target: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.update(_bound_names_in_target(elt))
    elif isinstance(target, ast.Starred):
        names.update(_bound_names_in_target(target.value))
    return names


def _bound_names_in_node(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, (ast.Import, ast.ImportFrom)):
            for alias in sub.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
            names.add(sub.id)
        elif isinstance(sub, ast.ExceptHandler) and sub.name:
            names.add(sub.name)
        elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(sub.name)
        elif isinstance(sub, ast.Global):
            names.update(sub.names)
        elif isinstance(sub, ast.Nonlocal):
            names.update(sub.names)
    return names


def _function_param_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    args = fn.args
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        names.add(arg.arg)
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return names


def _undefined_names_in_function(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    enclosing_names: set[str],
) -> set[str]:
    local_scope = set(enclosing_names) | _function_param_names(fn) | _bound_names_in_node(fn)
    undefined: set[str] = set()

    def visit(node: ast.AST, scope: set[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node is not fn:
            nested_scope = scope | _function_param_names(node) | _bound_names_in_node(node)
            for stmt in node.body:
                visit(stmt, nested_scope)
            return
        if isinstance(node, ast.Lambda):
            lambda_scope = scope | {
                arg.arg
                for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            }
            if node.args.vararg:
                lambda_scope.add(node.args.vararg.arg)
            if node.args.kwarg:
                lambda_scope.add(node.args.kwarg.arg)
            visit(node.body, lambda_scope)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            comp_scope = set(scope)
            for gen in node.generators:
                visit(gen.iter, comp_scope)
                comp_scope.update(_bound_names_in_target(gen.target))
                for cond in gen.ifs:
                    visit(cond, comp_scope)
            visit(node.elt, comp_scope)
            return
        if isinstance(node, ast.DictComp):
            comp_scope = set(scope)
            for gen in node.generators:
                visit(gen.iter, comp_scope)
                comp_scope.update(_bound_names_in_target(gen.target))
                for cond in gen.ifs:
                    visit(cond, comp_scope)
            visit(node.key, comp_scope)
            visit(node.value, comp_scope)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in scope:
                undefined.add(node.id)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    for stmt in fn.body:
        visit(stmt, local_scope)
    return undefined


def _route_decorators(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[str, str]]:
    routes: list[tuple[str, str]] = []
    for dec in node.decorator_list:
        if (
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.func.attr.lower() in _HTTP_METHODS
            and dec.args
            and isinstance(dec.args[0], ast.Constant)
            and isinstance(dec.args[0].value, str)
        ):
            routes.append((dec.func.attr.upper(), dec.args[0].value))
    return routes


def _scan_web_routes(
    tree: ast.Module,
    rel_path: str,
    seen_routes: dict[tuple[str, str], str],
    findings: list[HygieneFinding],
) -> None:
    module_names = set(dir(builtins)) | _bound_names_in_node(tree)

    def check_container(
        stmts: list[ast.stmt],
        enclosing_scope: set[str],
    ) -> None:
        container_scope = set(enclosing_scope)
        for stmt in stmts:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                for alias in stmt.names:
                    container_scope.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                container_scope.add(stmt.name)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    container_scope.update(_bound_names_in_target(target))
            elif isinstance(stmt, ast.AnnAssign) and stmt.target:
                container_scope.update(_bound_names_in_target(stmt.target))

        for stmt in stmts:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            routes = _route_decorators(stmt)
            if routes:
                for method, route_path in routes:
                    key = (method, route_path)
                    prev = seen_routes.get(key)
                    if prev is not None:
                        findings.append(
                            HygieneFinding(
                                rel_path,
                                "duplicate_web_route",
                                f"{method} {route_path} already registered at {prev}",
                                stmt.lineno,
                            )
                        )
                    else:
                        seen_routes[key] = f"{rel_path}:{stmt.lineno}"
                undef = _undefined_names_in_function(stmt, container_scope)
                if undef:
                    findings.append(
                        HygieneFinding(
                            rel_path,
                            "undefined_route_symbol",
                            f"{stmt.name} references undefined symbol(s): {', '.join(sorted(undef))}",
                            stmt.lineno,
                        )
                    )
            else:
                # Recurse into router builder functions such as create_web_app / build_router.
                nested_scope = container_scope | _function_param_names(stmt)
                check_container(stmt.body, nested_scope)

    check_container(tree.body, module_names)


def scan_source_tree(src_root: Path, *, repo_root: Path | None = None) -> list[HygieneFinding]:
    """Inspect all Python files under ``src_root`` for hygiene regressions."""
    findings: list[HygieneFinding] = []
    base = repo_root or src_root
    seen_routes: dict[tuple[str, str], str] = {}

    for path in sorted(src_root.rglob("*.py")):
        try:
            rel = path.resolve().relative_to(base.resolve()).as_posix()
        except ValueError:
            rel = path.name
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            findings.append(HygieneFinding(rel, "unreadable_file", str(exc)))
            continue
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            findings.append(HygieneFinding(rel, "syntax_error", exc.msg, exc.lineno))
            continue

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ExceptHandler)
                and isinstance(node.type, ast.Name)
                and node.type.id == "Exception"
                and len(node.body) == 1
                and isinstance(node.body[0], ast.Pass)
            ):
                findings.append(
                    HygieneFinding(
                        rel,
                        "silent_broad_except",
                        "except Exception: pass hides failures; log or narrow exception type",
                        node.lineno,
                    )
                )

        if "web/" in rel or rel.startswith("web/"):
            _scan_web_routes(tree, rel, seen_routes, findings)

    return findings


def format_finding(finding: HygieneFinding) -> str:
    location = f"{finding.path}:{finding.line}" if finding.line is not None else finding.path
    return f"{location}: [{finding.rule}] {finding.detail}"


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    src_root = root / "src" / "oa_knowledge"
    findings = scan_source_tree(src_root, repo_root=root)
    for finding in findings:
        print(format_finding(finding))
    if findings:
        print(f"Code hygiene check failed with {len(findings)} finding(s).")
        return 1
    print("Code hygiene check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
