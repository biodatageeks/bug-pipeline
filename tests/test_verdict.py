import json

import pytest

from bugpipe.verdict import (
    InvalidAnswer,
    ReadResult,
    Run,
    Verdict,
    labels_for,
    parse_judge,
    parse_read,
    verdict_without_run,
)

RUNS = [Run("release", "present", ""), Run("master", "present", ""), Run("upstream", "present", "")]


def judge(**kw):
    base = dict(outcome="reproduced", size="S", repos=["formats"], cause="x", missing=[], duplicate_of=None)
    return json.dumps(base | kw)


def read(**kw):
    base = dict(kind="bug", script="print(1)", repeat=1, missing=[])
    return json.dumps(base | kw)


def test_labels_for_a_confirmed_bug():
    v = parse_judge(judge(size="M", repos=["formats", "polars-bio"]), RUNS)
    assert labels_for(v) == {"confirmed", "size:M", "repo:formats", "repo:polars-bio"}


def test_fixed_upstream_is_a_small_polars_bio_change():
    runs = [RUNS[0], RUNS[1], Run("upstream", "absent", "")]
    v = parse_judge(judge(outcome="fixed_upstream", size="L", repos=["formats"]), runs)
    assert v.size == "S" and v.repos == ("polars-bio",)
    assert labels_for(v) == {"confirmed", "size:S", "repo:polars-bio"}


def test_fixed_upstream_ignores_missing_size_and_repos():
    runs = [RUNS[0], RUNS[1], Run("upstream", "absent", "")]
    v = parse_judge(judge(outcome="fixed_upstream", size=None, repos=[]), runs)
    assert labels_for(v) == {"confirmed", "size:S", "repo:polars-bio"}


def test_reproduced_needs_a_run_that_showed_the_bug():
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(), [Run("release", "error", ""), Run("master", "error", "")])


def test_reproduced_needs_master_present_not_just_release():
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(), [Run("release", "present", ""), Run("master", "absent", "")])


def test_fixed_on_master():
    runs = [Run("release", "present", ""), Run("master", "absent", "")]
    v = parse_judge(judge(outcome="fixed_on_master", size=None, repos=[]), runs)
    assert labels_for(v) == {"confirmed", "fixed-on-master"}


@pytest.mark.parametrize(
    "runs",
    [
        [Run("release", "absent", ""), Run("master", "absent", "")],
        [Run("release", "present", ""), Run("master", "present", "")],
        [Run("release", "present", ""), Run("master", "error", "")],
        [Run("master", "absent", "")],
    ],
)
def test_fixed_on_master_must_agree_with_runs(runs):
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(outcome="fixed_on_master", size=None, repos=[]), runs)


@pytest.mark.parametrize(
    "runs",
    [
        [RUNS[0], RUNS[1], Run("upstream", "present", "")],
        [RUNS[0], RUNS[1], Run("upstream", "error", "")],
        [RUNS[0], RUNS[1]],
        [RUNS[0], Run("master", "absent", ""), Run("upstream", "absent", "")],
    ],
)
def test_fixed_upstream_must_agree_with_runs(runs):
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(outcome="fixed_upstream"), runs)


def test_not_reproduced_gives_needs_info():
    runs = [Run("release", "absent", ""), Run("master", "absent", "")]
    v = parse_judge(judge(outcome="not_reproduced", size=None, repos=[], missing=["input file"]), runs)
    assert labels_for(v) == {"needs-info"}


def test_not_reproduced_is_refused_when_master_shows_the_bug():
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(outcome="not_reproduced", size=None, repos=[]), RUNS)


def test_not_reproduced_is_allowed_when_master_errored():
    runs = [Run("release", "error", ""), Run("master", "error", "")]
    v = parse_judge(judge(outcome="not_reproduced", size=None, repos=[]), runs)
    assert labels_for(v) == {"needs-info"}


@pytest.mark.parametrize("outcome", ["intended", "duplicate", "needs_private_or_large_data", "other_os"])
def test_outcomes_for_the_maintainer(outcome):
    v = parse_judge(judge(outcome=outcome, size=None, repos=[]), RUNS)
    assert labels_for(v) == {"needs-human"}


@pytest.mark.parametrize("outcome", ["intended", "duplicate", "needs_private_or_large_data", "other_os"])
def test_maintainer_outcomes_never_label_size_or_repos(outcome):
    v = parse_judge(judge(outcome=outcome, size="XL", repos=["formats"]), RUNS)
    assert labels_for(v) == {"needs-human"}


def test_duplicate_keeps_the_issue_number():
    v = parse_judge(judge(outcome="duplicate", size=None, repos=[], duplicate_of=12), RUNS)
    assert v.duplicate_of == 12


def test_not_a_bug_has_no_labels():
    v = parse_judge(judge(outcome="not_a_bug", size=None, repos=[]), [])
    assert labels_for(v) == frozenset()


@pytest.mark.parametrize(
    "bad",
    [
        dict(size="XXL"),
        dict(repos=["noodles"]),
        dict(outcome="approved"),
        dict(size=None),
        dict(repos=[]),
        dict(cause="a" * 1501),
        dict(cause="token sk-ant-oat01-abc"),
        dict(cause="ghs_" + "a" * 36),
        dict(cause="ghp_x"),
        dict(cause="gho_x"),
        dict(cause="github_pat_x"),
        dict(missing=["see ghp_abc"]),
        dict(missing=["a"] * 11),
        dict(missing=["a" * 301]),
        dict(repos=["formats", "formats"]),
        dict(duplicate_of="12"),
        dict(extra=1),
    ],
)
def test_rejected_answers(bad):
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(**bad), RUNS)


def test_missing_field_is_rejected():
    raw = json.loads(judge())
    del raw["cause"]
    with pytest.raises(InvalidAnswer):
        parse_judge(json.dumps(raw), RUNS)


@pytest.mark.parametrize("raw", ["", "not json", "[]", "null", "3", '"x"', "{", "[" * 100000])
def test_not_a_json_object_is_invalid_answer(raw):
    with pytest.raises(InvalidAnswer):
        parse_judge(raw, RUNS)
    with pytest.raises(InvalidAnswer):
        parse_read(raw)


def test_error_message_does_not_echo_the_rejected_text():
    secret = "sk-ant-oat01-SECRETVALUE"
    for raw, fn in [
        (judge(cause=secret), lambda r: parse_judge(r, RUNS)),
        (judge(size=secret), lambda r: parse_judge(r, RUNS)),
        (judge(outcome=secret), lambda r: parse_judge(r, RUNS)),
        (read(script=secret), parse_read),
        (read(kind=secret), parse_read),
        (read(script="ok", missing=[secret]), parse_read),
        ("{" + secret, parse_read),
    ]:
        with pytest.raises(InvalidAnswer) as e:
            fn(raw)
        assert "SECRETVALUE" not in str(e.value)
        assert "SECRETVALUE" not in repr(e.value)


def test_thin_report_has_no_script():
    r = parse_read(json.dumps(dict(kind="too_thin", script="", repeat=1, missing=["input file"])))
    assert r.kind == "too_thin"
    assert r.missing == ("input file",)


def test_bug_read():
    r = parse_read(read(repeat=3, missing=["x"]))
    assert r == ReadResult("bug", "print(1)", 3, ("x",))


def test_bug_with_empty_script_is_rejected():
    for script in ["", "  \n"]:
        with pytest.raises(InvalidAnswer):
            parse_read(read(script=script))


@pytest.mark.parametrize(
    "bad",
    [
        dict(kind="other"),
        dict(repeat=0),
        dict(repeat=51),
        dict(repeat=True),
        dict(repeat=1.5),
        dict(script="a" * 20001),
        dict(script="x = 'ghs_abc'"),
        dict(script="# github_pat_abc"),
        dict(missing=["sk-ant-x"]),
        dict(missing=["a"] * 11),
        dict(missing=["a" * 301]),
        dict(extra=1),
    ],
)
def test_rejected_reads(bad):
    with pytest.raises(InvalidAnswer):
        parse_read(read(**bad))


def test_script_at_the_limit_is_accepted():
    assert len(parse_read(read(script="a" * 20000)).script) == 20000


def test_tokens_are_found_case_insensitively():
    with pytest.raises(InvalidAnswer):
        parse_read(read(script="GHP_abc"))


def test_verdict_without_run_for_a_thin_report():
    r = ReadResult("too_thin", "", 1, ("input file", "version"))
    v = verdict_without_run(r)
    assert v == Verdict("not_reproduced", None, (), "", ("input file", "version"), None)
    assert labels_for(v) == {"needs-info"}


def test_verdict_without_run_for_not_a_bug():
    v = verdict_without_run(ReadResult("not_a_bug", "", 1, ()))
    assert v.outcome == "not_a_bug"
    assert labels_for(v) == frozenset()


def test_verdict_without_run_for_a_bug_is_none():
    assert verdict_without_run(ReadResult("bug", "x", 1, ())) is None


def test_types_are_frozen():
    with pytest.raises(Exception):
        Run("release", "present", "").status = "absent"


@pytest.mark.parametrize("value", ["1.0", "3.0", "50.0", "1e0"])
def test_float_repeat_is_refused(value):
    with pytest.raises(InvalidAnswer):
        parse_read(read().replace('"repeat": 1', f'"repeat": {value}'))


def test_repeat_is_a_real_int():
    assert type(parse_read(read(repeat=2)).repeat) is int


@pytest.mark.parametrize("value", ["12.0", "1e1"])
def test_float_duplicate_of_is_refused(value):
    raw = judge(outcome="duplicate", size=None, repos=[], duplicate_of=0).replace('"duplicate_of": 0', f'"duplicate_of": {value}')
    with pytest.raises(InvalidAnswer):
        parse_judge(raw, RUNS)


def test_duplicate_run_targets_are_a_caller_error():
    runs = [Run("release", "present", ""), Run("master", "present", ""), Run("master", "absent", "")]
    with pytest.raises(ValueError) as e:
        parse_judge(judge(), runs)
    assert not isinstance(e.value, InvalidAnswer)


@pytest.mark.parametrize("text", ["\ud800", "a\udfffb"])
def test_lone_surrogates_are_refused(text):
    # json.dumps escapes them as \ud800, which json.loads turns back into a lone surrogate
    with pytest.raises(InvalidAnswer):
        parse_read(read(script=text))
    with pytest.raises(InvalidAnswer):
        parse_read(read(missing=[text]))
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(cause=text), RUNS)
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(missing=[text]), RUNS)


def test_a_valid_surrogate_pair_is_accepted():
    assert parse_read(read(script="\U0001f600")).script == "\U0001f600"


def test_too_thin_without_anything_missing_is_refused():
    with pytest.raises(InvalidAnswer):
        parse_read(read(kind="too_thin", script="", missing=[]))
