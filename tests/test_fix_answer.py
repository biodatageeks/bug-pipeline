import json
import re
from pathlib import Path

import pytest

from bugpipe.fix_answer import FixAnswer, NewTest, PrText, Reply, check_set, free_text, parse_fix, render_pr_body
from bugpipe.patch import PROTECTED, PatchFacts, TooLarge
from bugpipe.verdict import InvalidAnswer

ROOT = Path(__file__).resolve().parents[1]
ALL = frozenset({"polars-bio", "formats", "functions"})
NONE = frozenset()
RUST = dict(
    repo="formats", kind="rust", crate="bio-format-bed",
    file="datafusion/bio-format-bed/tests/end_test.rs", name="end_is_exclusive",
)  # fmt: skip
PYTHON = dict(
    repo="polars-bio", kind="python", crate=None, file="tests/test_issue_538.py", name="test_end"
)
PR = dict(title="fix(bed): keep the end as it is", problem="The end is wrong.", changes=["It stays."])


def fix(**kw):
    base = dict(
        prs={"formats": PR, "polars-bio": PR}, tests=[RUST, PYTHON], siblings=[], replies=[], give_up=None
    )
    return json.dumps(base | kw)


def give_up(**kw):
    return fix(**(dict(prs={}, tests=[], give_up="It changes the public API.") | kw))


def test_a_fix():
    answer = parse_fix(fix(siblings=["`scan_gff` does the same"]), ALL, NONE)
    text = PrText("fix(bed): keep the end as it is", "The end is wrong.", ("It stays.",))
    assert answer == FixAnswer(
        prs={"formats": text, "polars-bio": text},
        tests=(
            NewTest("formats", "rust", "bio-format-bed", RUST["file"], "end_is_exclusive"),
            NewTest("polars-bio", "python", None, "tests/test_issue_538.py", "test_end"),
        ),
        siblings=("`scan_gff` does the same",),
        replies=(),
        give_up=None,
    )


def test_give_up():
    answer = parse_fix(give_up(), ALL, frozenset({"claude-1"}))
    assert answer.give_up == "It changes the public API." and not answer.prs and not answer.tests


@pytest.mark.parametrize("bad", [dict(prs={"formats": PR}), dict(tests=[RUST]), dict(give_up=" ")])
def test_give_up_stands_alone(bad):
    with pytest.raises(InvalidAnswer, match="give_up"):
        parse_fix(give_up(**bad), ALL, NONE)


@pytest.mark.parametrize("bad", [dict(prs={}), dict(tests=[])])
def test_a_fix_has_a_pr_and_a_test(bad):
    with pytest.raises(InvalidAnswer):
        parse_fix(fix(**bad), ALL, NONE)


def test_unknown_repos():
    with pytest.raises(InvalidAnswer):
        parse_fix(fix(prs={"vepyr": PR}), ALL, NONE)
    with pytest.raises(InvalidAnswer, match="repo"):
        parse_fix(fix(), frozenset({"polars-bio"}), NONE)
    with pytest.raises(InvalidAnswer, match="repo"):  # a test in a repo without a PR
        parse_fix(fix(prs={"formats": PR}), ALL, NONE)


# --- replies ---

FINDINGS = frozenset({"claude-1", "codex-3141592653"})


def reply(id="claude-1", status="fixed", reason="It is done."):
    return dict(id=id, status=status, reason=reason)


def test_replies():
    replies = [reply(), reply("codex-3141592653", "disputed", "The file format says so.")]
    answer = parse_fix(fix(replies=replies), ALL, FINDINGS)
    assert answer.replies == (
        Reply("claude-1", "fixed", "It is done."),
        Reply("codex-3141592653", "disputed", "The file format says so."),
    )


@pytest.mark.parametrize(
    "replies",
    [
        [reply()],  # one is missing
        [reply(), reply("codex-3141592653"), reply("claude-2")],
        [reply(), reply("codex-3141592653"), reply()],
        [reply(), reply("codex-3141592653", "withdrawn")],
        [reply(), reply("codex-3141592653", "disputed", " ")],
    ],
)
def test_wrong_replies(replies):
    with pytest.raises(InvalidAnswer):
        parse_fix(fix(replies=replies), ALL, FINDINGS)


def test_a_reply_without_findings():
    with pytest.raises(InvalidAnswer, match="finding"):
        parse_fix(fix(replies=[reply()]), ALL, NONE)


# --- titles ---


@pytest.mark.parametrize(
    "title",
    [
        "", " ", "a" * 71, "two\nlines", "two\u2028lines", "tab\there", "zero\u200bwidth", " space",
        "fixes #12", "fix: closes biodatageeks/polars-bio#12", "fix GH-12",
        "fix: see https://example.com", "thanks @somebody",
        "fix: x [skip ci]", "fix: x [CI skip]", "fix: x [no ci]", "fix: x [skip actions]",
        "fix: # in names", "fix(bed): x <!-- bug-pipeline:triage -->", "fix: <img src=x>", "fix: a & b",
        "fix: a \\ b", "fix: $x$", "fix: *bold*", "fix: [link](x)", "fix: naïve",
    ],
)  # fmt: skip
def test_wrong_titles(title):
    with pytest.raises(InvalidAnswer, match="title"):
        parse_fix(fix(prs={"formats": PR | {"title": title}, "polars-bio": PR}), ALL, NONE)


@pytest.mark.parametrize(
    "title",
    ["a" * 70, "fix(vcf): read `INFO` keys without a value", "fix(bed)!: keep 0-based, half-open ends",
     "fix: don't drop C++ names/paths_like_this", "fix(vcf): keep MAPQ=0 reads", 'fix(vcf): read "." in INFO',
     "fix(gff): 50% of rows were lost", "fix(ranges): nearest; ties"],
)  # fmt: skip
def test_titles(title):
    answer = parse_fix(fix(prs={"formats": PR | {"title": title}, "polars-bio": PR}), ALL, NONE)
    assert answer.prs["formats"].title == title


# --- tests ---


@pytest.mark.parametrize(
    "bad",
    [
        RUST | dict(kind="python"),
        RUST | dict(crate=None),
        RUST | dict(crate="bio-format-vcf"),  # not the crate of the file
        RUST | dict(crate="../bio-format-bed"),
        RUST | dict(crate="bio-function-bed", file="datafusion/bio-function-bed/tests/x.rs"),
        RUST | dict(file="datafusion/bio-format-bed/src/lib.rs"),
        RUST | dict(file="datafusion/bio-format-bed/tests/sub/x.rs"),
        RUST | dict(file="datafusion/bio-format-bed/tests/../src/x.rs"),
        RUST | dict(file="datafusion/bio-format-bed/tests/x.rs\n"),
        RUST | dict(file="datafusion/bio-format-bed/tests/-x.rs"),
        RUST | dict(name="--ignored"),
        RUST | dict(name="a b"),
        RUST | dict(name="a\n"),
        RUST | dict(name=""),
        PYTHON | dict(kind="rust"),
        PYTHON | dict(crate="bio-format-bed"),
        PYTHON | dict(file="test_x.py"),
        PYTHON | dict(file="tests/helper.py"),
        PYTHON | dict(file="tests/conftest.py"),
        PYTHON | dict(file="tests/../test_x.py"),
        PYTHON | dict(file="/tests/test_x.py"),
        PYTHON | dict(name="end"),
        PYTHON | dict(name="test_end[$(id)]"),
        PYTHON | dict(name="test_end[1]"),
        RUST | dict(name="case[1]"),
        PYTHON | dict(name="test_end or test_x"),
    ],
)
def test_wrong_tests(bad):
    with pytest.raises(InvalidAnswer):
        parse_fix(fix(tests=[bad]), ALL, NONE)


@pytest.mark.parametrize(
    "good",
    [
        RUST | dict(name="module::end_is_exclusive"),
        RUST | dict(name="end_is_exclusive::case_1_empty"),
        PYTHON | dict(name="TestEnd::test_end"),
        PYTHON | dict(file="tests/io/test_x.py"),
        dict(repo="functions", kind="rust", crate="bio-function-ranges",
             file="datafusion/bio-function-ranges/tests/x.rs", name="x"),
    ],
)  # fmt: skip
def test_more_tests(good):
    prs = {good["repo"]: PR}
    (found,) = parse_fix(fix(prs=prs, tests=[good]), ALL, NONE).tests
    assert found == NewTest(**good)


def test_the_same_test_twice():
    with pytest.raises(InvalidAnswer, match="twice"):
        parse_fix(fix(tests=[RUST, PYTHON, RUST]), ALL, NONE)


# --- hostile text ---

TOKEN = "ghs_" + "a1B2" * 9


@pytest.mark.parametrize(
    "bad",
    [
        dict(prs={"formats": PR | dict(title=TOKEN)}),
        dict(prs={"formats": PR | dict(problem=f"see {TOKEN}")}),
        dict(prs={"formats": PR | dict(changes=["a", f"`{TOKEN}`"])}),
        dict(siblings=["a", "g\u200bhp_x"]),
        dict(tests=[RUST | dict(name=TOKEN)]),
        dict(tests=[PYTHON | dict(file=f"tests/test_{TOKEN}.py")]),
        dict(replies=[reply(reason=TOKEN)]),
        dict(replies=[reply(id=TOKEN)]),
        dict(prs={}, tests=[], give_up=f"because of {TOKEN}"),
        dict(siblings=["\ud800"]),
    ],
)
def test_tokens_in_any_text(bad):
    with pytest.raises(InvalidAnswer) as e:
        parse_fix(fix(**bad), ALL, frozenset({"claude-1"}))
    assert TOKEN not in str(e.value) and "a1B2" not in str(e.value)


@pytest.mark.parametrize("raw", ["", "[]", "null", "{", "{}", "[" * 100_000])
def test_not_an_answer(raw):
    with pytest.raises(InvalidAnswer):
        parse_fix(raw, ALL, NONE)


@pytest.mark.parametrize(
    "bad",
    [
        dict(extra=1),
        dict(siblings=["a"] * 11),
        dict(siblings=["a" * 401]),
        dict(prs={"formats": PR | dict(extra=1)}),
        dict(prs={"formats": PR | dict(problem="a" * 801)}),
        dict(prs={"formats": PR | dict(changes=[])}),
        dict(prs={"formats": PR | dict(changes=["a"] * 6)}),
        dict(tests=[RUST] * 11),
    ],
)
def test_the_schema(bad):
    with pytest.raises(InvalidAnswer, match="schema"):
        parse_fix(fix(**bad), ALL, NONE)


# --- the answer against the patches ---

USED = frozenset({"bio-format-bed"})


def facts(repo, files=(), new=(), crates=(), lines=10, only_tests=False):
    return PatchFacts(
        repo, "0" * 40, tuple(files) + tuple(new), frozenset(new), frozenset(crates), lines, only_tests
    )


UPSTREAM = facts("formats", ["datafusion/bio-format-bed/src/lib.rs"], [RUST["file"]], ["bio-format-bed"])
TESTS_ONLY = facts("polars-bio", [], [PYTHON["file"]], lines=0, only_tests=True)
PATCHES = {"formats": UPSTREAM, "polars-bio": TESTS_ONLY}


def test_a_set():
    check_set(parse_fix(fix(), ALL, NONE), PATCHES, "S", USED)


def test_a_fix_in_polars_bio_alone():
    answer = parse_fix(fix(prs={"polars-bio": PR}, tests=[PYTHON]), ALL, NONE)
    check_set(answer, {"polars-bio": facts("polars-bio", ["src/lib.rs"], [PYTHON["file"]])}, "S", USED)


def test_a_fix_in_rust_alone_if_polars_bio_does_not_use_the_crate():
    answer = parse_fix(fix(prs={"formats": PR}, tests=[RUST]), ALL, NONE)
    check_set(answer, {"formats": UPSTREAM}, "S", frozenset())
    with pytest.raises(InvalidAnswer, match="polars-bio"):
        check_set(answer, {"formats": UPSTREAM}, "S", USED)


def test_polars_bio_needs_a_test_of_its_own():
    answer = parse_fix(fix(tests=[RUST]), ALL, NONE)
    with pytest.raises(InvalidAnswer, match="polars-bio"):
        check_set(answer, PATCHES, "S", USED)


def test_give_up_together_with_a_patch():
    answer = parse_fix(give_up(), ALL, NONE)
    check_set(answer, {}, "S", USED)
    with pytest.raises(InvalidAnswer, match="give_up"):
        check_set(answer, {"formats": UPSTREAM}, "S", USED)


def test_every_patch_has_a_pr_and_the_other_way_round():
    answer = parse_fix(fix(), ALL, NONE)
    for patches in ({}, {"formats": UPSTREAM}, PATCHES | {"functions": facts("functions")}):
        with pytest.raises(InvalidAnswer, match="patch"):
            check_set(answer, patches, "S", USED)


def test_a_test_file_that_the_patch_does_not_have():
    answer = parse_fix(fix(), ALL, NONE)
    changed = facts("formats", ["datafusion/bio-format-bed/src/lib.rs", RUST["file"]], crates=["bio-format-bed"])
    with pytest.raises(InvalidAnswer, match="test"):
        check_set(answer, PATCHES | {"formats": facts("formats", ["a"])}, "S", NONE)
    with pytest.raises(InvalidAnswer, match="test"):  # there already: the proof needs a file of its own
        check_set(answer, PATCHES | {"formats": changed}, "S", NONE)


def test_a_set_with_only_tests():
    answer = parse_fix(fix(prs={"polars-bio": PR}, tests=[PYTHON]), ALL, NONE)
    with pytest.raises(InvalidAnswer, match="only"):
        check_set(answer, {"polars-bio": TESTS_ONLY}, "S", USED)
    check_set(answer, {"polars-bio": TESTS_ONLY}, "S", USED, pins_move=True)


def test_the_size_is_that_of_the_whole_set():
    answer = parse_fix(fix(), ALL, NONE)

    def patches(a, b):
        return {
            "formats": facts("formats", [], [RUST["file"]], lines=a),
            "polars-bio": facts("polars-bio", [], [PYTHON["file"]], lines=b),
        }

    check_set(answer, patches(200, 200), "M", NONE)
    with pytest.raises(TooLarge) as e:
        check_set(answer, patches(200, 201), "M", NONE)
    assert (e.value.lines, e.value.needs) == (401, "L")
    # S is a change of the code in one repo.
    check_set(answer, patches(100, 0), "S", NONE)
    with pytest.raises(TooLarge) as e:
        check_set(answer, patches(10, 10), "S", NONE)
    assert e.value.needs == "M"


# --- the prompt ---

PROMPT = (ROOT / "prompts/fix.md").read_text()
SCHEMA = json.loads((ROOT / "schemas/fix.json").read_text())


def test_the_example_in_the_prompt_is_right():
    (example,) = re.findall(r"```json\n(.*?)```", PROMPT, re.S)
    answer = parse_fix(example, ALL, frozenset({"claude-1", "codex-3141592653"}))
    assert set(answer.prs) == {t.repo for t in answer.tests}


def test_the_prompt_names_every_field():
    for field in SCHEMA["properties"]:
        assert f"`{field}`" in PROMPT
    assert SCHEMA["required"] == list(SCHEMA["properties"])


def test_the_prompt_names_the_limits_and_the_protected_files():
    from bugpipe.patch import LIMITS

    assert all(re.search(rf"\b{limit}\b", PROMPT) for limit in LIMITS.values())
    for name in PROTECTED:
        assert f"`{name}" in PROMPT


# --- the texts in a PR ---

# What GitHub would act on: close an issue, link one, or call somebody, also a bot.
CLOSES = re.compile(r"(?i)\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\b\W*(?:[\w.-]+/[\w.-]+)?#\d")
LINK = re.compile(r"(?:[\w.-]+/[\w.-]+)?#\d|(?i:gh-\d)|@[A-Za-z0-9]|https?://")
HOSTILE = [
    "Fixes #12",
    "closes biodatageeks/polars-bio#12",
    "resolved: #3",
    "@codex review",
    "thanks @somebody",
    "`Fixes #12`",
    "`@codex review`",
    "see `closes biodatageeks/polars-bio#12` and `@claude`",
    "GH-12 and https://example.com",
    "<!-- bug-pipeline:triage --> <img src=x onerror=y>",
]


@pytest.mark.parametrize("text", HOSTILE)
def test_free_texts_act_on_nothing(text):
    out = free_text(text, 1000)
    assert not CLOSES.search(out) and not LINK.search(out)
    assert "<" not in out


def test_free_texts_keep_code_spans():
    assert free_text("read `INFO` keys of `scan_vcf`", 1000) == "read `INFO` keys of `scan_vcf`"


def test_a_free_text_is_cut():
    out = free_text("a" * 50, 20)
    assert len(out) <= 20 and out.endswith("\u2026")


def test_the_body_of_a_pr():
    hostile = PR | dict(title="fix(bed): keep the end", problem=HOSTILE[0], changes=HOSTILE[1:6])
    answer = parse_fix(
        fix(prs={"formats": hostile, "polars-bio": PR}, siblings=HOSTILE[6:]), ALL, NONE
    )
    body = render_pr_body(answer, "formats", "biodatageeks/polars-bio#538")
    first, rest = body.split("\n", 1)
    assert first == "For biodatageeks/polars-bio#538"
    assert not CLOSES.search(body) and not LINK.search(rest)
    assert "`end_is_exclusive`" in body and "test_end" not in body  # only the tests of this repo
    assert body.count("\n- ") == len(HOSTILE[1:6]) + 1 + len(HOSTILE[6:])


@pytest.mark.parametrize("issue", ["polars-bio#1", "biodatageeks/polars-bio#x", "a/b#1\nFixes #2", "Fixes #2"])
def test_the_issue_of_a_pr_is_checked(issue):
    with pytest.raises(ValueError):
        render_pr_body(parse_fix(fix(), ALL, NONE), "formats", issue)


def test_the_fix_prompt_explains_a_feature():
    text = " ".join((ROOT / "prompts/fix.md").read_text().split())
    assert "## A feature request" in text
    assert '`"kind": "feature"`' in text and "`case/set.json`" in text
    assert "A public API that the request asks for is allowed" in text
    assert "anything beyond the request needs a maintainer" in text
