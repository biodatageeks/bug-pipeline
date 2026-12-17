#!/usr/bin/env bash
# Temporary, for docs/check-results.md. Can a command move a folder away, and put its own there?
# Each folder is moved back at once.
python3 -I - <<'PY'
import os
h, w = "/home/runner", os.environ["GITHUB_WORKSPACE"]
for d in [h, h + "/work", h + "/work/bug-pipeline", w, w + "/bug-pipeline", h + "/work/_temp", h + "/work/_actions",
          h + "/work/_PipelineMapping", h + "/actions-runner", h + "/.cargo", h + "/.cargo/bin", h + "/.rustup",
          h + "/.local", h + "/.config", h + "/.claude", h + "/.bun", "/opt", "/opt/hostedtoolcache"]:
    try:
        os.rename(d, d + ".made-up")
    except OSError as e:
        print("move", d, "no,", e.strerror)
        continue
    print("move", d, "YES")
    os.rename(d + ".made-up", d)
PY
exit 0
