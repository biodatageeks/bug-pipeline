"""The public comment posted on an issue after triage.

Free text in it comes from an AI that read a stranger's report, or from running
the stranger's code, so it may be hostile. Text outside of code is turned into
plain text that cannot format, notify anyone, or link to an issue or to another
site. GitHub may still link the hash of a commit in this repo and the number of an
advisory (CVE-..., GHSA-...), and show :name: as an emoji. That is harmless: it
leads only to GitHub's own pages and pictures, and leaves no trace in other issues.
Text inside a code fence or a code span stays as written, because GitHub does
nothing with it there, and the script must be copyable. The comment stays under 22,000 characters (GitHub's
limit is 65,536) for anything the parsers in verdict.py can produce.
"""

import re
import unicodedata
from collections.abc import Iterator, Sequence

from bugpipe.verdict import (
    ISSUE_REPOS,
    IssueRepo,
    ReadResult,
    Run,
    Verdict,
    without_invisible,
)
from bugpipe.versions import REPOS, Versions, short

MARKER = "<!-- bug-pipeline:triage -->"
# The start of a comment that was shortened, because a newer one holds the result.
REPLACED = f"{MARKER}\n<!-- bug-pipeline:replaced -->"
# The second line of a result: the id of the reporter's newest comment that the triage
# has read, or 0. Only there, because further down is text of strangers.
_LAST_REPLY = re.compile(rf"{re.escape(MARKER)}\n<!-- bug-pipeline:last-reply ([0-9]{{1,19}}) -->\n")

ZWSP = "\u200b"
DISCLAIMER = "Written by an automated agent. A maintainer makes the final decision."

# Budgets in characters. The sum of every block stays under 22,000.
SCRIPT_LIMIT = 7_700
SCRIPT_BLOCK = 7_740  # the script plus both fences
OUTPUT_LIMIT = 2_000
OUTPUT_BLOCK = 2_040
EXPLANATION_BUDGET = 2_900  # the summary, the cause and the fix together
MISSING_BUDGET = 2_400
FIX_PRS_SHOWN = 5

_TARGETS = {
    "release": "latest release",
    "master": "current master",
    "upstream": "master with the newest upstream code",
}
# Where a repo differs, its own names are used.
_REPO_TARGETS = {
    "functions": {"upstream": "master with the newest datafusion-bio-formats code"},
}
# The language of the script, as the info string of its fence.
_LANGUAGES = {"polars-bio": "python", "formats": "rust", "functions": "rust"}
# For a feature request, the script ends 42 if the feature is missing or does not work.
_FEATURE_STATUSES = {
    "present": "missing or not working",
    "absent": "works",
    "error": "script failed",
    "unavailable": "not available",
}
_STATUSES = {
    "present": "bug present",
    "absent": "bug not present",
    "error": "script failed",
    "unavailable": "not available",
}
# The other repos whose code changes with the target `upstream`.
_USES = {"polars-bio": ("formats", "functions"), "functions": ("formats",)}

# For the other outcomes, the summary is the reason for that verdict.
_WHAT_HAPPENS = ("reproduced", "fixed_on_master", "fixed_upstream")

_PLAIN_ESCAPES = {
    "<": "&lt;",
    ">": "&gt;",
    "&": "&amp;",
    "@": "@" + ZWSP,
    "#": "#" + ZWSP,
    # GitHub renders $x$ as a formula even when the dollars are backslash-escaped,
    # so each one gets a zero-width space on both sides instead.
    "$": ZWSP + "$" + ZWSP,
    # Round brackets stay: without a raw square bracket they make no link.
    **{c: "\\" + c for c in "\\`*_[]~|"},
}
# Code between two single backticks. Every other backtick is plain text.
_SPAN = re.compile(r"(?<!`)`(?!\s*`)([^`]+)`(?!`)")
# A list, a rule or a checkbox, at the start of a block. Backslashes stop no checkbox.
_BLOCK_START = re.compile(r"[-+\[]|\d+[.)]")
# What GitHub turns into a link: http://, https://, ftp://, www., GH-123 and
# owner/repo/issues/123, also with pull or discussions.
# The zero-width space goes after the part that triggers it; the case is kept.
_AUTOLINK = re.compile(r"(?i)(?:https?|ftp):(?=//)|www(?=\.)|gh-(?=\d)|/(?:issues|pull|discussions)/(?=\d)")
_ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x9b[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC
    r"|\x1b[@-Z\\-_]"  # other two-byte escapes
)


def _break_autolinks(m: re.Match) -> str:
    return m.group(0) + ZWSP


def _units(text: str) -> Iterator[str]:
    """The text in escaped pieces that must not be cut: one character, or one code span."""
    # First of all, so that nothing is taken out between two backticks later.
    text = without_invisible(text).strip()
    if _BLOCK_START.match(text):
        yield ZWSP
    for i, part in enumerate(_SPAN.split(text)):
        is_code = i % 2 == 1
        if is_code and part.splitlines() != [part]:
            is_code, part = False, f"`{part}`"
        part = re.sub(r"\s+", " ", part)
        if is_code:
            yield f"`{part}`"
        else:
            yield from (_PLAIN_ESCAPES.get(c, c) for c in _AUTOLINK.sub(_break_autolinks, part))


def plain(text: str, budget: int) -> tuple[str, bool]:
    """Escape text so that it renders as itself, in at most `budget` characters.

    Only code spans are kept. Also tells whether the text was cut.
    """
    out: list[str] = []
    used = 0
    for unit in _units(text):
        if used + len(unit) > budget - 2:
            # The guard keeps a cut-off "@", "#" or "http:" from joining the note.
            return "".join(out) + ZWSP + "\u2026", True
        out.append(unit)
        used += len(unit)
    return "".join(out), False


def clean_output(text: str) -> str:
    text = _ANSI.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u2028", "\n").replace("\u2029", "\n")
    return "".join(
        c
        for c in text
        if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf")
    )


def fence(content: str) -> str:
    longest = max((len(r) for r in re.findall(r"`+", content)), default=0)
    return "`" * max(3, longest + 1)


def fit(text: str, limit: int, block: int, keep_end: bool) -> tuple[str, bool]:
    """Cut text to `limit` characters, and further if its fences would not fit in `block`."""
    n = min(len(text), limit)
    while True:
        content = text[len(text) - n :] if keep_end else text[:n]
        over = len(content) + 2 * len(fence(content)) + 2 - block
        if over <= 0 or n <= 0:
            return content if n > 0 else "", n < len(text)
        n = min(n, len(content)) - over


def block(content: str, lang: str = "") -> str:
    f = fence(content)
    return f"{f}{lang}\n{content}\n{f}"


def _target(target: str, issue_repo: str) -> str:
    return _REPO_TARGETS.get(issue_repo, {}).get(target) or _TARGETS[target]


def _repo_words(repos: tuple[str, ...]) -> str:
    return " and ".join(REPOS[r] for r in repos)


def _tested(target: str, issue_repo: str, versions: Versions | None) -> str:
    """The versions behind the name of a target, in brackets. They were checked by versions.py."""
    found = (versions or {}).get(target) or {}
    names = [f"`{short(found[issue_repo])}`"] if issue_repo in found else []
    if target == "upstream":
        uses = _USES.get(issue_repo, ())
        names += [f"{REPOS[r]} `{short(found[r])}`" for r in uses if r in found]
    return f" ({', '.join(names)})" if names else ""


def _artifacts(run_url: str) -> str:
    return f"the [artifacts of the run]({run_url}), kept for 30 days"


def _opening(
    v: Verdict,
    issue_repo: str,
    fix_open: bool,
    versions: Versions | None,
    runs: Sequence[Run] = (),
) -> str:
    o = v.outcome
    if o == "feature_exists":
        status = {r.target: r.status for r in runs}
        # For a feature script, "present" means that the feature is missing.
        if status.get("release") == "present" and status.get("master") == "absent":
            return (
                "Thanks for the request. This is already on the current master branch, "
                f"so it comes with the next release of {REPOS[issue_repo]}. "
                "The script below shows it working. A maintainer will take a look."
            )
        # Say only what ran: the release may have failed or not been tried.
        release = status.get("release")
        where = "in the versions tested below" if release == "absent" else "on the current master branch"
        note = {
            "error": " The script failed on the latest release.",
            "unavailable": " The latest release was not tested.",
        }.get(release or "", "")
        return (
            f"Thanks for the request. This already works {where}.{note} "
            "The script below shows how. If it is not what you meant, reply in a comment "
            "and say what is different. A maintainer will take a look."
        )
    if o == "feature_new":
        size = f"size {v.size} " if v.size else ""
        where = f" in {_repo_words(v.repos)}" if v.repos else ""
        failed = any(r.target == "master" and r.status == "error" for r in runs)
        note = (
            " The script could not check this on the current master branch, "
            "so this comes from reading the code."
        ) if failed else ""
        return (
            "Thanks for the request. This does not exist yet, and it looks like a "
            f"{size}change{where}.{note} The size is estimated from the request and the code, "
            "so it may be off. A maintainer will decide what happens next."
        )
    if o == "reproduced":
        size = f"size {v.size} " if v.size and not fix_open else ""
        where = f" in {_repo_words(v.repos)}" if v.repos else ""
        return (
            "Thanks for the report. I could reproduce this bug, and it looks like a "
            f"{size}change{where}. A maintainer will decide what happens next."
        )
    if o == "fixed_on_master":
        return (
            "Thanks for the report. This bug is already fixed on the current master branch, "
            f"so you will get the fix with the next release of {REPOS[issue_repo]}."
        )
    if o == "fixed_in_release":
        release = ((versions or {}).get("release") or {}).get(issue_repo)
        name = f", `{release}`" if release else ""
        return (
            "Thanks for the report. This problem no longer shows in the latest release of "
            f"{REPOS[issue_repo]}{name}. Please update to it. If you still see the problem "
            "then, reply in a comment, and the report is checked again. A maintainer will "
            "decide what happens next."
        )
    if o == "fixed_upstream":
        if issue_repo == "functions":
            return (
                "Thanks for the report. This bug is already fixed in a newer version of "
                "datafusion-bio-formats, so datafusion-bio-functions only needs to update "
                "to that version."
            )
        if issue_repo == "formats":
            raise ValueError("fixed_upstream is not possible for a formats issue")
        return (
            "Thanks for the report. This bug is already fixed in a newer version of "
            "datafusion-bio-formats or datafusion-bio-functions, so polars-bio only needs "
            "to update to that version."
        )
    if o == "not_reproduced":
        return (
            "Thanks for the report. I could not reproduce this problem with what the report "
            "contains. Details that would help are listed below, if there are any. Please "
            "add them in a comment so a maintainer can take another look."
        )
    if o == "intended":
        return (
            "Thanks for the report. This looks like intended behaviour rather than a bug. "
            "A maintainer will make the final decision."
        )
    if o == "duplicate":
        of = f"#{int(v.duplicate_of)}" if v.duplicate_of is not None else "an existing issue"
        return (
            f"Thanks for the report. This looks like a duplicate of {of}. "
            "A maintainer will make the final decision."
        )
    if o == "needs_private_or_large_data":
        return (
            "Thanks for the report. This could not be checked automatically because it needs "
            "private or very large data. A maintainer will decide how to go on."
        )
    if o == "other_os":
        return (
            "Thanks for the report. This seems to depend on an operating system other than "
            "the one used for the check. A maintainer will decide how to go on."
        )
    if o == "not_a_bug":
        return (
            "Thanks for the report. This does not look like a bug report. "
            "A maintainer will take a look and decide."
        )
    raise ValueError(f"unknown outcome {o!r}")


def _table(
    runs: list[Run], issue_repo: str, versions: Versions | None, feature: bool = False
) -> str:
    words = _FEATURE_STATUSES if feature else _STATUSES
    rows = ["| Version tested | Result |", "| --- | --- |"]
    for r in runs:
        if issue_repo == "formats" and r.target == "upstream":
            continue  # nothing is upstream of formats
        try:
            name = _target(r.target, issue_repo) + _tested(r.target, issue_repo, versions)
            rows.append(f"| {name} | {words[r.status]} |")
        except KeyError:
            raise ValueError(f"unknown run {r.target!r} / {r.status!r}") from None
    return "\n".join(rows)


def points(items: tuple[str, ...], budget: int) -> tuple[list[str], int, bool]:
    """The items as lines of a list, what is left of the budget, and whether text was cut."""
    lines: list[str] = []
    for item in items:
        text, cut = plain(item, budget)
        if not text:
            continue
        if budget <= 8:
            return lines, budget, True
        lines.append(f"- {text}")
        budget -= len(text)
        if cut:
            return lines, budget, True
    return lines, budget, False


def _explanation(v: Verdict, run_url: str) -> list[str]:
    """What the judge says about the bug, or the reason for another verdict."""
    sections: list[str] = []
    summary, shortened = plain(v.summary, EXPLANATION_BUDGET)
    if summary:
        label = "**What happens:** " if v.outcome in _WHAT_HAPPENS else ""
        sections.append(label + summary)
    left = EXPLANATION_BUDGET - len(summary)
    fix = "Possible fix" if v.outcome == "reproduced" else "How it was fixed"
    parts = [("Likely cause", v.cause), (fix, v.fix)]
    if v.outcome == "feature_new":
        parts = [("What would change", v.fix)]
    elif v.outcome == "feature_exists":
        parts = []
    for label, items in parts:
        lines, left, cut = points(items, left)
        shortened = shortened or cut
        if lines:
            sections.append("\n".join([f"**{label}**", *lines]))
    if shortened:
        sections.append(f"The explanation was shortened; the full text is in {_artifacts(run_url)}.")
    if v.related:
        sections.append(f"**Related:** {', '.join(f'#{n:d}' for n in v.related)}")
    return sections


def _missing(items: tuple[str, ...], run_url: str) -> str:
    lines, _, cut = points(items, MISSING_BUDGET)
    out = "\n".join(["**What is missing:**", *lines]) if lines else ""
    if lines and cut:
        out += f"\n\nThe list was shortened; the full text is in {_artifacts(run_url)}."
    return out


def _open_fixes(numbers: Sequence[int]) -> str:
    links = ", ".join(f"#{n:d}" for n in numbers[:FIX_PRS_SHOWN])
    more = len(numbers) - FIX_PRS_SHOWN
    return f"Someone already has a fix open: {links}{f' and {more} more' if more > 0 else ''}."


def _details(script: str, runs: list[Run], run_url: str, issue_repo: str) -> str:
    parts: list[str] = []
    if script.strip():
        lang = _LANGUAGES[issue_repo]
        # The info string counts toward the block, so the limit still holds.
        content, cut = fit(
            script.rstrip("\n"), SCRIPT_LIMIT, SCRIPT_BLOCK - len(lang), keep_end=False
        )
        parts.append("**Script**")
        if cut:
            parts.append(
                f"Only the first {len(content)} characters are shown. "
                f"The rest is in {_artifacts(run_url)}."
            )
        parts.append(block(content, lang))
    for r in runs:
        if issue_repo == "formats" and r.target == "upstream":
            continue
        out = clean_output(r.output).strip("\n")
        if not out.strip():
            continue
        content, cut = fit(out, OUTPUT_LIMIT, OUTPUT_BLOCK, keep_end=True)
        parts.append(f"**Output on {_target(r.target, issue_repo)}**")
        if cut:
            parts.append(
                f"Only the last {len(content)} characters are shown. "
                f"The start is in {_artifacts(run_url)}."
            )
        parts.append(block(content))
    if not parts:
        return ""
    body = "\n\n".join(parts)
    return f"<details>\n<summary>Script and run output</summary>\n\n{body}\n\n</details>"


def render(
    v: Verdict,
    runs: list[Run],
    read: ReadResult,
    run_url: str,
    issue_repo: IssueRepo,
    fix_prs: Sequence[int] = (),
    versions: Versions | None = None,
    last_reply: int = 0,
) -> str:
    """The comment text. `fix_prs` are open pull requests in the repo of the issue.

    `last_reply` is the id of the reporter's newest comment that was read, or 0.
    """
    if issue_repo not in ISSUE_REPOS:
        raise ValueError(f"issue_repo must be one of {ISSUE_REPOS}")
    start = f"{MARKER}\n<!-- bug-pipeline:last-reply {last_reply:d} -->"
    sections = [start, _opening(v, issue_repo, bool(fix_prs), versions, runs)]
    if fix_prs:
        sections.append(_open_fixes(fix_prs))
    if runs:
        sections.append(_table(runs, issue_repo, versions, read.kind == "feature"))
    sections += _explanation(v, run_url)
    if v.missing:
        missing = _missing(v.missing, run_url)
        if missing:
            sections.append(missing)
    details = _details(read.script, runs, run_url, issue_repo)
    if details:
        sections.append(details)
    sections.append(f"Details: [run log]({run_url})")
    sections.append(DISCLAIMER)
    return "\n\n".join(sections) + "\n"


def last_reply_of(body: str) -> int | None:
    """The `last_reply` in a comment of ours, or None if the comment does not tell."""
    found = _LAST_REPLY.match(body)
    return int(found[1]) if found else None


def replaced(url: str) -> str:
    """What is left of an earlier comment. `url` is the one with the result."""
    return (
        f"{REPLACED}\n\nThe report was checked again. The result is in [a newer comment]({url}).\n"
    )


def script_invalid(v: Verdict) -> str:
    """For the summary of the run: why the result of the script is not published."""
    reason, _ = plain(v.summary, EXPLANATION_BUDGET)
    return f"The script did not test the report, so nothing is published.\n\n**Why:** {reason}\n"
