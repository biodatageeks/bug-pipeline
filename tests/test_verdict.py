import json
from dataclasses import replace
from typing import get_args

import pytest

from bugpipe.github import TRIAGE_LABELS

from bugpipe.verdict import (
    InvalidAnswer,
    ReadResult,
    Run,
    Outcome,
    Verdict,
    labels_for,
    parse_judge,
    parse_read,
    verdict_without_run,
)

PB = "polars-bio"
RUNS = [Run("release", "present", ""), Run("master", "present", ""), Run("upstream", "present", "")]


def judge(**kw):
    base = dict(
        outcome="reproduced",
        size="S",
        repos=["formats"],
        summary="x",
        cause=[],
        fix=[],
        related=[],
        missing=[],
        duplicate_of=None,
    )
    return json.dumps(base | kw)


def read(**kw):
    base = dict(kind="bug", script="print(1)", repeat=1, missing=[], crate=None, reason=None)
    return json.dumps(base | kw)


def test_labels_for_a_confirmed_bug():
    v = parse_judge(judge(size="M", repos=["formats", "polars-bio"]), RUNS, PB)
    assert labels_for(v) == {"confirmed", "size:M", "repo:formats", "repo:polars-bio"}


def test_fixed_upstream_is_a_small_polars_bio_change():
    runs = [RUNS[0], RUNS[1], Run("upstream", "absent", "")]
    v = parse_judge(judge(outcome="fixed_upstream", size="L", repos=["formats"]), runs, PB)
    assert v.size == "S" and v.repos == ("polars-bio",)
    assert labels_for(v) == {"confirmed", "size:S", "repo:polars-bio"}


def test_fixed_upstream_ignores_missing_size_and_repos():
    runs = [RUNS[0], RUNS[1], Run("upstream", "absent", "")]
    v = parse_judge(judge(outcome="fixed_upstream", size=None, repos=[]), runs, PB)
    assert labels_for(v) == {"confirmed", "size:S", "repo:polars-bio"}


def test_reproduced_needs_a_run_that_showed_the_bug():
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(), [Run("release", "error", ""), Run("master", "error", "")], PB)


def test_reproduced_needs_master_present_not_just_release():
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(), [Run("release", "present", ""), Run("master", "absent", "")], PB)


@pytest.mark.parametrize("upstream", ["present", "error", "unavailable"])
def test_reproduced_does_not_need_upstream(upstream):
    runs = [*RUNS[:2], Run("upstream", upstream, "")]
    assert parse_judge(judge(), runs, PB).outcome == "reproduced"


def test_reproduced_is_refused_when_upstream_has_the_fix():
    runs = [*RUNS[:2], Run("upstream", "absent", "")]
    with pytest.raises(InvalidAnswer, match="upstream"):
        parse_judge(judge(), runs, PB)


@pytest.mark.parametrize("release", ["present", "absent", "error", "unavailable"])
@pytest.mark.parametrize("master", ["present", "absent", "error", "unavailable"])
def test_a_script_that_tests_nothing_is_accepted_with_any_result(release, master):
    runs = [Run("release", release, ""), Run("master", master, "")]
    answer = judge(outcome="script_invalid", size=None, repos=[], summary="never reached the reader")
    v = parse_judge(answer, runs, PB)
    assert (v.outcome, v.summary) == ("script_invalid", "never reached the reader")


@pytest.mark.parametrize("outcome", ["script_invalid", "fixed_in_release"])
@pytest.mark.parametrize("summary", ["", " \n"])
def test_outcomes_that_need_a_reason(outcome, summary):
    runs = [Run("release", "absent", ""), Run("master", "absent", "")]
    with pytest.raises(InvalidAnswer, match="summary"):
        parse_judge(judge(outcome=outcome, size=None, repos=[], summary=summary), runs, PB)


@pytest.mark.parametrize("repo", ["polars-bio", "formats", "functions"])
def test_fixed_in_release(repo):
    runs = [Run("release", "absent", ""), Run("master", "absent", "")]
    v = parse_judge(judge(outcome="fixed_in_release", size=None, repos=[]), runs, repo)
    assert labels_for(v) == {"needs-human"}


@pytest.mark.parametrize("upstream", ["present", "absent", "error", "unavailable"])
def test_fixed_in_release_is_refused_when_upstream_has_the_bug(upstream):
    runs = [Run("release", "absent", ""), Run("master", "absent", ""), Run("upstream", upstream, "")]
    answer = judge(outcome="fixed_in_release", size=None, repos=[])
    if upstream == "present":
        with pytest.raises(InvalidAnswer, match="upstream"):
            parse_judge(answer, runs, PB)
    else:
        assert parse_judge(answer, runs, PB).outcome == "fixed_in_release"


@pytest.mark.parametrize("other", ["present", "error", "unavailable", None])
@pytest.mark.parametrize("target", ["release", "master"])
def test_fixed_in_release_must_agree_with_runs(target, other):
    status = {"release": "absent", "master": "absent"} | {target: other}
    runs = [Run(t, s, "") for t, s in status.items() if s]
    with pytest.raises(InvalidAnswer, match="fixed_in_release"):
        parse_judge(judge(outcome="fixed_in_release", size=None, repos=[]), runs, PB)


def test_fixed_on_master():
    runs = [Run("release", "present", ""), Run("master", "absent", "")]
    v = parse_judge(judge(outcome="fixed_on_master", size=None, repos=[]), runs, PB)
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
        parse_judge(judge(outcome="fixed_on_master", size=None, repos=[]), runs, PB)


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
        parse_judge(judge(outcome="fixed_upstream"), runs, PB)


def test_not_reproduced_gives_needs_info():
    runs = [Run("release", "absent", ""), Run("master", "absent", "")]
    v = parse_judge(judge(outcome="not_reproduced", size=None, repos=[], missing=["input file"]), runs, PB)
    assert labels_for(v) == {"needs-info"}


def test_not_reproduced_is_refused_when_master_shows_the_bug():
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(outcome="not_reproduced", size=None, repos=[]), RUNS, PB)


@pytest.mark.parametrize("release", ["present", "absent", "error", "unavailable"])
@pytest.mark.parametrize("master", ["error", "unavailable", None])
def test_not_reproduced_is_refused_when_master_gave_no_answer(release, master):
    runs = [Run("release", release, "")] + ([Run("master", master, "")] if master else [])
    with pytest.raises(InvalidAnswer, match="master"):
        parse_judge(judge(outcome="not_reproduced", size=None, repos=[]), runs, PB)


def test_not_reproduced_is_refused_when_the_release_shows_the_bug():
    runs = [Run("release", "present", ""), Run("master", "absent", "")]
    with pytest.raises(InvalidAnswer, match="release"):
        parse_judge(judge(outcome="not_reproduced", size=None, repos=[]), runs, PB)


@pytest.mark.parametrize("release", ["absent", "error", "unavailable"])
def test_not_reproduced_does_not_need_the_release(release):
    runs = [Run("release", release, ""), Run("master", "absent", "")]
    v = parse_judge(judge(outcome="not_reproduced", size=None, repos=[]), runs, PB)
    assert labels_for(v) == {"needs-info"}


@pytest.mark.parametrize("upstream", ["present", "absent", "error", "unavailable"])
def test_not_reproduced_does_not_depend_on_upstream(upstream):
    runs = [Run("release", "absent", ""), Run("master", "absent", ""), Run("upstream", upstream, "")]
    v = parse_judge(judge(outcome="not_reproduced", size=None, repos=[]), runs, PB)
    assert labels_for(v) == {"needs-info"}


OTHERS = ["intended", "duplicate", "needs_private_or_large_data", "other_os", "not_a_bug"]


@pytest.mark.parametrize("status", ["error", "unavailable"])
@pytest.mark.parametrize("outcome", OTHERS)
def test_other_outcomes_do_not_depend_on_the_runs(outcome, status):
    runs = [Run(t, status, "") for t in ("release", "master", "upstream")]
    assert parse_judge(judge(outcome=outcome, size=None, repos=[]), runs, PB).outcome == outcome


@pytest.mark.parametrize("outcome", ["intended", "duplicate", "needs_private_or_large_data", "other_os"])
def test_outcomes_for_the_maintainer(outcome):
    v = parse_judge(judge(outcome=outcome, size=None, repos=[]), RUNS, PB)
    assert labels_for(v) == {"needs-human"}


@pytest.mark.parametrize("outcome", ["intended", "duplicate", "needs_private_or_large_data", "other_os"])
def test_maintainer_outcomes_never_label_size_or_repos(outcome):
    v = parse_judge(judge(outcome=outcome, size="XL", repos=["formats"]), RUNS, PB)
    assert labels_for(v) == {"needs-human"}


def test_duplicate_keeps_the_issue_number():
    v = parse_judge(judge(outcome="duplicate", size=None, repos=[], duplicate_of=12), RUNS, PB)
    assert v.duplicate_of == 12


def test_not_a_bug_has_no_labels():
    v = parse_judge(judge(outcome="not_a_bug", size=None, repos=[]), [], PB)
    assert labels_for(v) == frozenset()


@pytest.mark.parametrize(
    "bad",
    [
        dict(size="XXL"),
        dict(repos=["noodles"]),
        dict(outcome="approved"),
        dict(size=None),
        dict(repos=[]),
        dict(summary="a" * 801),
        dict(summary="token sk-ant-oat01-abc"),
        dict(summary="ghs_" + "a" * 36),
        dict(summary="ghp_x"),
        dict(summary="gho_x"),
        dict(summary="github_pat_x"),
        dict(cause="one long text"),
        dict(cause=["a"] * 5),
        dict(cause=["a" * 401]),
        dict(cause=["a", "`ghp_x`"]),
        dict(fix=["a"] * 4),
        dict(fix=["a" * 401]),
        dict(fix=["a", "`ghp_x`"]),
        dict(related=[1, 2, 3, 4]),
        dict(related=[0]),
        dict(related=[1.0]),
        dict(related=[True]),
        dict(related=["1"]),
        dict(related=[10**9]),
        dict(missing=["see ghp_abc"]),
        dict(missing=["a"] * 11),
        dict(missing=["a" * 401]),
        dict(repos=["formats", "formats"]),
        dict(duplicate_of="12"),
        dict(extra=1),
    ],
)
def test_rejected_answers(bad):
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(**bad), RUNS, PB)


# The renderer takes these characters out, and the token would be whole again.
@pytest.mark.parametrize("hidden", ["\u200b", "\u2060", "\ufeff", "\u202e", "\u00ad", "\x00", "\x1b"])
@pytest.mark.parametrize("around", ["{}", "see `{}`"])
def test_a_token_with_invisible_characters_is_refused(hidden, around):
    text = around.format(f"gh{hidden}p{hidden}_abc")
    for change in (dict(summary=text), dict(cause=[text]), dict(fix=[text]), dict(missing=[text])):
        with pytest.raises(InvalidAnswer, match="token"):
            parse_judge(judge(**change), RUNS, PB)
    for change in (dict(script=text), dict(missing=[text]), dict(LARGE, reason=text)):
        with pytest.raises(InvalidAnswer, match="token"):
            parse_read(read(**change), PB)


REAL = "ghs_" + "a1B2" * 9


@pytest.mark.parametrize(
    "text",
    [
        *(f"{before}ghs_x" for before in ("", " ", "=", ":", '"', "'", "`", "/", "(", "\n", "_", "-", ".")),
        "https://x-access-token:ghs_x@github.com/a/b",
        "https://example.com/?token=ghs_x",
        "GH_TOKEN_ghp_x",
        "ghu_x", "ghr_x",
        "my_sk-ant-x",
        # A letter or digit before something as long as a real token.
        f"https://example.com/?url=%3D{REAL}",
        f"token\\n{REAL}",
        f"x{REAL}",
        "xghs_123456_eyJhbGciOi",
        "xgithub_pat_" + "11ABCDEFG_" * 4,
        "xsk-ant-oat01-" + "Ab-_" * 10,
    ],
)  # fmt: skip
def test_tokens(text):
    with pytest.raises(InvalidAnswer, match="token"):
        parse_judge(judge(summary=text), RUNS, PB)


@pytest.mark.parametrize(
    "text",
    ["highs_list", "`highs_and_lows_of_the_interval_tree_in_order`", "weighs_2", "9ghp_x", "task-ant-colony",
     "ghs", "gh_s_"],
)  # fmt: skip
def test_words_that_are_no_tokens(text):
    assert parse_judge(judge(summary=text), RUNS, PB).summary == text


def test_invisible_characters_alone_are_no_reason_to_refuse():
    assert parse_judge(judge(summary="a\u200bb"), RUNS, PB).summary == "a\u200bb"


PARTS = dict(cause=["a", "b"], fix=["c"], related=[7, 9, 7])


@pytest.mark.parametrize(
    "outcome, results",
    [
        ("reproduced", ("present", "present", "present")),
        ("fixed_on_master", ("present", "absent", "absent")),
        ("fixed_in_release", ("absent", "absent", "absent")),
        ("fixed_upstream", ("present", "present", "absent")),
    ],
)
def test_a_bug_has_a_cause_a_fix_and_related_issues(outcome, results):
    runs = [Run(r.target, status, "") for r, status in zip(RUNS, results, strict=True)]
    v = parse_judge(judge(outcome=outcome, **PARTS), runs, PB)
    assert (v.cause, v.fix, v.related) == (("a", "b"), ("c",), (7, 9))


@pytest.mark.parametrize(
    "outcome",
    ["not_reproduced", "intended", "duplicate", "needs_private_or_large_data", "other_os",
     "not_a_bug", "script_invalid"],
)  # fmt: skip
def test_the_other_outcomes_have_only_a_summary(outcome):
    """Nothing is lost for a part too many: it is left out."""
    runs = [Run("release", "absent", ""), Run("master", "absent", "")]
    v = parse_judge(judge(outcome=outcome, **PARTS), runs, PB)
    assert (v.summary, v.cause, v.fix, v.related) == ("x", (), (), ())
    with pytest.raises(InvalidAnswer):  # it would still be in the artifacts
        parse_judge(judge(outcome=outcome, cause=["ghp_x"]), runs, PB)


def test_missing_field_is_rejected():
    raw = json.loads(judge())
    del raw["summary"]
    with pytest.raises(InvalidAnswer):
        parse_judge(json.dumps(raw), RUNS, PB)


@pytest.mark.parametrize("raw", ["", "not json", "[]", "null", "3", '"x"', "{", "[" * 100000])
def test_not_a_json_object_is_invalid_answer(raw):
    with pytest.raises(InvalidAnswer):
        parse_judge(raw, RUNS, PB)
    with pytest.raises(InvalidAnswer):
        parse_read(raw, PB)


def test_error_message_does_not_echo_the_rejected_text():
    secret = "sk-ant-oat01-SECRETVALUE"
    for raw, fn in [
        (judge(summary=secret), lambda r: parse_judge(r, RUNS, PB)),
        (judge(cause=[secret]), lambda r: parse_judge(r, RUNS, PB)),
        (judge(fix=[secret]), lambda r: parse_judge(r, RUNS, PB)),
        (judge(size=secret), lambda r: parse_judge(r, RUNS, PB)),
        (judge(outcome=secret), lambda r: parse_judge(r, RUNS, PB)),
        (read(script=secret), lambda r: parse_read(r, PB)),
        (read(kind=secret), lambda r: parse_read(r, PB)),
        (read(script="ok", missing=[secret]), lambda r: parse_read(r, PB)),
        ("{" + secret, lambda r: parse_read(r, PB)),
    ]:
        with pytest.raises(InvalidAnswer) as e:
            fn(raw)
        assert "SECRETVALUE" not in str(e.value)
        assert "SECRETVALUE" not in repr(e.value)


def test_thin_report_has_no_script():
    r = parse_read(json.dumps(dict(kind="too_thin", script="", repeat=1, missing=["input file"], crate=None, reason=None)), PB)
    assert r.kind == "too_thin"
    assert r.missing == ("input file",)


def test_bug_read():
    r = parse_read(read(repeat=3, missing=["x"]), PB)
    assert r == ReadResult("bug", "print(1)", 3, ("x",), None)


def test_bug_with_empty_script_is_rejected():
    for script in ["", "  \n"]:
        with pytest.raises(InvalidAnswer):
            parse_read(read(script=script), PB)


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
        dict(missing=["a" * 401]),
        dict(extra=1),
    ],
)
def test_rejected_reads(bad):
    with pytest.raises(InvalidAnswer):
        parse_read(read(**bad), PB)


def test_script_at_the_limit_is_accepted():
    assert len(parse_read(read(script="a" * 20000), PB).script) == 20000


def test_tokens_are_found_case_insensitively():
    with pytest.raises(InvalidAnswer):
        parse_read(read(script="GHP_abc"), PB)


def test_verdict_without_run_for_a_thin_report():
    r = ReadResult("too_thin", "", 1, ("input file", "version"), None)
    v = verdict_without_run(r)
    assert v == Verdict("not_reproduced", None, (), "", ("input file", "version"), None)
    assert labels_for(v) == {"needs-info"}


def test_verdict_without_run_for_not_a_bug():
    v = verdict_without_run(ReadResult("not_a_bug", "", 1, (), None))
    assert v.outcome == "not_a_bug"
    assert labels_for(v) == frozenset()


def test_verdict_without_run_for_a_bug_is_none():
    assert verdict_without_run(ReadResult("bug", "x", 1, (), None)) is None


LARGE = dict(kind="needs_private_or_large_data", script="")


def test_a_report_that_needs_private_or_large_data():
    r = parse_read(read(**LARGE, reason="It needs a file of 40 GB."), PB)
    v = verdict_without_run(r)
    expected = ("needs_private_or_large_data", None, (), "It needs a file of 40 GB.", (), None)
    assert v == Verdict(*expected)
    assert labels_for(v) == {"needs-human"}


@pytest.mark.parametrize("reason", [None, "", " \n", "a" * 1501, "see ghp_abc", "\ud800", 3])
def test_a_bad_reason_is_refused(reason):
    with pytest.raises(InvalidAnswer):
        parse_read(read(**LARGE, reason=reason), PB)


@pytest.mark.parametrize("kind", ["bug", "not_a_bug", "too_thin"])
def test_only_this_kind_has_a_reason(kind):
    with pytest.raises(InvalidAnswer, match="reason"):
        parse_read(read(kind=kind, missing=["x"], reason="x"), PB)


def test_the_reason_is_never_left_out():
    raw = json.loads(read())
    del raw["reason"]
    with pytest.raises(InvalidAnswer):
        parse_read(json.dumps(raw), PB)


def test_types_are_frozen():
    with pytest.raises(Exception):
        Run("release", "present", "").status = "absent"


@pytest.mark.parametrize("value", ["1.0", "3.0", "50.0", "1e0"])
def test_float_repeat_is_refused(value):
    with pytest.raises(InvalidAnswer):
        parse_read(read().replace('"repeat": 1', f'"repeat": {value}'), PB)


def test_repeat_is_a_real_int():
    assert type(parse_read(read(repeat=2), PB).repeat) is int


@pytest.mark.parametrize("value", ["12.0", "1e1"])
def test_float_duplicate_of_is_refused(value):
    raw = judge(outcome="duplicate", size=None, repos=[], duplicate_of=0).replace('"duplicate_of": 0', f'"duplicate_of": {value}')
    with pytest.raises(InvalidAnswer):
        parse_judge(raw, RUNS, PB)


def test_duplicate_run_targets_are_a_caller_error():
    runs = [Run("release", "present", ""), Run("master", "present", ""), Run("master", "absent", "")]
    with pytest.raises(ValueError) as e:
        parse_judge(judge(), runs, PB)
    assert not isinstance(e.value, InvalidAnswer)


@pytest.mark.parametrize("text", ["\ud800", "a\udfffb"])
def test_lone_surrogates_are_refused(text):
    # json.dumps escapes them as \ud800, which json.loads turns back into a lone surrogate
    with pytest.raises(InvalidAnswer):
        parse_read(read(script=text), PB)
    with pytest.raises(InvalidAnswer):
        parse_read(read(missing=[text]), PB)
    for change in (dict(summary=text), dict(cause=[text]), dict(fix=[text])):
        with pytest.raises(InvalidAnswer):
            parse_judge(judge(**change), RUNS, PB)
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(missing=[text]), RUNS, PB)


def test_a_valid_surrogate_pair_is_accepted():
    assert parse_read(read(script="\U0001f600"), PB).script == "\U0001f600"


def test_too_thin_without_anything_missing_is_refused():
    with pytest.raises(InvalidAnswer):
        parse_read(read(kind="too_thin", script="", missing=[]), PB)


# --- the repo the issue was reported in ---

FMT, FUN = "formats", "functions"


def fixed_upstream_runs(upstream="absent"):
    return [RUNS[0], RUNS[1], Run("upstream", upstream, "")]


@pytest.mark.parametrize("repo, crate", [(FMT, "bio-format-bed"), (FUN, "bio-function-vep")])
def test_a_crate_is_read_for_formats_and_functions(repo, crate):
    r = parse_read(read(crate=crate), repo)
    assert r.crate == crate


@pytest.mark.parametrize("repo", [FMT, FUN])
def test_a_bug_in_formats_or_functions_needs_a_crate(repo):
    with pytest.raises(InvalidAnswer):
        parse_read(read(crate=None), repo)


def test_a_polars_bio_bug_with_a_crate_is_refused():
    with pytest.raises(InvalidAnswer):
        parse_read(read(crate="bio-format-bed"), PB)


@pytest.mark.parametrize("repo", [PB, FMT, FUN])
@pytest.mark.parametrize("kind, missing", [("not_a_bug", []), ("too_thin", ["input file"])])
def test_kinds_without_a_run_never_have_a_crate(repo, kind, missing):
    ok = read(kind=kind, script="", missing=missing, crate=None)
    assert parse_read(ok, repo).crate is None
    prefix = {FMT: "bio-format-bed", FUN: "bio-function-vep", PB: "bio-format-bed"}[repo]
    with pytest.raises(InvalidAnswer):
        parse_read(read(kind=kind, script="", missing=missing, crate=prefix), repo)


@pytest.mark.parametrize(
    "repo, crate",
    [
        (FMT, "bio-function-vep"),
        (FUN, "bio-format-bed"),
        (FMT, "bed"),
        (FMT, "bio-format-"),
        (FUN, "bio-function-"),
        (FMT, "bio-format-../x"),
        (FMT, "../bio-format-bed"),
        (FMT, "bio-format-bed/src"),
        (FMT, "bio-format-b\\ed"),
        (FMT, "bio-format-Bed"),
        (FMT, "bio-format-b_d"),
        (FMT, "bio-format-b d"),
        (FMT, "bio-format-bed\n"),
        (FMT, "bio-format-" + "a" * 50),
        (FMT, ""),
        (FMT, "bio-format-b\u00e9d"),
    ],
)
def test_bad_crate_names_are_refused(repo, crate):
    with pytest.raises(InvalidAnswer):
        parse_read(read(crate=crate), repo)


def test_a_crate_name_of_sixty_characters_is_accepted():
    name = "bio-format-" + "a" * 49
    assert len(name) == 60
    assert parse_read(read(crate=name), FMT).crate == name


def test_a_crate_must_be_a_string_or_null():
    with pytest.raises(InvalidAnswer):
        parse_read(read(crate=5), FMT)


def test_crate_is_a_required_field():
    raw = json.loads(read())
    del raw["crate"]
    with pytest.raises(InvalidAnswer):
        parse_read(json.dumps(raw), PB)


@pytest.mark.parametrize("bad", [None, "", "polars_bio", "Formats", "datafusion-bio-formats", "functions "])
def test_an_unknown_issue_repo_is_a_caller_error(bad):
    with pytest.raises(ValueError) as e:
        parse_read(read(), bad)
    assert not isinstance(e.value, InvalidAnswer)
    with pytest.raises(ValueError) as e:
        parse_judge(judge(), RUNS, bad)
    assert not isinstance(e.value, InvalidAnswer)


def test_the_issue_repo_is_required():
    with pytest.raises(TypeError):
        parse_read(read())
    with pytest.raises(TypeError):
        parse_judge(judge(), RUNS)


def test_fixed_upstream_in_functions_is_a_small_functions_change():
    v = parse_judge(judge(outcome="fixed_upstream", size="XL", repos=["formats"]), fixed_upstream_runs(), FUN)
    assert v.size == "S" and v.repos == ("functions",)
    assert labels_for(v) == {"confirmed", "size:S", "repo:functions"}


@pytest.mark.parametrize("upstream", ["present", "error", "unavailable"])
def test_fixed_upstream_in_functions_must_agree_with_runs(upstream):
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(outcome="fixed_upstream"), fixed_upstream_runs(upstream), FUN)


def test_fixed_upstream_in_functions_needs_master_present():
    runs = [RUNS[0], Run("master", "absent", ""), Run("upstream", "absent", "")]
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(outcome="fixed_upstream"), runs, FUN)


@pytest.mark.parametrize(
    "runs",
    [fixed_upstream_runs(), fixed_upstream_runs("unavailable"), [RUNS[0], RUNS[1]]],
)
def test_fixed_upstream_in_formats_is_refused(runs):
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(outcome="fixed_upstream"), runs, FMT)


@pytest.mark.parametrize("issue_repo", [PB, FMT, FUN])
def test_a_confirmed_bug_may_name_any_repo(issue_repo):
    v = parse_judge(judge(size="L", repos=["polars-bio", "formats", "functions"]), RUNS, issue_repo)
    assert labels_for(v) == {"confirmed", "size:L", "repo:polars-bio", "repo:formats", "repo:functions"}


@pytest.mark.parametrize("repo", [FMT, FUN])
def test_the_other_outcomes_do_not_depend_on_the_repo(repo):
    runs = [Run("release", "present", ""), Run("master", "absent", "")]
    v = parse_judge(judge(outcome="fixed_on_master", size=None, repos=[]), runs, repo)
    assert labels_for(v) == {"confirmed", "fixed-on-master"}
    with pytest.raises(InvalidAnswer):
        parse_judge(judge(outcome="not_reproduced", size=None, repos=[]), RUNS, repo)


# --- feature requests ---


def runs_of(release="absent", master="absent", upstream="unavailable"):
    return [Run("release", release, ""), Run("master", master, ""), Run("upstream", upstream, "")]


def test_read_accepts_a_feature_with_a_script():
    r = parse_read(read(kind="feature"), PB)
    assert r.kind == "feature" and r.script == "print(1)"
    with pytest.raises(InvalidAnswer, match="empty"):
        parse_read(read(kind="feature", script="  "), PB)


@pytest.mark.parametrize("repo,crate", [("formats", "bio-format-bam"), ("functions", "bio-function-x")])
def test_a_feature_in_formats_or_functions_needs_a_crate(repo, crate):
    assert parse_read(read(kind="feature", crate=crate), repo).crate == crate
    with pytest.raises(InvalidAnswer):
        parse_read(read(kind="feature"), repo)


@pytest.mark.parametrize("release", ["absent", "present"])
def test_feature_exists_needs_the_feature_working_on_master(release):
    v = parse_judge(
        judge(outcome="feature_exists", size=None, repos=[]), runs_of(release=release), PB, kind="feature"
    )
    assert v.outcome == "feature_exists"


@pytest.mark.parametrize("master", ["present", "error", "unavailable"])
def test_feature_exists_is_refused_unless_master_ran_clean(master):
    with pytest.raises(InvalidAnswer):
        parse_judge(
            judge(outcome="feature_exists", size=None, repos=[]),
            runs_of(master=master),
            PB,
            kind="feature",
        )


@pytest.mark.parametrize("upstream", ["present", "unavailable"])
def test_feature_new_needs_master_present_and_a_size_and_repos(upstream):
    answer = judge(outcome="feature_new", size="M", repos=["formats", "polars-bio"])
    runs = runs_of(master="present", upstream=upstream)
    v = parse_judge(answer, runs, PB, kind="feature")
    assert v.outcome == "feature_new" and v.size == "M" and v.repos == ("formats", "polars-bio")


def ended(code, name="run.sh"):
    """The output of a script that ended with this exit code."""
    return f"x\n{name}: the program failed with exit code {code}\n"


def feature_new(output="", size="M", repos=(PB,), **runs):
    found = [replace(r, output=output) if r.target == "master" else r for r in runs_of(**runs)]
    return parse_judge(judge(outcome="feature_new", size=size, repos=list(repos)), found, PB, kind="feature")


WORKS_IN_RELEASE = "contradicts the run on the release"
WORKS_UPSTREAM = "contradicts the run on upstream"
NO_SIZE = "needs a size and at least one repo"


@pytest.mark.parametrize(
    "runs,change,reason",
    [
        (dict(release="present", master="absent"), {}, "42 on master"),
        (dict(release="present", master="unavailable"), {}, "42 on master"),
        (dict(master="present", upstream="absent"), {}, WORKS_UPSTREAM),
        (dict(master="present", upstream="present"), dict(size=None), NO_SIZE),
        (dict(master="present", upstream="present"), dict(repos=[]), NO_SIZE),
        # The script stopped by its own decision. The other rules still hold.
        (dict(release="absent", master="error"), {}, WORKS_IN_RELEASE),
        (dict(release="present", master="error", upstream="absent"), {}, WORKS_UPSTREAM),
        (dict(release="present", master="error"), dict(size=None), NO_SIZE),
        (dict(release="present", master="error"), dict(repos=[]), NO_SIZE),
    ],
)
def test_feature_new_is_refused_otherwise(runs, change, reason):
    with pytest.raises(InvalidAnswer, match=reason):
        feature_new(ended(2), **runs, **change)


@pytest.mark.parametrize("release", ["present", "error", "unavailable"])
@pytest.mark.parametrize("upstream", ["present", "error", "unavailable"])
def test_feature_new_can_come_from_the_source_when_no_script_can_show_it(release, upstream):
    """polars-bio 533 asks for other build flags of the wheels on PyPI."""
    v = feature_new(ended(3), release=release, master="error", upstream=upstream)
    assert labels_for(v) == {"enhancement", "size:M", "repo:polars-bio"}


@pytest.mark.parametrize("name", ["run.sh", "run-rust.sh"])
@pytest.mark.parametrize("code", [2, 3, 100])
def test_feature_new_after_a_script_that_stopped_on_purpose(name, code):
    assert feature_new(ended(code, name), release="present", master="error").outcome == "feature_new"


@pytest.mark.parametrize(
    "output",
    [
        "AttributeError: no such function\n" + ended(1),  # a missing API, or a wrong name for it
        ended(101, "run-rust.sh"),  # a panic
        ended(125),
        ended(139),  # the feature may exist and crash
        ended(1002),
        "run.sh: the install step failed with exit code 2\n",
        "run-rust.sh: the compile step failed with exit code 2\n",
        "run.sh: stopped at the time limit of 1200 seconds\n",
        ended(3) + "run.sh: stopped at the time limit of 1200 seconds\n",
        "run.sh: did not finish\n",
        "",
        # Text of the script before the last line counts for nothing.
        ended(3) + ended(1),
        ended(3) + "x\n",
        "x run.sh: the program failed with exit code 3\n",
    ],
)
def test_feature_new_is_refused_after_a_script_that_failed(output):
    with pytest.raises(InvalidAnswer, match="stop on purpose"):
        feature_new(output, release="present", master="error")


@pytest.mark.parametrize("outcome", ["feature_exists", "feature_new"])
def test_feature_outcomes_only_for_feature_requests(outcome):
    runs = runs_of(master="present" if outcome == "feature_new" else "absent")
    answer = judge(outcome=outcome, size="M", repos=["formats"])
    with pytest.raises(InvalidAnswer, match="feature"):
        parse_judge(answer, runs, PB, kind="bug")
    with pytest.raises(InvalidAnswer, match="feature"):
        parse_judge(answer, runs, PB)


@pytest.mark.parametrize("outcome", ["not_reproduced", "fixed_on_master", "fixed_in_release"])
def test_feature_request_cannot_be_not_reproduced_or_fixed(outcome):
    for runs in (
        runs_of("present", "absent"),
        runs_of("absent", "absent"),
        runs_of("present", "present"),
    ):
        with pytest.raises(InvalidAnswer, match="feature"):
            parse_judge(judge(outcome=outcome, summary="x"), runs, PB, kind="feature")


def test_feature_request_can_be_reproduced_as_a_bug():
    v = parse_judge(
        judge(size="S", repos=["polars-bio"]), runs_of(master="present"), PB, kind="feature"
    )
    assert v.outcome == "reproduced"
    assert labels_for(v) == {"confirmed", "size:S", "repo:polars-bio"}


PROBE = "x\nrun-rust.sh: the program does not compile, because an item that it calls does not exist\n"


def test_a_compile_probe_cannot_be_reproduced_but_a_crash_can():
    runs = [Run("release", "absent", ""), Run("master", "present", PROBE), Run("upstream", "unavailable", "")]
    with pytest.raises(InvalidAnswer, match="script_invalid"):
        parse_judge(judge(size="S", repos=["formats"]), runs, PB, kind="feature")
    v = parse_judge(judge(outcome="feature_new", size="L", repos=["formats"]), runs, PB, kind="feature")
    assert v.outcome == "feature_new"
    runs[1] = Run("master", "present", "panicked at x\n")
    assert parse_judge(judge(size="S", repos=["formats"]), runs, PB, kind="feature").outcome == "reproduced"
    # a bug is not touched by the line
    runs[1] = Run("master", "present", PROBE)
    assert parse_judge(judge(size="S", repos=["formats"]), runs, PB).outcome == "reproduced"


def test_labels_of_feature_outcomes():
    exists = parse_judge(
        judge(outcome="feature_exists", size=None, repos=[]), runs_of(), PB, kind="feature"
    )
    assert labels_for(exists) == {"needs-human"}
    new = parse_judge(
        judge(outcome="feature_new", size="L", repos=["formats", "polars-bio"]),
        runs_of(master="present"),
        PB,
        kind="feature",
    )
    assert labels_for(new) == {"enhancement", "size:L", "repo:formats", "repo:polars-bio"}


def test_feature_new_keeps_the_fix_points():
    v = parse_judge(
        judge(
            outcome="feature_new",
            size="M",
            repos=["formats"],
            cause=["no reader"],
            fix=["add the reader"],
            related=[7, 7, 9],
        ),
        runs_of(master="present"),
        PB,
        kind="feature",
    )
    assert (v.cause, v.fix, v.related) == (("no reader",), ("add the reader",), (7, 9))


@pytest.mark.parametrize("outcome", sorted(set(get_args(Outcome)) - {"script_invalid"}))
def test_labels_stay_within_the_triage_labels(outcome):
    v = Verdict(outcome, "M", ("polars-bio", "formats", "functions"), "x", (), None)
    try:
        labels = labels_for(v)
    except ValueError:
        return  # an outcome that is never published
    assert labels <= TRIAGE_LABELS
