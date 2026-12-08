"""``generate --vary``: parse, build one request per value, dry-run all, then admit each."""
from __future__ import annotations

import io
import json
import random

import pytest

from astrid.core.generation import cli, entries
from astrid.core.generation.variants import MAX_VARIANTS, parse_vary
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request, with_request_field


class _Repeating:
    """An rng that repeats itself first, so distinctness is proven, not assumed."""

    def __init__(self, values):
        self.values = list(values)

    def randrange(self, limit):
        value = self.values.pop(0)
        assert 0 <= value < limit
        return value


def test_random_seeds_are_distinct_counted_and_printable():
    spec = parse_vary("seed=random:3", rng=_Repeating([5, 5, 9, 5, 11]))
    assert spec.field == "seed" and spec.random is True
    assert spec.values == (5, 9, 11)
    assert [spec.label(index) for index in range(3)] == ["seed=5", "seed=9", "seed=11"]
    drawn = parse_vary(f"seed=random:{MAX_VARIANTS}", rng=random.Random(7)).values
    assert len(set(drawn)) == MAX_VARIANTS and all(type(seed) is int and seed >= 0 for seed in drawn)


def test_lists_json_arrays_and_files(tmp_path):
    assert parse_vary("seed=1,7,42").values == (1, 7, 42)
    assert parse_vary("seed= 1, 7").values == (1, 7)
    assert parse_vary("steps=8,12").values == (8, 12)
    assert parse_vary('prompt=["A cafe, at dawn", "A street"]').values == ("A cafe, at dawn", "A street")
    lines = tmp_path / "prompts.txt"
    lines.write_text("A cafe, at dawn.\n\n  A busy street.  \n", encoding="utf-8")
    spec = parse_vary(f"prompt=@{lines}")
    assert spec.values == ("A cafe, at dawn.", "A busy street.")
    assert [spec.label(index) for index in range(2)] == ["prompt#1", "prompt#2"]
    array = tmp_path / "prompts.json"
    array.write_text(json.dumps(["One\nline two", "Three"]), encoding="utf-8")
    assert parse_vary(f"prompt=@{array}").values == ("One\nline two", "Three")
    seeds = tmp_path / "seeds.txt"
    seeds.write_text("3\n4\n", encoding="utf-8")
    assert parse_vary(f"seed=@{seeds}").values == (3, 4)


@pytest.mark.parametrize("text, message", [
    ("seed", "NAME=VALUES"),
    ("seed=", "NAME=VALUES"),
    ("seed=1,1", "repeats a value"),
    ("prompt=random:2", "only for seed"),
    ("seed=random:0", "from 1 to"),
    (f"seed=random:{MAX_VARIANTS + 1}", "from 1 to"),
    ("seed=-1", "non-negative integer"),
    ("seed=1.5", "non-negative integer"),
    ("seed=abc", "non-negative integer"),
    ("steps=8,,12", "empty value"),
    ('prompt=["A", ""]', "non-empty text"),
    ("prompt=[]", "no values"),
    ("prompt=@/does/not/exist.txt", "cannot read"),
    ("seed=" + ",".join(str(n) for n in range(MAX_VARIANTS + 1)), "at most"),
])
def test_refusals(text, message):
    with pytest.raises(ValueError, match=message):
        parse_vary(text)


def _v2():
    return {"version": 2, "prompt": "A quiet cafe.", "duration": 2, "media": [], "settings": {"steps": 8}}


def test_request_field_replacement_changes_only_that_field():
    base = _v2()
    seeded = with_request_field(base, "seed", 42)
    assert seeded == {**base, "settings": {"steps": 8, "seed": 42}} and base == _v2()
    assert with_request_field(base, "prompt", "A busy cafe.") == {**base, "prompt": "A busy cafe."}
    assert with_request_field(base, "steps", 12)["settings"] == {"steps": 12}
    v1 = {"version": 1, "content": {"prompt": "old"}, "overrides": {"steps": 8}}
    assert with_request_field(v1, "prompt", "new") == {**v1, "content": {"prompt": "new"}}
    assert with_request_field(v1, "seed", 3) == {**v1, "overrides": {"steps": 8, "seed": 3}}
    with pytest.raises(H3RequestError, match="cannot vary 'media'"):
        with_request_field(base, "media", [])


@pytest.mark.parametrize("field, values", [("seed", (1, 7, 42)), ("prompt", ("A", "B", "C"))])
def test_h3_entry_writes_one_request_per_value_differing_only_in_that_field(tmp_path, field, values):
    entry = entries.find_entry("h3")
    assert entry is not None and entry.get("vary_inputs_declared") is True
    request = tmp_path / "req.json"
    request.write_text(json.dumps(_v2()), encoding="utf-8")
    base = {"request": str(request), "asset_map": {"look.png": "/x/look.png"}}
    documents = []
    for index, value in enumerate(values):
        scratch = tmp_path / f"v{index}"
        scratch.mkdir()
        varied = entries.vary_entry_inputs(entry, base, field=field, value=value, scratch=scratch)
        assert set(varied) == set(base) and varied["asset_map"] == base["asset_map"]
        assert varied["request"] != base["request"]
        documents.append(json.loads(open(varied["request"], encoding="utf-8").read()))
    assert json.loads(request.read_text()) == _v2()
    for value, document in zip(values, documents):
        expected = with_request_field(_v2(), field, value)
        assert document == expected
        normalize_request(document)  # each variant is still an admissible request
    assert len({json.dumps(document, sort_keys=True) for document in documents}) == len(values)


def test_h3_plain_inputs_vary_the_named_input(tmp_path):
    entry = entries.find_entry("h3")
    varied = entries.vary_entry_inputs(entry, {"prompt": "A"}, field="seed", value=9, scratch=tmp_path)
    assert varied == {"prompt": "A", "seed": 9}
    with pytest.raises(ValueError, match="prompt, seed or steps"):
        entries.vary_entry_inputs(entry, {"prompt": "A"}, field="sampler", value="x", scratch=tmp_path)


def test_an_entry_without_a_hook_varies_a_declared_input_only(tmp_path):
    entry = {"id": "plain", "inputs": [{"name": "prompt"}, {"name": "seed"}]}
    assert entries.vary_entry_inputs(entry, {"prompt": "A"}, field="seed", value=3, scratch=tmp_path) == {
        "prompt": "A", "seed": 3}
    with pytest.raises(ValueError, match="no 'steps' input"):
        entries.vary_entry_inputs(entry, {}, field="steps", value=3, scratch=tmp_path)


class _Fake:
    """Stands in for one pass through the generate path and records the order of calls."""

    def __init__(self, *, refuse=(), blocked=(), fail=()):
        self.calls = []
        self.refuse, self.blocked, self.fail = set(refuse), set(blocked), set(fail)

    def __call__(self, parsed, parser, stack, *, output, values):
        seed = values["seed"]
        self.calls.append(("dry" if parsed.dry_run else "submit", seed, parsed.no_wait, parsed.out, dict(values)))
        assert parsed.json is True and parsed.vary is None
        if parsed.dry_run:
            if seed in self.refuse:
                parser.error(f"seed {seed} is refused")
            payload = {"status": "blocked" if seed in self.blocked else "ready",
                       "issues": [{"severity": "error", "message": "no capacity"}] if seed in self.blocked else []}
        elif seed in self.fail:
            raise RuntimeError(f"seed {seed} failed")
        elif parsed.no_wait:
            payload = {"kernel_task_id": f"task-{seed}"}
        else:
            payload = {"task_id": f"task-{seed}", "image_paths": [f"/out/{seed}.mp4"],
                       "manifest": {"outputs": [{"role": "result", "digest": f"{seed:064x}"},
                                                {"role": "thumbnail", "digest": "f" * 64}]}}
        print(json.dumps(payload), file=output)
        return 0


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(entries, "find_entry", lambda entry_id, **_: {
        "id": entry_id, "inputs": [{"name": "prompt"}, {"name": "seed"}]})

    def invoke(fake, *extra):
        monkeypatch.setattr(cli, "_generate_request", fake)
        output = io.StringIO()
        code = cli._main(["video", "--entry", "plain", "--input", "prompt=A cafe", "--placement", "runpod",
                          *extra], output=output)
        return code, output.getvalue()
    return invoke


def test_every_variant_is_dry_run_before_any_is_submitted(run):
    fake = _Fake()
    code, text = run(fake, "--vary", "seed=1,7,42", "--no-wait")
    assert code == 0
    assert [(kind, seed) for kind, seed, *_ in fake.calls] == [
        ("dry", 1), ("dry", 7), ("dry", 42), ("submit", 1), ("submit", 7), ("submit", 42)]
    assert all(no_wait is (kind == "submit") for kind, _, no_wait, *_ in fake.calls)
    assert all(values == {"prompt": "A cafe", "seed": seed} for _, seed, _, _, values in fake.calls)
    rows = [line.split() for line in text.splitlines()]
    assert rows[0] == ["variant", "task", "state", "media"]
    assert rows[1:] == [["seed=1", "task-1", "admitted", "-"], ["seed=7", "task-7", "admitted", "-"],
                        ["seed=42", "task-42", "admitted", "-"]]


def test_an_invalid_variant_blocks_every_submission(run, capsys):
    fake = _Fake(refuse={7})
    code, text = run(fake, "--vary", "seed=1,7,42", "--no-wait")
    assert code == 2
    assert [kind for kind, *_ in fake.calls] == ["dry", "dry", "dry"]
    assert "seed=7   -     invalid" in text and "seed=7: seed 7 is refused" in text
    assert "not submitted" in capsys.readouterr().err


def test_a_blocked_variant_blocks_every_submission(run):
    fake = _Fake(blocked={42})
    code, text = run(fake, "--vary", "seed=1,42", "--json")
    assert code == 2 and [kind for kind, *_ in fake.calls] == ["dry", "dry"]
    rows = json.loads(text)["variants"]
    assert [(row["label"], row["state"]) for row in rows] == [("seed=1", "ready"), ("seed=42", "blocked")]
    assert rows[1]["reason"] == "no capacity"


def test_dry_run_only_dry_runs(run):
    fake = _Fake()
    code, text = run(fake, "--vary", "seed=random:2", "--dry-run", "--json")
    assert code == 0 and [kind for kind, *_ in fake.calls] == ["dry", "dry"]
    document = json.loads(text)
    assert document["field"] == "seed" and document["random"] is True
    seeds = [row["value"] for row in document["variants"]]
    assert len(set(seeds)) == 2 and [row["label"] for row in document["variants"]] == [f"seed={s}" for s in seeds]


def test_waiting_reports_media_and_gives_each_variant_its_own_folder(run, tmp_path):
    fake = _Fake(fail={7})
    code, text = run(fake, "--vary", "seed=1,7", "--out", str(tmp_path))
    assert code == 1
    submits = [call for call in fake.calls if call[0] == "submit"]
    assert [out for *_, out, _ in submits] == [str(tmp_path / "seed-1"), str(tmp_path / "seed-7")]
    assert f"seed=1   task-1  succeeded  sha256:{1:064x}" in text
    assert "seed=7   -       failed" in text and "seed=7: seed 7 failed" in text


def test_prompt_variants_print_their_prompts(monkeypatch, tmp_path):
    monkeypatch.setattr(entries, "find_entry", lambda entry_id, **_: {"id": entry_id, "inputs": [{"name": "prompt"}]})
    prompts = tmp_path / "prompts.txt"
    prompts.write_text("A cafe, at dawn.\nA busy street.\n", encoding="utf-8")
    seen = []

    def fake(parsed, parser, stack, *, output, values):
        seen.append(("dry" if parsed.dry_run else "submit", values["prompt"]))
        print(json.dumps({"status": "ready"} if parsed.dry_run else {"kernel_task_id": f"task-{len(seen)}"}),
              file=output)

    monkeypatch.setattr(cli, "_generate_request", fake)
    output = io.StringIO()
    assert cli._main(["video", "--entry", "plain", "--vary", f"prompt=@{prompts}", "--no-wait"], output=output) == 0
    assert seen == [("dry", "A cafe, at dawn."), ("dry", "A busy street."),
                    ("submit", "A cafe, at dawn."), ("submit", "A busy street.")]
    text = output.getvalue()
    assert "prompt#1  task-3  admitted" in text and "prompt#2  task-4  admitted" in text
    assert "prompt#1: A cafe, at dawn." in text and "prompt#2: A busy street." in text


@pytest.mark.parametrize("extra, message", [
    (["--vary", "seed=1,2", "--seed", "3"], "conflicts with a fixed seed input"),
    (["--vary", "seed=1,2", "--recovery-path", "r.json"], "--recovery-path"),
    (["--vary", "seed=1,2", "--out", "take.mp4"], "--out to be a directory"),
    (["--vary", "seed=1,1"], "repeats a value"),
    (["--vary", "prompt=B,C"], "conflicts with a fixed prompt input"),
    (["--vary", "steps=1,2"], "no 'steps' input"),
])
def test_usage_refusals_submit_nothing(run, capsys, extra, message):
    fake = _Fake()
    with pytest.raises(SystemExit):
        run(fake, *extra)
    assert fake.calls == [] and message in capsys.readouterr().err


def test_vary_requires_an_entry(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_generate_request", _Fake())
    with pytest.raises(SystemExit):
        cli._main(["video", "a prompt", "--vary", "seed=1,2"], output=io.StringIO())
    assert "--vary requires --entry" in capsys.readouterr().err


def test_variant_folders_stay_inside_out():
    from astrid.core.generation.variants import folder_name
    assert [folder_name(label) for label in ("seed=12", "prompt#2", "model=../x/y", "..")] == [
        "seed-12", "prompt-2", "model-..-x-y", "variant"]
