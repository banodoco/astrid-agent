"""RS1 call-site allowances cannot pay for unrelated or repeated host growth."""
from pathlib import Path

import pytest

from scripts.reshape.compare_execution_size import (
    HOST,
    HOST_GROWTH_ALLOWANCES,
    _call_site_span,
    _functions,
    compare,
)


def _host_sources():
    head = (Path(__file__).resolve().parents[1] / HOST).read_text(encoding="utf-8")
    base = head
    for allowance in HOST_GROWTH_ALLOWANCES:
        assert base.count(allowance["after"]) == 1
        base = base.replace(allowance["after"], allowance["before"], 1)
    return base, head


def test_exact_approved_call_sites_are_ten_lines_with_no_other_growth():
    base, head = _host_sources()
    assert sum(row["lines"] for row in HOST_GROWTH_ALLOWANCES) == 10
    assert len(head.splitlines()) - len(base.splitlines()) == 10
    assert compare({HOST: base}, {HOST: head}) == []
    for row in HOST_GROWTH_ALLOWANCES:
        assert "7266738378" in row["reason"] and "#2324" in row["reason"]


@pytest.mark.parametrize("allowance", HOST_GROWTH_ALLOWANCES, ids=lambda row: row["name"])
def test_each_call_site_has_only_its_own_allowance(allowance):
    base, _ = _host_sources()
    head = base.replace(allowance["before"], allowance["after"], 1)
    assert len(head.splitlines()) - len(base.splitlines()) == allowance["lines"]
    assert compare({HOST: base}, {HOST: head}) == []
    assert any("lines grew" in error for error in compare({HOST: base}, {HOST: head + "\n"}))


@pytest.mark.parametrize("anchor", [
    "        try:\n            _assert_fixed_request_scope(record, task_data)\n",
    "                typed = self._typed_outputs(record, harvested, root,\n",
])
def test_approved_growth_cannot_pay_for_direct_or_nested_function_growth(anchor):
    base, head = _host_sources()
    assert head.count(anchor) == 1
    changed = head.replace(anchor, anchor + "                # unrelated new host line\n", 1)
    # Paying back file length elsewhere still cannot conceal function growth.
    changed = changed.replace("\n\n", "\n", 1)
    assert any("_run_task_impl grew" in error for error in compare({HOST: base}, {HOST: changed}))


def test_existing_allowances_are_not_a_reusable_budget():
    _, head = _host_sources()
    changed = head.replace("            immutable_input_baseline = {}\n",
                           "            immutable_input_baseline = {}\n            # unrelated\n", 1)
    assert any("_run_task_impl grew" in error for error in compare({HOST: head}, {HOST: changed}))


def test_modified_comparison_is_not_approved_growth():
    base, head = _host_sources()
    changed = head.replace("build_context, typed, terminal=True)",
                           "build_context, typed, terminal=False)", 1)
    assert any("lines grew" in error for error in compare({HOST: base}, {HOST: changed}))


def test_call_site_text_in_a_string_or_other_scope_has_no_allowance():
    row = HOST_GROWTH_ALLOWANCES[0]
    source = "class GenericPackHost:\n    def _run_task_impl(self):\n        text = '''\n" + row["after"] + "'''\n"
    nodes = {}
    _functions(source, nodes=nodes)
    assert _call_site_span(source, nodes, row["function"], row["after"]) is None
    source = "class GenericPackHost:\n    def other(self):\n        if True:\n" + row["after"]
    nodes = {}
    _functions(source, nodes=nodes)
    assert _call_site_span(source, nodes, row["function"], row["after"]) is None
