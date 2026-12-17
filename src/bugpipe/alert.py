"""The issue in this repository that says that triage needs a person.

It holds no text from a report, not even the name of the reporter, and no
reference to a report, which GitHub would show in the repository of that report.
"""

from bugpipe.scan import Stuck

MARKER = "<!-- bug-pipeline:stuck -->"
TITLE = "Triage is stuck"
SHOWN = 50
NOT_CHECKED = "Wheels could not be checked or built"  # printed by `scan` when a request fails


def text(stuck: list[Stuck], dropped: list[Stuck]) -> str:
    parts = [MARKER]
    if stuck:
        parts += [
            "These reports have been waiting for more than 24 hours, because Claude gave no "
            "answer or there was no wheel of polars-bio master:",
            _list(stuck),
            "They are tried again by themselves. Look at the newest failed runs of `triage.yml`:",
            "- The job `read` or `judge` failed: Claude's usage limit is reached, or its login "
            "has expired (see `docs/setup.md`).\n"
            "- The job `prepare` failed: `wheels.yml` has built no wheel for master. If it has no "
            f"failed run, look for the warning `{NOT_CHECKED}` in the newest runs of "
            "`scan.yml`, which starts it.",
        ]
    if dropped:
        parts += [
            "The triage of these reports failed three times, and they were given up without a "
            "word, because the job `give-up` did not run or failed:",
            _list(dropped),
            "Nothing more happens to them by itself. Give each one the label `needs-human`, or "
            "start `triage.yml` for it by hand.",
        ]
    parts.append(
        "Close this issue when that is done. If something is left, the next scan opens a new one."
    )
    return "\n\n".join(parts) + "\n"


def _list(found: list[Stuck]) -> str:
    lines = [f"- {s.repo} {s.number}, since {s.since:%Y-%m-%d %H:%M} UTC" for s in found[:SHOWN]]
    if len(found) > SHOWN:
        lines.append(f"- and {len(found) - SHOWN} more")
    return "\n".join(lines)
