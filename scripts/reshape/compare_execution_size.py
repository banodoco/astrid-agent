"""Prevent execution host and package size regressions against a Git revision."""
from __future__ import annotations

import argparse
import ast
import io
import os
import subprocess
import tokenize
from bisect import bisect_right
from collections import Counter
from itertools import islice
from pathlib import Path
from textwrap import dedent
from typing import TypedDict

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "astrid/core/execution/"
HOST = PACKAGE + "generic_host.py"


class _HostGrowthAllowance(TypedDict):
    name: str
    function: str
    lines: int
    reason: str
    before: str
    after: str


# Exact, one-time call-site growth approved for RS1 custody. These entries do
# not provide a reusable line budget: only these executable snippets in these
# scopes are removed from the comparison, and only when absent from the base.
# Long-term host decomposition: https://github.com/banodoco/astrid-dev/issues/2324
_RS1_RULING = "https://github.com/banodoco/astrid-dev/issues/2030#issuecomment-7266738378"
HOST_GROWTH_ALLOWANCES: tuple[_HostGrowthAllowance, ...] = (
    {
        "name": "RS1 retain admitted build context", "function": "GenericPackHost._run_task_impl",
        "lines": 4, "reason": _RS1_RULING + "; astrid-dev#2324",
        "before": "            _assert_fixed_request_scope(record, task_data)\n",
        "after": (
            "            _assert_fixed_request_scope(record, task_data)\n"
            "            from . import build_commitment as _build_commitment\n"
            "            build_context = _build_commitment.retain_context(\n"
            "                _admitted_task_spec(task_data).get(\"authority_context\", {}) if \"spec\" in task_data else {},\n"
            "                task_id=task_id, attempt_id=attempt_id)\n"
        ),
    },
    {
        "name": "RS1 terminal evidence comparison",
        "function": "GenericPackHost._run_task_impl.collect_terminal_evidence",
        "lines": 4, "reason": _RS1_RULING + "; astrid-dev#2324",
        "before": (
            "                typed = self._typed_outputs(record, harvested, root,\n"
            "                    output_root=Path(output_root) if record.id == \"rendering.render\" else None)\n"
        ),
        "after": (
            "                typed = self._typed_outputs(record, harvested, root,\n"
            "                    output_root=Path(output_root) if record.id == \"rendering.render\" else None,\n"
            "                    **({\"generation_intent\": _task_generation_intent(task_data),\n"
            "                        \"unselected_generation_port\": _named_raw_publication_port(task_data)}\n"
            "                       if build_context is not None else {}))\n"
            "                typed = _build_commitment._verify_build_outputs(build_context, typed, terminal=True)\n"
        ),
    },
    {
        "name": "RS1 deliver retained execution context", "function": "GenericPackHost._run_task_impl",
        "lines": 1, "reason": _RS1_RULING + "; astrid-dev#2324",
        "before": "            immutable_input_baseline = {}\n",
        "after": (
            "            inputs = _build_commitment._prepare_build_execution(build_context, inputs)\n"
            "            immutable_input_baseline = {}\n"
        ),
    },
    {
        "name": "RS1 settlement output comparison", "function": "GenericPackHost._run_task_impl",
        "lines": 1, "reason": _RS1_RULING + "; astrid-dev#2324",
        "before": "            _bind_named_parent_output(task_data, typed_outputs)\n",
        "after": (
            "            _bind_named_parent_output(task_data, typed_outputs)\n"
            "            _build_commitment._verify_build_outputs(build_context, typed_outputs)\n"
        ),
    },
)


def _functions(source: str, *, nodes: dict | None = None) -> tuple[dict[str, list[int]], Counter[str]]:
    tree = ast.parse(source)
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    lines = source.splitlines()
    token_lines = [token.start[0] for token in tokens]

    def span(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
        start = node.lineno
        if node.decorator_list:
            # The expression of a parenthesized decorator can begin after its @.
            first = node.decorator_list[0].lineno
            start = max(
                token.start[0] for token in tokens
                if token.type == tokenize.OP and token.string == "@"
                and token.start[1] == node.col_offset and token.start[0] <= first
            )
        end = node.end_lineno
        indent = len(lines[node.lineno - 1][:node.col_offset].expandtabs(8))
        for token in islice(tokens, bisect_right(token_lines, end), None):
            if token.type == tokenize.COMMENT:
                comment_indent = len(token.line[:token.start[1]].expandtabs(8))
                if comment_indent <= indent:
                    break
                end = token.start[0]
            elif token.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
                break
        return end - start + 1
    functions: dict[str, list[int]] = {}
    methods: Counter[str] = Counter()

    class ClassBindings(ast.NodeVisitor):
        """Count class-level definitions and bindings, including in control flow."""

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            methods[node.name] += 1

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            # Nested classes have their own namespace.
            pass

        def _target(self, node: ast.AST) -> None:
            if isinstance(node, ast.Name):
                methods[node.id] += 1
            elif isinstance(node, (ast.Tuple, ast.List)):
                for item in node.elts:
                    self._target(item)

        def visit_Assign(self, node: ast.Assign) -> None:
            for target in node.targets:
                self._target(target)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            if node.value is not None:
                self._target(node.target)

        def visit_AugAssign(self, node: ast.AugAssign) -> None:
            self._target(node.target)

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = []

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            if not self.scope and node.name == "GenericPackHost":
                bindings = ClassBindings()
                for statement in node.body:
                    bindings.visit(statement)
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            name = ".".join([*self.scope, node.name])
            functions.setdefault(name, []).append(span(node))
            if nodes is not None:
                nodes.setdefault(name, []).append(node)
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

    Visitor().visit(tree)
    return functions, methods


Source = str | bytes


def _line_count(source: Source) -> int:
    """Count physical lines without decoding Git blobs."""
    return len(source.splitlines())


def _python_source(source: Source) -> str:
    """Decode Python source with the encoding declared by its source header."""
    if isinstance(source, str):
        return source
    encoding, _ = tokenize.detect_encoding(io.BytesIO(source).readline)
    return source.decode(encoding)


def _call_site_span(source: str, nodes: dict, scope: str, snippet: str) -> tuple[int, int] | None:
    """Locate a unique executable statement sequence in its exact function."""
    candidates = nodes.get(scope, [])
    if len(candidates) != 1:
        return None
    owner = candidates[0]
    lines = source.splitlines(keepends=True)
    start = sum(map(len, lines[:owner.lineno - 1]))
    body = "".join(lines[owner.lineno - 1:owner.end_lineno])
    if body.count(snippet) != 1:
        return None
    offset = start + body.index(snippet)
    first = source.count("\n", 0, offset) + 1
    last = first + len(snippet.splitlines()) - 1
    for name, definitions in nodes.items():
        if name != scope and any(owner.lineno < node.lineno <= first <= last <= node.end_lineno
                                 for node in definitions):
            return None
    actual = sorted((node for node in ast.walk(owner) if isinstance(node, ast.stmt)
                     and first <= node.lineno and node.end_lineno <= last), key=lambda node: node.lineno)
    expected = ast.parse(dedent(snippet)).body
    if [ast.dump(node) for node in actual] != [ast.dump(node) for node in expected]:
        return None
    return offset, offset + len(snippet)


def _without_approved_host_growth(base: str, head: str) -> str:
    allowances = [row for row in HOST_GROWTH_ALLOWANCES
                  if row["before"] in base and row["after"] not in base and row["after"] in head]
    if not allowances:
        return head
    old_nodes, new_nodes = {}, {}
    _functions(base, nodes=old_nodes)
    _functions(head, nodes=new_nodes)
    replacements = []
    for allowance in allowances:
        scope, before, after = allowance["function"], allowance["before"], allowance["after"]
        if len(after.splitlines()) - len(before.splitlines()) != allowance["lines"]:
            raise ValueError(f"incorrect line allowance: {allowance['name']}")
        if (_call_site_span(base, old_nodes, scope, before) is None
                or _call_site_span(base, old_nodes, scope, after) is not None):
            continue
        span = _call_site_span(head, new_nodes, scope, after)
        if span is not None:
            replacements.append((*span, before))
    for start, end, before in sorted(replacements, reverse=True):
        head = head[:start] + before + head[end:]
    return head


def compare(base: dict[str, Source], head: dict[str, Source]) -> list[str]:
    errors: list[str] = []
    if HOST in head:
        head = {**head, HOST: _without_approved_host_growth(
            _python_source(base.get(HOST, "")), _python_source(head[HOST]))}
    old_host = _line_count(base.get(HOST, ""))
    new_host = _line_count(head.get(HOST, ""))
    if new_host > old_host:
        errors.append(f"{HOST}: lines grew from {old_host} to {new_host}")
    for path, source in sorted(head.items()):
        old_source = base.get(path, "")
        old_lines, new_lines = _line_count(old_source), _line_count(source)
        if new_lines > 1200 and old_lines <= 1200:
            errors.append(f"{path}: file newly exceeds 1200 lines ({new_lines})")
        if not path.endswith(".py"):
            continue
        old_functions, old_methods = _functions(_python_source(old_source))
        new_functions, new_methods = _functions(_python_source(source))
        if path == HOST:
            for name, count in sorted((new_methods - old_methods).items()):
                errors.append(f"{HOST}: GenericPackHost added method {name} ({count})")
        for name, sizes in sorted(new_functions.items()):
            previous = old_functions.get(name, [])
            for index, size in enumerate(sizes):
                old = previous[index] if index < len(previous) else 0
                if size > 200 and (old <= 200 or size > old):
                    errors.append(f"{path}: {name} grew from {old} to {size} lines (limit 200)")
    return errors


def _git_bytes(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, stdout=subprocess.PIPE).stdout


def _git(*args: str) -> str:
    return _git_bytes(*args).decode("utf-8")


def sources(revision: str) -> dict[str, bytes]:
    entries = _git_bytes("ls-tree", "-r", "-z", revision, "--", PACKAGE).split(b"\0")
    result: dict[str, bytes] = {}
    for entry in entries:
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        _mode, object_type, object_id = metadata.split()
        if object_type != b"blob":
            continue
        path = os.fsdecode(raw_path)
        result[path] = _git_bytes("cat-file", "blob", object_id.decode("ascii"))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="PR base commit")
    parser.add_argument("--head", default="HEAD", help="PR head commit")
    args = parser.parse_args()
    merge_base = _git("merge-base", args.base, args.head).strip()
    errors = compare(sources(merge_base), sources(args.head))
    for error in errors:
        print(f"EXECUTION SIZE ERROR: {error}")
    print(f"Execution size: merge-base={merge_base} violations={len(errors)}")
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
