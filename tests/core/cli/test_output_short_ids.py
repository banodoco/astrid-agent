"""A finished task shows its output's short id wherever finished tasks appear.

Human output prints the short id (bare hex, grown past 8 characters when another digest in the project
shares the prefix) and never the 64-hex digest; ``--json`` keeps the full digest.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from astrid.core.cli import domain_media, domain_runs, domain_tasks
from astrid.core.cli.domain_tasks import _completed_line
from astrid.sdk.contracts import DomainResult

TASK = "a" * 32
RUN = "b" * 32
FILM = "7f8ca79f" + "1" * 56
SIBLING = "7f8ca79f" + "1" * 8 + "2" * 48  # shares 16 hex with FILM: FILM grows to 17
OTHER = "0c3a9d51" + "e" * 56
FILM_D, SIBLING_D, OTHER_D = (f"sha256:{x}" for x in (FILM, SIBLING, OTHER))
FULL = re.compile(r"[0-9a-f]{64}")


def outputs():
    return [
        {"role": "artifact", "is_primary": True, "filename": "cut-r8.mp4", "media_type": "video/mp4",
         "digest": FILM_D, "size_bytes": 10},
        {"role": "log", "filename": "engine.log", "media_type": "text/plain", "digest": OTHER_D},
        {"role": "log", "filename": "worker.log", "media_type": "text/plain", "digest": OTHER_D},
    ]


def task(**extra):
    return {"task_id": TASK, "id": TASK, "run_id": RUN, "state": "succeeded", "status": "succeeded",
            "capability_id": "rendering.render", "created_at": "2026-12-01T10:00:00Z",
            "updated_at": "2026-12-01T10:01:00Z", "task_ids": [TASK],
            "result": {"status": "succeeded", "outputs": outputs()}, **extra}


class Tasks:
    def __init__(self, data):
        self.data = data

    def list(self, project, *, cursor=None, limit=50):
        return DomainResult.success([self.data])

    def show(self, task_id):
        return DomainResult.success(self.data)


class Runs:
    def __init__(self, tasks):
        self.tasks = tasks

    def list(self, project, *, cursor=None, limit=50):
        return DomainResult.success([{"id": RUN, "run_id": RUN, "task_ids": [TASK], "status": "completed"}])

    def show(self, run_id):
        return DomainResult.success({"id": run_id, "run_id": run_id, "task_ids": [TASK], "status": "completed"})


class Media:
    def __init__(self, project_rows):
        self.rows = project_rows

    def list(self, project, *, cursor=None, limit=50, **_filters):
        return DomainResult.success([self.rows, None])

    def show(self, project, ref):
        row = next(row for row in self.rows if row["digest"].startswith("sha256:" + ref.removeprefix("sha256:")[:8]))
        from astrid.sdk.media_ids import short_media_ids

        shorts = short_media_ids([row["digest"]], universe=[r["digest"] for r in self.rows])
        return DomainResult.success({**row, "short_id": shorts[row["digest"]]})

    def import_file(self, **_kw):
        return DomainResult.success({"object_id": FILM_D, "digest": FILM_D, "filename": "cut-r8.mp4",
                                     "media_type": "video/mp4"})


def client(data=None, *, with_sibling=True):
    rows = [{"digest": FILM_D, "filename": "cut-r8.mp4", "media_type": "video/mp4"},
            {"digest": OTHER_D, "filename": "engine.log", "media_type": "text/plain"}]
    if with_sibling:
        rows.append({"digest": SIBLING_D, "filename": "other.mp4", "media_type": "video/mp4"})
    tasks = Tasks(data or task())
    return SimpleNamespace(tasks=tasks, runs=Runs(tasks), media=Media(rows))


def run(module, client_, argv):
    parsed = module.build_parser(client_).parse_args(argv)
    return parsed.handler(parsed)


def test_completed_line_names_the_first_non_log_output_short_id():
    data = {"task_id": "T-1", "run_id": "R-1", "outputs": [
        {"location": None, "resource": {"role": "log", "filename": "x.log", "digest": OTHER_D}},
        {"location": "cut-r8.mp4", "resource": {"role": "artifact", "filename": "cut-r8.mp4", "digest": FILM_D}}]}
    assert _completed_line(data) == "completed task=T-1 run=R-1 output=cut-r8.mp4 media=7f8ca79f"
    # grown within the project's digests when the command has them
    assert _completed_line(data, [FILM_D, SIBLING_D]).endswith("media=" + FILM[:17])


def test_completed_line_never_prints_a_bare_digest_as_the_output():
    data = {"task_id": "T-1", "run_id": "R-1", "outputs": [
        {"location": FILM_D, "resource": {"role": "artifact", "filename": "cut-r8.mp4", "digest": FILM_D}}]}
    line = _completed_line(data)
    assert FULL.search(line) is None
    assert line == "completed task=T-1 run=R-1 output=cut-r8.mp4 media=7f8ca79f"


def test_completed_line_without_a_digest_is_unchanged():
    assert _completed_line({"task_id": "T-1", "run_id": "R-1", "outputs": []}) == "completed task=T-1 run=R-1 output=-"


def test_tasks_follow_prints_the_short_id_grown_against_the_project(capsys):
    assert run(domain_tasks, client(), ["follow", TASK, "--project", "P", "--poll-seconds", "0.001"]) == 0
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.endswith(f"output=cut-r8.mp4 media={FILM[:17]}")
    assert FULL.search(last) is None


def test_tasks_show_lists_outputs_with_short_id_and_counts_logs(capsys):
    assert run(domain_tasks, client(), ["show", TASK, "--project", "P"]) == 0
    out = capsys.readouterr().out
    assert f"artifact  cut-r8.mp4  {FILM[:17]}  video/mp4" in out
    assert "outputs: 1" in out
    assert f"+ 2 logs (tasks logs {TASK})" in out
    assert FULL.search(out) is None
    assert "engine.log" not in out


def test_tasks_show_json_keeps_the_full_digest(capsys):
    assert run(domain_tasks, client(), ["show", TASK, "--project", "P", "--json"]) == 0
    assert FILM_D in capsys.readouterr().out


def test_tasks_list_output_column_has_the_short_id(capsys):
    assert run(domain_tasks, client(), ["list", "--project", "P"]) == 0
    out = capsys.readouterr().out
    assert f"cut-r8.mp4 {FILM[:17]}" in out
    assert FULL.search(out) is None


def test_tasks_list_prints_eight_when_the_project_listing_is_unreadable(capsys):
    broken = client()
    broken.media = SimpleNamespace()  # no listing to grow against
    assert run(domain_tasks, broken, ["list", "--project", "P"]) == 0
    assert "cut-r8.mp4 7f8ca79f" in capsys.readouterr().out


def test_runs_show_lists_its_tasks_outputs(capsys):
    assert run(domain_runs, client(), ["show", RUN, "--project", "P"]) == 0
    out = capsys.readouterr().out
    assert f"artifact  cut-r8.mp4  {FILM[:17]}  video/mp4" in out
    assert f"+ 2 logs (tasks logs {TASK})" in out
    assert FULL.search(out) is None


def test_runs_show_json_is_the_run_payload_with_no_invented_outputs(capsys):
    assert run(domain_runs, client(), ["show", RUN, "--project", "P", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["task_ids"] == [TASK]


def test_runs_list_output_column_has_the_short_id(capsys):
    assert run(domain_runs, client(), ["list", "--project", "P"]) == 0
    assert "cut-r8.mp4 7f8ca79f" in capsys.readouterr().out


def test_media_show_prints_the_short_id_the_resolver_grew(capsys):
    assert run(domain_media, client(), ["show", FILM[:8], "--project", "P"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"media: {FILM[:17]}  cut-r8.mp4  video/mp4")
    assert FULL.search(out) is None


def test_media_show_json_keeps_the_full_digest(capsys):
    assert run(domain_media, client(), ["show", FILM[:8], "--project", "P", "--json"]) == 0
    assert FILM_D in capsys.readouterr().out


def test_media_import_prints_the_short_id(capsys, tmp_path):
    source = tmp_path / "cut-r8.mp4"
    source.write_bytes(b"x")
    assert run(domain_media, client(), ["import", str(source), "--project", "P"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"media: {FILM[:17]}  cut-r8.mp4  video/mp4")
    assert FULL.search(out) is None


@pytest.mark.parametrize("with_sibling,short", [(True, FILM[:17]), (False, "7f8ca79f")])
def test_growth_follows_the_project_digests(capsys, with_sibling, short):
    assert run(domain_tasks, client(with_sibling=with_sibling), ["show", TASK, "--project", "P"]) == 0
    assert f"cut-r8.mp4  {short}  video/mp4" in capsys.readouterr().out
