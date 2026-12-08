"""``timelines render --wait`` names the finished render's short id; ``--json`` keeps the full digest."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

from astrid.packs.timeline import cli
from astrid.sdk.contracts import DomainResult

FILM = "7f8ca79f" + "1" * 56
SIBLING = "7f8ca79f" + "1" * 8 + "2" * 48
FULL = re.compile(r"[0-9a-f]{64}")


class Media:
    def list(self, project, *, cursor=None, limit=50, **_filters):
        rows = [{"digest": f"sha256:{FILM}"}, {"digest": f"sha256:{SIBLING}"}]
        return DomainResult.success([rows, None])


class Client:
    media = Media()

    def invoke_result(self, *args, **kwargs):
        film = {"output_port": "video", "ordinal": 0, "role": "artifact", "filename": "cut-r8.mp4",
                "digest": f"sha256:{FILM}", "object_id": f"sha256:{FILM}"}
        log = {"output_port": "log", "role": "log", "filename": "render.log", "digest": "sha256:" + "0" * 64}
        return SimpleNamespace(
            ok=True, capability_id="rendering.render", kernel_run_id="run-1", run_id="run-1",
            kernel_task_id="task-1", kernel_attempt_id=None, raw_result={"state": "completed"}, error=None,
            outputs={"artifacts": [{"object_id": f"sha256:{FILM}"}], "managed_outputs": [film, log]})


def render(argv, capsys):
    parsed = cli.build_parser(Client()).parse_args(["render", "tl", "--project", "demo", *argv])
    parsed.client = Client()
    parsed.json = "--json" in argv
    code = cli._cmd_render(parsed)
    return code, capsys.readouterr().out


def test_render_wait_prints_the_short_id_and_no_digest(capsys):
    code, out = render(["--wait"], capsys)
    assert code == 0
    assert f"media: {FILM[:17]}  cut-r8.mp4" in out  # grown: SIBLING shares 16 hex
    assert FULL.search(out) is None
    assert "render.log" not in out


def test_render_json_keeps_the_full_digest(capsys):
    code, out = render(["--wait", "--json"], capsys)
    assert code == 0
    assert FILM in json.dumps(json.loads(out))
