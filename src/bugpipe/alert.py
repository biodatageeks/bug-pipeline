"""The issue in this repository that says that triage is stuck.

It holds no text from a report, not even the name of the reporter, and no
reference to a report, which GitHub would show in the repository of that report.
"""

from bugpipe.scan import Stuck

MARKER = "<!-- bug-pipeline:stuck -->"
TITLE = "Triage is stuck"
SHOWN = 50


def text(stuck: list[Stuck]) -> str:
    lines = [f"- {s.repo} {s.number}, since {s.since:%Y-%m-%d %H:%M} UTC" for s in stuck[:SHOWN]]
    if len(stuck) > SHOWN:
        lines.append(f"- and {len(stuck) - SHOWN} more")
    return "\n\n".join(
        [
            MARKER,
            "These reports have been waiting for more than 24 hours, because Claude gave no "
            "answer or there was no wheel of polars-bio master:",
            "\n".join(lines),
            "Look at the newest failed runs of `triage.yml`:",
            "- The job `read` or `judge` failed: Claude's usage limit is reached, or its login "
            "has expired (see `docs/setup.md`).\n"
            "- The job `prepare` failed: `wheels.yml` has built no wheel for master.",
            "The reports are tried again by themselves. If Claude has trouble with one report "
            "only, give that report the label `pipeline:skip`.",
            "Close this issue when triage works again. If it does not, the next scan opens a "
            "new one.",
        ]
    ) + "\n"
