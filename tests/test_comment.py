import re

import pytest

from bugpipe.comment import MARKER, render, script_invalid
from bugpipe.verdict import ReadResult, Run, Verdict

PB = "polars-bio"
URL = "https://github.com/biodatageeks/bug-pipeline/actions/runs/1"
READ = ReadResult("bug", "import polars_bio as pb\npb.go()", 1, (), None)
RUNS = [
    Run("release", "present", "boom"),
    Run("master", "present", "boom"),
    Run("upstream", "present", "boom"),
]
ZWSP = "\u200b"
ARTIFACTS = f"the [artifacts of the run]({URL}), kept for 30 days"
OUTCOMES = [
    "reproduced",
    "fixed_in_release",
    "fixed_on_master",
    "fixed_upstream",
    "not_reproduced",
    "intended",
    "duplicate",
    "needs_private_or_large_data",
    "other_os",
    "not_a_bug",
]


def verdict(**kw):
    base = dict(
        outcome="reproduced",
        size="S",
        repos=("formats",),
        cause="x",
        missing=(),
        duplicate_of=None,
    )
    return Verdict(**(base | kw))


def outside_fences(body):
    """The comment with the code fences cut out."""
    return re.sub(r"(`{3,}).*?\1", "", body, flags=re.S)


def test_quoted_text_is_inert():
    body = render(verdict(cause="ping @mwiewior <img src=x> ``` end"), RUNS, READ, URL, PB)
    assert body.startswith(MARKER)
    assert "@mwiewior" not in body and "<img" not in body


def test_needs_info_lists_what_is_missing():
    body = render(verdict(outcome="not_reproduced", missing=("the input file",)), RUNS, READ, URL, PB)
    assert "the input file" in body


def test_long_output_is_cut():
    body = render(verdict(), [Run("master", "present", "y" * 100_000)], READ, URL, PB)
    assert len(body) < 20_000


# --- plain text outside fences ---


@pytest.mark.parametrize(
    "text",
    [
        "[click](http://evil.example)",
        "![x](http://evil.example/a.png)",
        "# heading",
        "**bold** _it_ ~~gone~~",
        "<script>alert(1)</script>",
        "&lt; and &amp;",
        "<!-- hidden -->",
        "$x$ math",
    ],
)
def test_no_formatting_survives(text):
    body = outside_fences(render(verdict(cause=text), RUNS, READ, URL, PB))
    cause_line = next(l for l in body.splitlines() if l.startswith("**Likely cause"))
    cause_line = cause_line.removeprefix("**Likely cause:** ")
    for raw in ("<", ">", "](", "**", "~~"):
        assert raw not in cause_line


def test_existing_entities_are_not_decoded():
    body = render(verdict(cause="&lt;b&gt;"), RUNS, READ, URL, PB)
    assert "&amp;lt;b&amp;gt;" in body


def test_automatic_links_are_broken():
    text = "see http://a.example https://b.example HTTPS://C.example www.d.example ftp://e.example"
    body = outside_fences(render(verdict(cause=text), RUNS, READ, URL, PB))
    cause = next(l for l in body.splitlines() if l.startswith("**Likely cause"))
    assert not re.search(r"(?i)(https?|ftp)://|www\.", cause)


def test_issue_references_and_mentions_are_broken():
    body = render(
        verdict(cause="fixes #123 and owner/repo#45, cc @a and a@b.example", missing=("see #9",)),
        RUNS,
        READ,
        URL,
        PB,
    )
    text = outside_fences(body)
    assert not re.search(r"#\d", text.replace(URL, ""))
    assert not re.search(r"@\w", text)


def test_newlines_cannot_break_out_of_the_paragraph():
    body = render(
        verdict(cause="a\n\n# Title\n\n- item\r\n---\u2028> quote\x0b```\nb"), RUNS, READ, URL, PB
    )
    cause = [l for l in body.splitlines() if l.startswith("**Likely cause")]
    assert len(cause) == 1
    idx = body.splitlines().index(cause[0])
    nxt = body.splitlines()[idx + 1]
    assert nxt == ""  # the paragraph ended on one line


def test_newlines_cannot_break_out_of_a_list_item():
    body = render(
        verdict(outcome="not_reproduced", missing=("a\n\n# Title\n- fake", "b")), RUNS, READ, URL, PB
    )
    items = [l for l in body.splitlines() if l.startswith("- ")]
    assert len(items) == 2
    assert not any(l.startswith("#") for l in body.splitlines())


def test_control_and_bidi_characters_removed_from_plain_text():
    body = render(verdict(cause="a\x00b\x1b[31mc‮d"), RUNS, READ, URL, PB)
    assert "\x00" not in body and "\x1b" not in body and "‮" not in body


# --- code fences ---


def test_script_is_verbatim_in_a_longer_fence():
    script = "x = '@user <b> #1 http://a.example'\n````\nmore"
    body = render(verdict(), RUNS, ReadResult("bug", script, 1, (), None), URL, PB)
    assert "\n`````python\n" + script + "\n`````\n" in body


def test_fence_is_longer_than_any_backtick_run():
    body = render(verdict(), [Run("master", "present", "a ````` b")], READ, URL, PB)
    assert "``````\na ````` b\n``````" in body


def test_run_output_loses_control_codes_and_ansi():
    out = "\x1b[31mred\x1b[0m\x00 ok\r\nline\x07\x1b]0;title\x07 end‮"
    body = render(verdict(), [Run("master", "present", out)], READ, URL, PB)
    assert "red ok\nline end" in body
    assert "\x1b" not in body and "\x00" not in body and "\r" not in body and "‮" not in body


def test_long_output_keeps_the_end_and_says_so():
    out = "START-MARK " + "y" * 50_000 + " ERROR-AT-THE-END"
    body = render(verdict(), [Run("master", "present", out)], READ, URL, PB)
    assert "ERROR-AT-THE-END" in body and "START-MARK" not in body
    assert f"The start is in {ARTIFACTS}." in body


def test_long_script_is_cut_and_says_so():
    script = "BEGIN " + "z" * 20_000
    body = render(verdict(), RUNS, ReadResult("bug", script, 1, (), None), URL, PB)
    assert "BEGIN " in body
    assert "z" * 8_001 not in body
    assert f"The rest is in {ARTIFACTS}." in body
    assert "run log" not in body.replace(f"Details: [run log]({URL})", "")


def test_other_text_that_was_cut_is_in_the_artifacts_too():
    v = verdict(outcome="not_reproduced", cause="&" * 1_500, missing=("&" * 300,) * 10)
    body = render(v, RUNS, READ, URL, PB)
    assert f" (shortened; the full text is in {ARTIFACTS})" in body
    assert f"The list was shortened; the full text is in {ARTIFACTS}." in body
    assert "run log" not in body.replace(f"Details: [run log]({URL})", "")


# --- layout ---


def test_table_uses_words():
    runs = [
        Run("release", "present", ""),
        Run("master", "absent", ""),
        Run("upstream", "error", ""),
    ]
    body = render(verdict(), runs, READ, URL, PB)
    for w in (
        "latest release",
        "current master",
        "master with the newest upstream code",
        "bug present",
        "bug not present",
        "script failed",
    ):
        assert w in body
    assert "unavailable" not in body
    assert "not available" in render(verdict(), [Run("master", "unavailable", "")], READ, URL, PB)


def test_no_runs_means_no_table():
    body = render(verdict(), [], READ, URL, PB)
    assert "|" not in body


def test_empty_cause_and_script_are_left_out():
    body = render(verdict(cause="  "), [], ReadResult("bug", "", 1, (), None), URL, PB)
    assert "Likely cause" not in body
    assert "<details>" not in body


def test_output_is_shown_next_to_the_script():
    body = render(verdict(), RUNS, READ, URL, PB)
    details = body[body.index("<details>") : body.index("</details>")]
    assert "pb.go()" in details and details.count("boom") == 3


def test_outputs_without_script_still_shown_and_empty_outputs_not():
    runs = [Run("release", "present", ""), Run("master", "present", "only-master")]
    body = render(verdict(), runs, ReadResult("bug", "", 1, (), None), URL, PB)
    assert "only-master" in body
    assert "<details>" in body
    assert body.count("```") == 2


def test_ends_with_run_link_and_disclaimer():
    body = render(verdict(), RUNS, READ, URL, PB)
    assert URL in body
    assert body.rstrip().endswith("Written by an automated agent. A maintainer makes the final decision.")


# --- opening sentence ---


def opening(**kw):
    body = render(verdict(**kw), [], ReadResult("bug", "", 1, (), None), URL, PB)
    return body.split("\n\n")[1]


def test_every_outcome_has_its_own_sentence():
    sentences = {o: opening(outcome=o) for o in OUTCOMES}
    assert len(set(sentences.values())) == len(OUTCOMES)


def test_unknown_outcome_raises():
    with pytest.raises(ValueError):
        render(verdict(outcome="whatever"), RUNS, READ, URL, PB)


def test_reproduced_names_size_and_repo():
    s = opening(size="M", repos=("formats", "polars-bio"))
    assert "size M" in s and "polars-bio" in s and "datafusion-bio-formats" in s


def test_fixed_on_master_and_upstream_wording():
    assert "next release" in opening(outcome="fixed_on_master")
    s = opening(outcome="fixed_upstream")
    assert "newer version" in s and "polars-bio" in s and "update" in s


def test_duplicate_links_the_issue_and_may_lack_one():
    assert "#42" in opening(outcome="duplicate", duplicate_of=42)
    assert "duplicate" in opening(outcome="duplicate", duplicate_of=None)


def test_no_promises():
    for o in OUTCOMES:
        s = opening(outcome=o).lower()
        assert "will be fixed" not in s and "within" not in s


# --- size of the whole comment ---


@pytest.mark.parametrize("ch", ["&", "#", "`", "<", "@", "_", "a"])
def test_worst_case_stays_under_the_limit(ch):
    nasty = ch * 20_000
    v = verdict(outcome="not_reproduced", cause=ch * 1_500, missing=tuple(ch * 300 for _ in range(10)))
    runs = [Run(t, "present", nasty) for t in ("release", "master", "upstream")]
    for script in (nasty, "`" * 8_000, "``a" * 6_000):
        read = ReadResult("bug", script, 50, (), None)
        body = render(v, runs, read, URL, PB, last_reply=10**18)
        assert len(body) < 20_000


def test_realistic_legit_comment_is_not_cut():
    cause = "The reader drops the last record when the file has no trailing newline. " * 20
    v = verdict(outcome="not_reproduced", cause=cause[:1_400], missing=("the input file",) * 3)
    body = render(v, RUNS, READ, URL, PB)
    assert "shortened" not in body


# --- fix round 1: GH-N references, formulas, letter case ---


def _cause_line(text):
    body = outside_fences(render(verdict(cause=text), RUNS, READ, URL, PB))
    line = next(l for l in body.splitlines() if l.startswith("**Likely cause"))
    return line.removeprefix("**Likely cause:** ")


@pytest.mark.parametrize("ref", ["GH-12", "gh-12", "Gh-12", "gH-7"])
def test_gh_references_are_broken(ref):
    assert not re.search(r"(?i)gh-\d", _cause_line(f"see {ref} now"))
    body = render(verdict(outcome="not_reproduced", missing=(f"see {ref}",)), RUNS, READ, URL, PB)
    assert not re.search(r"(?i)gh-\d", outside_fences(body))


@pytest.mark.parametrize("text", ["$x$", "$$x$$", "$`x`$", "a $ 5 b"])
def test_dollar_signs_cannot_form_a_formula(text):
    line = _cause_line(text)
    # GitHub reads backslash-escaped dollars as math too, so each one is walled off.
    assert "\\$" not in line
    for m in re.finditer(r"\$", line):
        assert line[m.start() - 1] == ZWSP and line[m.end()] == ZWSP


@pytest.mark.parametrize("link", ["WWW.Example.com", "Www.a.b", "www.a.b", "HTTP://a.b", "Https://a.b"])
def test_autolink_breaking_keeps_the_letter_case(link):
    line = _cause_line(f"go {link} now")
    assert not re.search(r"(?i)(https?|ftp)://|www\.", line)
    assert link[:4].lower() in line.lower().replace(ZWSP, "")
    assert link[:3] in line  # the case is kept


def test_worst_case_with_dollars_and_gh_stays_under_the_limit():
    for ch in ("$", "GH-1 "):
        v = verdict(
            outcome="not_reproduced",
            cause=(ch * 1_500)[:1_500],
            missing=tuple((ch * 300)[:300] for _ in range(10)),
        )
        runs = [Run(t, "present", "x" * 9_000) for t in ("release", "master", "upstream")]
        body = render(v, runs, ReadResult("bug", "a" * 20_000, 1, (), None), URL, PB)
        assert len(body) < 20_000


def test_source_has_no_invisible_literals():
    from pathlib import Path

    src = Path(__file__).parents[1] / "src/bugpipe/comment.py"
    text = src.read_text(encoding="utf-8")
    assert not any(c in text for c in "\u200b\u2028\u2029")


# --- the repo the issue was reported in ---

FMT, FUN = "formats", "functions"
@pytest.mark.parametrize("outcome", OUTCOMES)
def test_the_label_of_the_cause_fits_the_outcome(outcome):
    body = render(verdict(outcome=outcome, cause="because"), RUNS, READ, URL, PB)
    about_a_cause = outcome in ("reproduced", "fixed_on_master", "fixed_upstream")
    assert ("**Likely cause:** because" in body) == about_a_cause
    assert ("**Why:** because" in body) == (not about_a_cause)


BIO = ReadResult("bug", "fn main() {}", 1, (), "bio-format-bed")
FULL = {"polars-bio": "polars-bio", FMT: "datafusion-bio-formats", FUN: "datafusion-bio-functions"}


def render_for(repo, runs=RUNS, read=None, **kw):
    read = read or (READ if repo == PB else BIO)
    return render(verdict(**kw), runs, read, URL, repo)


def sentence(repo, **kw):
    return render_for(repo, [], **kw).split("\n\n")[1]


def test_the_issue_repo_is_required():
    with pytest.raises(TypeError):
        render(verdict(), RUNS, READ, URL)


@pytest.mark.parametrize("bad", [None, "", "polars_bio", "Formats", "datafusion-bio-formats"])
def test_an_unknown_issue_repo_is_a_caller_error(bad):
    with pytest.raises(ValueError):
        render(verdict(), RUNS, READ, URL, bad)


def test_polars_bio_text_is_unchanged():
    assert "next release of polars-bio." in sentence(PB, outcome="fixed_on_master")
    s = sentence(PB, outcome="fixed_upstream")
    assert s == (
        "Thanks for the report. This bug is already fixed in a newer version of "
        "datafusion-bio-formats or datafusion-bio-functions, so polars-bio only needs "
        "to update to that version."
    )
    body = render_for(PB)
    for w in ("latest release", "current master", "master with the newest upstream code"):
        assert w in body


@pytest.mark.parametrize("repo", [FMT, FUN])
def test_fixed_on_master_names_the_repo_of_the_issue(repo):
    s = sentence(repo, outcome="fixed_on_master")
    assert f"next release of {FULL[repo]}" in s
    assert "polars-bio" not in s


def test_the_comment_for_a_fixed_on_master_functions_issue_does_not_mention_polars_bio():
    runs = [Run("release", "present", "boom"), Run("master", "absent", "")]
    body = render_for(FUN, runs, outcome="fixed_on_master", size=None, repos=())
    assert "polars-bio" not in body.replace(URL, "")


def test_fixed_upstream_in_functions_waits_for_a_newer_formats():
    s = sentence(FUN, outcome="fixed_upstream")
    assert "newer version of datafusion-bio-formats" in s
    assert "datafusion-bio-functions only needs to update" in s
    assert "polars-bio" not in s


def test_fixed_upstream_in_formats_cannot_be_rendered():
    with pytest.raises(ValueError):
        render_for(FMT, outcome="fixed_upstream")


def test_functions_table_names_the_newest_formats_code():
    body = render_for(FUN)
    assert "master with the newest datafusion-bio-formats code" in body
    assert "newest upstream code" not in body
    assert "Output on master with the newest datafusion-bio-formats code" in body
    assert "latest release" in body and "current master" in body


def test_formats_comment_shows_nothing_from_an_upstream_run():
    runs = [Run("master", "present", "m-out"), Run("upstream", "error", "u-out")]
    body = render_for(FMT, runs)
    assert "m-out" in body and "u-out" not in body


def test_formats_table_has_no_upstream_row():
    runs = [Run("release", "present", ""), Run("master", "present", ""), Run("upstream", "unavailable", "")]
    body = render_for(FMT, runs)
    assert "latest release" in body and "current master" in body
    assert "upstream" not in body and "not available" not in body


@pytest.mark.parametrize("repo", [PB, FMT, FUN])
def test_the_other_outcomes_read_the_same_for_every_repo(repo):
    for o in ("not_reproduced", "intended", "duplicate", "not_a_bug", "other_os", "needs_private_or_large_data"):
        assert sentence(repo, outcome=o) == sentence(PB, outcome=o)
    assert sentence(repo, size="M", repos=("polars-bio", "functions")).count("datafusion-bio-functions") == 1


@pytest.mark.parametrize("repo, lang", [(PB, "python"), (FMT, "rust"), (FUN, "rust")])
def test_the_script_fence_names_the_language(repo, lang):
    body = render_for(repo)
    details = body[body.index("<details>") : body.index("</details>")]
    script = READ.script if repo == PB else BIO.script
    assert f"```{lang}\n{script}\n```" in details
    # the outputs are plain text
    assert details.count("```" + lang) == 1


@pytest.mark.parametrize("repo", [PB, FMT, FUN])
def test_the_script_stays_verbatim_with_a_language(repo):
    script = "x = '@user <b> #1 http://a.example'\n````\nmore"
    read = ReadResult("bug", script, 1, (), None if repo == PB else "bio-format-bed")
    body = render_for(repo, read=read)
    lang = "python" if repo == PB else "rust"
    assert "\n`````" + lang + "\n" + script + "\n`````\n" in body


@pytest.mark.parametrize("repo", [PB, FMT, FUN])
@pytest.mark.parametrize("ch", ["`", "a", "&"])
def test_worst_case_stays_under_the_limit_for_every_repo(repo, ch):
    v = verdict(outcome="not_reproduced", cause=ch * 1_500, missing=tuple(ch * 300 for _ in range(10)))
    runs = [Run(t, "present", ch * 20_000) for t in ("release", "master", "upstream")]
    for script in (ch * 20_000, "`" * 8_000, "``a" * 6_000):
        body = render(v, runs, ReadResult("bug", script, 50, (), None), URL, repo)
        assert len(body) < 20_000


@pytest.mark.parametrize("repo", [PB, FMT, FUN])
def test_the_script_limit_counts_the_language_tag(repo):
    script = "z" * 20_000
    body = render(verdict(), [], ReadResult("bug", script, 1, (), None), URL, repo)
    block = body[body.index("```") : body.rindex("```") + 3]
    assert len(block) <= 8_040


# --- a fix that is already open ---


def test_open_fixes_are_linked_in_one_sentence():
    body = render(verdict(), RUNS, READ, URL, PB, fix_prs=[12, 34])
    assert "\n\nSomeone already has a fix open: #12, #34.\n\n" in body
    assert "fix open" not in render(verdict(), RUNS, READ, URL, PB)


def test_with_an_open_fix_the_size_is_left_out():
    body = render(verdict(size="M"), RUNS, READ, URL, PB, fix_prs=[12])
    assert "size" not in body
    assert "it looks like a change in datafusion-bio-formats." in body


def test_at_most_five_open_fixes_are_shown():
    body = render(verdict(), RUNS, READ, URL, PB, fix_prs=list(range(101, 109)))
    assert "#101, #102, #103, #104, #105 and 3 more." in body
    assert "#106" not in body


def test_worst_case_with_open_fixes_stays_under_the_limit():
    v = verdict(cause="&" * 1_500, missing=tuple("&" * 300 for _ in range(10)), repos=(PB, FMT, FUN))
    runs = [Run(t, "unavailable", "a" * 20_000) for t in ("release", "master", "upstream")]
    many = list(range(10**9, 10**9 + 10_000))
    for script in ("a" * 20_000, "``a" * 6_000):
        body = render(v, runs, ReadResult("bug", script, 50, (), None), URL, PB, fix_prs=many)
        assert len(body) < 20_000


# --- the versions that were tested ---

ONE, TWO, THREE = "1" * 40, "2" * 40, "3" * 40
VERSIONS = {
    "release": {PB: "0.38.0", FMT: "v1.17.1", FUN: "v0.27.2"},
    "master": {PB: ONE, FMT: "v1.17.1", FUN: ONE},
    "upstream": {PB: ONE, FMT: TWO, FUN: THREE},
}


def table(repo, versions=VERSIONS):
    body = render(verdict(), RUNS, READ if repo == PB else BIO, URL, repo, versions=versions)
    return [line.split(" | ")[0] for line in body.splitlines() if line.startswith("| ")][2:]


def test_the_table_names_the_versions():
    assert table(PB) == [
        "| latest release (`0.38.0`)",
        "| current master (`1111111`)",
        "| master with the newest upstream code (`1111111`, datafusion-bio-formats `2222222`, "
        "datafusion-bio-functions `3333333`)",
    ]
    assert table(FUN) == [
        "| latest release (`v0.27.2`)",
        "| current master (`1111111`)",
        "| master with the newest datafusion-bio-formats code (`3333333`, "
        "datafusion-bio-formats `2222222`)",
    ]
    assert table(FMT, VERSIONS | {"master": {FMT: ONE}}) == [
        "| latest release (`v1.17.1`)",
        "| current master (`1111111`)",
    ]


def test_the_table_without_a_version():
    assert table(PB, VERSIONS | {"upstream": None})[2] == "| master with the newest upstream code"
    assert table(PB, None)[0] == "| latest release"


@pytest.mark.parametrize("repo, version", [(PB, "0.38.0"), (FMT, "v1.17.1"), (FUN, "v0.27.2")])
def test_fixed_in_release_names_the_version_and_asks_for_a_reply(repo, version):
    runs = [Run("release", "absent", ""), Run("master", "absent", "")]
    v = verdict(outcome="fixed_in_release", size=None, repos=(), cause="Fixed in CHANGELOG.md")
    body = render(v, runs, READ, URL, repo, versions=VERSIONS)
    s = body.split("\n\n")[1]
    assert f"no longer shows in the latest release of {FULL[repo]}, `{version}`" in s
    assert "update" in s and "reply" in s and "maintainer" in s
    assert "**Why:** Fixed in CHANGELOG.md" in body


def test_the_reason_why_a_script_is_invalid_is_plain_text():
    text = script_invalid(verdict(outcome="script_invalid", cause="<b>@all</b>\n# x [a](http://b)"))
    assert "<b>" not in text and "@all" not in text and "](" not in text and "http://b" not in text
    assert len(text.splitlines()) == 3


def test_worst_case_with_versions_stays_under_the_limit():
    longest = "v1." + "0" * 37
    versions = {t: {PB: longest, FMT: longest, FUN: longest} for t in VERSIONS}
    v = verdict(outcome="not_reproduced", cause="&" * 1_500, missing=("&" * 300,) * 10)
    runs = [Run(t, "unavailable", "a" * 20_000) for t in VERSIONS]
    url = URL + "0" * 12
    body = render(v, runs, ReadResult("bug", "a" * 20_000, 50, (), None), url, PB, versions=versions)
    assert len(body) < 20_000
