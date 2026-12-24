"""Read what Codex says about a PR.

Codex keeps one summary comment per PR and edits it. Its second line is a hidden comment with
the state of the last review as JSON. The findings are comments on lines, or seldom the text
of a review or a comment on the PR. None of this is documented. What is known comes from the PRs of the three
repositories and of other projects, see docs/check-results.md. So everything that does not look exactly like there
is "missing", never green.

Who could fake a green review:

- A stranger can write the same text, but not as Codex. GraphQL tells a bot from a person
  with the same name.
- A stranger can ask Codex for a review of the README only, which is then as green as a real
  one. The summary does not say who asked. So `_require_own` counts the reviews in the old
  versions of the summary against the requests, and no one else may have asked.
- Whoever may write to the repository can edit a comment of Codex. GitHub shows who edited a
  comment last, and Codex replaces the whole text of its summary. So the last one must be
  Codex. Nobody else may have edited a finding that is open, or an answer of the pipeline.
- Somebody can ask Codex to write a comment with this text. So a second summary makes both
  worthless, and a summary that Codex never edited has no finished review.
- A finding can be deleted. That shows if the pipeline's answer to it is left, or if no comment
  of the same review is left. Otherwise nobody can tell.

The summary is not enough. It also says that nothing is open after somebody has only replied
to a finding. So the threads decide about each finding, see `_is_open`.
"""

import json
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal, get_args
from urllib.parse import unquote

from bugpipe.config import Config
from bugpipe.github import PrComment, PrTalk, PrThread
from bugpipe.reviews import Finding, Review
from bugpipe.verdict import without_invisible

LOGIN = "chatgpt-codex-connector[bot]"
REQUEST = "@codex review"  # nothing else asks for a review that counts
SUMMARY = "<!-- codex-pull-request-review-summary -->"
_STATE = re.compile(r"<!-- codex-review-state:v1 (\{.*\}) -->")
# The first line of a comment that says how a review has ended.
_RECEIPT = "<!-- codex-review-receipt:v1 -->"
_FINDING = "<!-- codex-code-review-finding:v1 -->"
# What the receipt of a review without findings says, and the commit it names.
_NO_ISSUES = "Codex Review: Didn't find any major issues."
_REVIEWED = re.compile(r"\*\*Reviewed commit:\*\* `([0-9a-f]{7,40})`")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_LINK = re.compile(r"/blob/([0-9a-f]{40})/([^\s#]+)#L([0-9]{1,9})")
_MENTION = re.compile(r"@(?:chatgpt-)?codex", re.I)
# The row of the table in the summary: the status with its time, the commit, who or what started it.
_ROW = re.compile(r"^\| 📝 \*\*Code Review\*\* \| (.+) \| ([^|]*) \| ([^|]*) \|$", re.M)
BY_HAND = "Manual request"
# Codex does these by itself, and then looks at the whole PR.
BY_ITSELF = ("PR opened", "New commits", "Draft marked ready")
# So long after a request its review may start. The longest of about 1100 took 89 seconds. Only a
# second try by Codex itself, after a review has failed, came later. It does not count as asked for.
START_TIME = timedelta(minutes=3)
# So long nothing is believed, and a text of a stranger may still matter. Longer, to be sure.
WAIT_TIME = timedelta(minutes=10)
TEXT_LIMIT = 4_000

# "fixed" and "disputed" is what the fixer says. "confirmed": Claude's review says that it is fixed.
Answer = Literal["fixed", "disputed", "confirmed"]
_ANSWER = "<!-- bug-pipeline:answer "
_ANSWERED = re.compile(_ANSWER + r"(codex-(?:review|comment)-[0-9]{1,19}) ")
_ID = re.compile(r"codex-(?:review-|comment-)?[0-9]{1,19}")


class _Unreadable(Exception):
    """Why there is no review that counts. The message holds no text of others, but maybe a login."""


def answer_marker(finding: str, answer: Answer) -> str:
    """The first line of the pipeline's answer to a finding of Codex.

    Only the App's own answer counts, and it must be in the thread of the finding. For a finding
    in the text of a review ("codex-review-<id>") or in a comment on the PR ("codex-comment-<id>"),
    which have no thread, it is a comment on the PR.
    """
    if not _ID.fullmatch(finding) or answer not in get_args(Answer):
        raise ValueError("not an answer to a finding of Codex")
    return f"{_ANSWER}{finding} {answer} -->"


def read_codex(talk: PrTalk, repo: str, head: str, config: Config, now: datetime) -> Review:
    """Codex's review of the commit `head`, which the pipeline pushed last."""
    try:
        if talk.head != head:
            raise _Unreadable("the PR has another commit")
        if talk.committed is None:
            raise _Unreadable("it is not clear when the commit was made")
        _refuse_strangers(talk, talk.committed, config)
        summary = _summary(talk.comments)
        running, has_any, has_open = _state(summary, head)
        asked = _require_own(summary, talk, talk.committed, config)
        # Until then the review that has finished may be of somebody else, and ours has yet to start.
        if running or now < asked + WAIT_TIME:
            return Review("running", {repo: head}, ())
        findings, seen = _findings(talk, repo, head, config)
        if has_open and not findings or has_any and not seen:
            raise _Unreadable("Codex says that it has findings, but none can be found")
    except _Unreadable as e:
        return Review("missing", {}, (), why=str(e))
    return Review("done", {repo: head}, findings)


def threads_to_resolve(talk: PrTalk, head: str, config: Config, now: datetime) -> tuple[str, ...]:
    """The open threads of Codex that the App may resolve, because Codex found nothing any more.

    Codex does not resolve its threads when a finding was repaired: its next review only says that
    it found nothing. Only then, and never otherwise, are its threads of older commits resolved:

    - Codex's newest review is of `head`, the newest commit of the PR, it has finished, and the
      pipeline asked for it (as in `read_codex`);
    - its flags say that there are no findings at all, and its newest receipt is the answer
      "Didn't find any major issues" for that commit, after the newest request.

    Threads that somebody else began, or that were found on `head`, are never resolved.
    """
    if not _clean_receipt(talk, head, config, now):
        return ()
    return tuple(
        t.id
        for t in talk.threads
        if t.id and t.resolved_by is None and t.comments[0].author == LOGIN and t.commit not in (None, head)
    )


def _clean_receipt(talk: PrTalk, head: str, config: Config, now: datetime) -> bool:
    """A trusted, finished review and its clean receipt for exactly this commit."""
    try:
        if talk.head != head or talk.committed is None:
            return False
        _refuse_strangers(talk, talk.committed, config)
        summary = _summary(talk.comments)
        running, has_any, has_open = _state(summary, head)
        asked = _require_own(summary, talk, talk.committed, config)
    except _Unreadable:
        return False
    if running or has_any or has_open or now < asked + WAIT_TIME:
        return False
    receipts = [c for c in talk.comments if c.author == LOGIN and c.body.startswith(_RECEIPT)]
    last = max(receipts, key=lambda c: c.created, default=None)
    if last is None or last.created < asked or not _unchanged(last) or _NO_ISSUES not in last.body:
        return False
    named = _REVIEWED.findall(last.body)
    if len(named) != 1 or not head.startswith(named[0]):
        return False
    return True


def older_standalone(talk: PrTalk, head: str, config: Config, now: datetime, findings: Sequence[Finding]) -> bool:
    """Only these findings may go to an independent Claude check without another edit."""
    if not findings or not _clean_receipt(talk, head, config, now):
        return False
    commits = {f"codex-review-{r.text.id}": r.commit for r in talk.reviews if r.text.author == LOGIN}
    commits.update({f"codex-comment-{c.id}": _place(c.body)[0] for c in talk.comments if c.author == LOGIN})
    return all(commits.get(f.id) not in (None, head) for f in findings)


def _summary(comments: tuple[PrComment, ...]) -> PrComment:
    found = [c for c in comments if c.author == LOGIN and SUMMARY in c.body]
    if not found:
        raise _Unreadable("there is no summary by Codex")
    if len(found) > 1:
        raise _Unreadable("there is more than one summary by Codex")
    if not _unchanged(found[0]):
        raise _Unreadable("somebody else edited the summary of Codex")
    return found[0]


def _state(summary: PrComment, head: str) -> tuple[bool, bool, bool]:
    """Whether the review of this commit is running, and if it says that there are findings and open ones.

    It may mean findings of older commits, and calls one closed that nobody has fixed. So this can
    only make a review worse. `_findings` decides.
    """
    code, security = _parse(summary.body)
    if not code or security.get("status") is not None:
        raise _Unreadable("the summary of Codex has a form that the pipeline does not know")
    if code.get("commit_sha") != head or not _COMMIT.fullmatch(head):
        raise _Unreadable("the last review by Codex is not for this commit")
    status = code.get("status")
    if status == "running":
        return True, False, False
    if status != "completed" or summary.edited_by is None:
        known = status if status in ("completed", "failed") else "unknown"
        raise _Unreadable(f"the last review by Codex did not finish: {known!r}")
    has_any, has_open = code.get("has_any_findings"), code.get("has_unresolved_findings")
    if not isinstance(has_any, bool) or not isinstance(has_open, bool) or has_open and not has_any:
        raise _Unreadable("it is not clear whether Codex has findings")
    return False, has_any, has_open


def _parse(body: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The code review and the security review in a summary, both empty if it has another form."""
    lines = body.splitlines()
    state = _STATE.fullmatch(lines[1]) if len(lines) > 1 and lines[0] == SUMMARY else None
    try:
        data = json.loads(state[1], object_pairs_hook=_once) if state else {}
    except (ValueError, RecursionError):
        return {}, {}
    code, security = data.get("code_review"), data.get("security_review")
    if not isinstance(code, dict) or not isinstance(security, dict):
        return {}, {}
    return code, security


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Python would take the last of two values with the same name."""
    if len(dict(pairs)) < len(pairs):
        raise ValueError("two values with the same name")
    return dict(pairs)


# --- who asked ---


def _refuse_strangers(talk: PrTalk, committed: datetime, config: Config) -> None:
    """Nobody else may have written to Codex since shortly before the newest commit was made.

    Codex may have seen a request from before the commit only after it. The App may write to it,
    as Codex refuses it. An older text that was edited since counts too, in all its versions.
    Those of a comment in a thread are not known, so only `_require_own` can notice them.
    """
    trusted = {None, LOGIN, config.app, *config.approvers}
    written = [*talk.comments, *(r.text for r in talk.reviews)]
    in_threads = [c for t in talk.threads for c in t.comments]
    for c in (*written, *in_threads):
        others = [w for w in (c.author, c.edited_by, *(v.by for v in c.versions)) if w not in trusted]
        if not others or (c.edited or c.created) < committed - WAIT_TIME:
            continue
        if any(_MENTION.search(text) for text in (c.body, *(v.body for v in c.versions))):
            raise _Unreadable(f"{others[0]} wrote to Codex, so its review may be about something else")
        if c.edited and not c.versions and not any(c is x for x in in_threads):
            raise _Unreadable(f"{others[0]} edited a comment, and its old versions cannot be read")


def _require_own(summary: PrComment, talk: PrTalk, committed: datetime, config: Config) -> datetime:
    """The pipeline asked for the review of this commit, and nobody else did. When it last asked.

    A stranger can delete the request once Codex has seen it. But each request gives a review of
    its own, and each start of one is a version of the summary. So every start by hand must come
    soon after a request of ours that no other start has used, and that Codex has not refused.

    There is one summary for all reviews, so if two run at the same time, nobody can tell which
    of them has finished. This does no harm as long as both are ours or were started by Codex
    itself. With one of somebody else, both must end, and then one that we ask for again. But
    Codex often writes only one end for two, so this commit may never become green.
    """
    asked = [
        c.created
        for c in talk.comments
        if c.author in config.approvers and c.body.strip() == REQUEST and c.edited is None
    ]
    newest = max(asked, default=None)
    if newest is None or newest < committed:
        raise _Unreadable("the pipeline has not asked Codex for a review of this commit")
    for c in talk.comments:
        if c.author != LOGIN or c is summary or c.created < newest or _FINDING in c.body:
            continue
        if not c.body.startswith(_RECEIPT) or not _unchanged(c):
            raise _Unreadable("Codex answered the request with something else than a review")
    started: list[str] = []  # who started the reviews that may still run
    own = False  # whether a review of ours has started
    foreign = False  # whether the last one that finished may be of somebody else
    for at, status, trigger in _history(summary, talk.head):
        if status == "running":
            by = _started_by(at, trigger, asked, committed)
            started.append(by)
            own = own or by == "own"
            foreign = False  # what finished before does not matter any more
            continue
        if trigger == BY_HAND and (status == "failed" or not started):
            # Codex refused the request, or its start is unknown. So the next start is of another one.
            _take(at, asked)
        # An end without a start: nobody knows whose review that was.
        foreign = not started or "foreign" in started
        if len(started) > 1 and foreign:
            started = ["foreign"]  # it may be the one that still runs
        else:
            started = started[:-1]
    if foreign or "foreign" in started:
        raise _Unreadable("the pipeline did not ask for all reviews that Codex did of this commit")
    if not own:
        raise _Unreadable("Codex has not started the review that the pipeline asked for")
    return newest


def _history(summary: PrComment, head: str) -> list[tuple[datetime, str, str]]:
    """Each start and each end of a review of this commit: the time, the status, what started it."""
    versions = summary.versions if summary.edited else (summary,)
    if not versions or versions[-1].body != summary.body:
        raise _Unreadable("the old versions of the summary of Codex cannot be read")
    found = []
    for v in versions:
        if summary.edited and v.by != LOGIN:
            continue
        code, _ = _parse(v.body)
        rows = _ROW.findall(v.body)
        if not code or len(rows) != 1:
            raise _Unreadable("an old version of the summary of Codex has an unknown form")
        # A finished review can lose its commit, and then may be one of this commit.
        if code.get("commit_sha") in (head, None):
            at = v.at if summary.edited else summary.created
            found.append((at, str(code.get("status")), rows[0][2]))
    return found


def _started_by(at: datetime, trigger: str, asked: list[datetime], committed: datetime) -> str:
    """Who started a review: "own", "earlier" (our request for the commit before), "itself" or "foreign"."""
    if trigger in BY_ITSELF:
        return "itself"
    request = _take(at, asked) if trigger == BY_HAND else None
    if request is None:
        return "foreign"
    return "own" if request >= committed else "earlier"


def _take(at: datetime, asked: list[datetime]) -> datetime | None:
    """Take the request out of the list that fits to a start or a refusal at this time."""
    request = max((r for r in asked if r <= at <= r + START_TIME), default=None)
    if request is not None:
        asked.remove(request)
    return request


def _unchanged(c: PrComment) -> bool:
    return c.edited_by in (None, c.author)


# --- findings ---


def _findings(
    talk: PrTalk, repo: str, head: str, config: Config
) -> tuple[tuple[Finding, ...], bool]:
    """Those that are still open, of all commits, and whether there are any, also closed ones."""
    found = []
    seen = False
    for thread in talk.threads:
        first, *replies = thread.comments
        id = f"codex-{first.id}"
        if first.author == config.app and first.body.startswith(_ANSWER):
            raise _Unreadable("a finding of Codex was deleted")
        if first.author != LOGIN:
            continue
        seen = True
        if _is_open(id, thread, replies, head, config):
            found.append(_finding(id, repo, thread.path, thread.line, replies, first, config))

    # Without a thread, so they are answered in comments on the PR.
    written = {f"codex-review-{r.text.id}": (r.text, r.commit) for r in talk.reviews}
    for c in talk.comments:
        if SUMMARY not in c.body:
            written[f"codex-comment-{c.id}"] = c, _place(c.body)[0]
    for id, (text, commit) in written.items():
        if text.author != LOGIN:
            continue
        if _FINDING in text.body or not _unchanged(text):
            seen = True
            _, path, line = _place(text.body)
            whole = PrThread(commit, path, line, None, (text,))
            if _is_open(id, whole, talk.comments, head, config):
                found.append(_finding(id, repo, path, line, talk.comments, text, config))
        elif not text.body.startswith(_RECEIPT) and (
            text.body.lstrip().startswith("<!--")
            # A finding without its marker at the start would be forgotten once the pipeline
            # has asked again. Refusals have no link to code and no marker of Codex.
            or id.startswith("codex-comment-") and ("<!-- codex-" in text.body or _LINK.search(text.body))
        ):
            raise _Unreadable("a comment of Codex has a form that the pipeline does not know")
    if any(r.text.author == LOGIN and _FINDING not in r.text.body and not r.comments for r in talk.reviews):
        raise _Unreadable("the comments of a review by Codex were deleted")
    for c in talk.comments:
        answered = _ANSWERED.match(c.body)
        if c.author == config.app and answered and answered[1] not in written:
            raise _Unreadable("a finding of Codex was deleted")
    return tuple(found), seen


def _place(body: str) -> tuple[str | None, str, int | None]:
    """The commit, the file and the line that a finding without a thread links to.

    No commit if there are links to several, as then nobody knows on which it was found.
    """
    links = _LINK.findall(body)
    if not links:
        return None, "", None
    commit, path, line = links[0]
    return commit if {link[0] for link in links} == {commit} else None, unquote(path), int(line)


def _is_open(
    id: str, thread: PrThread, replies: Sequence[PrComment], head: str, config: Config
) -> bool:
    """Whether a finding still keeps the review from being green.

    - A maintainer resolved it: no. The App only if it was found on an older commit, which
      it does when Codex found nothing any more (`threads_to_resolve`).
    - It was found on this commit: yes, whatever was answered.
    - The fixer says that it is fixed, and Claude's review has confirmed that: no.
    - Otherwise yes. That Codex does not report it again proves nothing, as it seldom repeats a
      finding. If the fixer says that it is wrong, Codex gives no decision about that which can
      be read, so the maintainer has to.
    """
    if thread.resolved_by in config.approvers:
        return False
    if thread.resolved_by == config.app and thread.commit not in (None, head):
        return False
    if thread.commit in (None, head):
        return True
    return _last_answer(id, replies, config) != "confirmed"


def _last_answer(id: str, replies: Sequence[PrComment], config: Config) -> Answer | None:
    """The last answer of the pipeline, or None if there is none that counts."""
    answers = {answer_marker(id, a): a for a in get_args(Answer)}
    own = [c for c in replies if c.author == config.app]
    if not all(_unchanged(c) for c in own):
        return None  # an older one must not count again because a newer one was changed
    given = [answers[line] for c in own if (line := c.body.partition("\n")[0]) in answers]
    return given[-1] if given else None


def _finding(
    id: str, repo: str, path: str, line: int | None, replies: Sequence[PrComment], c: PrComment, config: Config
) -> Finding:
    if not _unchanged(c):
        raise _Unreadable("somebody else edited a finding of Codex")
    disputed = _last_answer(id, replies, config) == "disputed"
    # All of them are blocking: Codex reports only serious problems.
    return Finding(id, repo, path, line, "blocking", _text(c.body), disputed)


def _text(body: str) -> str:
    """What Codex found, without what is the same in every finding."""
    text = re.sub(r"<!--.*?-->|<details>.*?</details>", "", body, flags=re.S)
    text = re.sub(r"\*\*<sub><sub>!\[(P[0-9]) Badge\]\([^)\s]*\)</sub></sub>\s*(.*?)\*\*", r"\1: \2", text)
    text = re.sub(r"(?m)^(?:### 💡 Codex Review|Useful\? React with .*|https://github\.com/\S+/blob/\S+)$", "", text)
    text = without_invisible(text).strip()
    return text[:TEXT_LIMIT] or "(Codex gave no text)"
