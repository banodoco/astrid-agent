"""``generate`` prints each delivered output's short id; the full digest stays in the JSON payload."""

from __future__ import annotations

import io
import re
from types import SimpleNamespace

from astrid.core.generation import cli
from astrid.sdk.contracts import DomainResult

FILM = "7f8ca79f" + "1" * 56
SIBLING = "7f8ca79f" + "1" * 8 + "2" * 48
FULL = re.compile(r"[0-9a-f]{64}")


def payload():
    return {"image_paths": ["/out/a.png"], "delivered": [
        {"path": "/out/a.png", "filename": "a.png", "digest": f"sha256:{FILM}", "media_type": "image/png"}]}


def test_print_output_media_prints_the_short_id_not_the_digest():
    out = io.StringIO()
    cli._print_output_media(payload(), None, out)
    assert out.getvalue() == "media: 7f8ca79f  a.png\n"
    assert FULL.search(out.getvalue()) is None


def test_print_output_media_grows_within_the_project_digests():
    out = io.StringIO()
    cli._print_output_media(payload(), [f"sha256:{FILM}", f"sha256:{SIBLING}"], out)
    assert out.getvalue() == f"media: {FILM[:17]}  a.png\n"


def test_print_output_media_prints_nothing_for_local_outputs_without_a_digest():
    out = io.StringIO()
    cli._print_output_media({"image_paths": ["/out/a.png"]}, None, out)
    assert out.getvalue() == ""


def test_project_media_universe_reads_the_project_once():
    media = SimpleNamespace(list=lambda project, *, cursor=None, limit=50: DomainResult.success(
        [[{"digest": f"sha256:{FILM}"}, {"digest": f"sha256:{SIBLING}"}], None]))
    universe = cli._project_media_universe(SimpleNamespace(media=media), payload(), "demo")
    assert set(universe) == {f"sha256:{FILM}", f"sha256:{SIBLING}"}
    assert cli._project_media_universe(SimpleNamespace(media=media), {"image_paths": []}, "demo") is None


def test_delivery_records_each_output_with_its_full_digest(tmp_path):
    import hashlib

    from astrid.core.generation.delivery import _deliver

    source = tmp_path / "a.png"
    source.write_bytes(b"pixels")
    digest = hashlib.sha256(b"pixels").hexdigest()
    result = _deliver({"task_id": "t1"}, [{"path": str(source), "digest": digest, "media_type": "image/png"}],
                      client=None, out=tmp_path / "out", managed=False, project=None)
    assert result["delivered"] == [{"path": result["image_paths"][0], "filename": "a.png",
                                    "digest": f"sha256:{digest}", "media_type": "image/png"}]
