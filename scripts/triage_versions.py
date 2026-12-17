"""Find the versions that a triage tests, once for all jobs.

    python3 scripts/triage_versions.py <polars-bio|formats|functions> <out-dir>

Writes to <out-dir>:
  versions.json    for `release`, `master` and `upstream` the tag or commit of each
                   repo, or null if there is no such version
  wheels/<target>  for a polars-bio issue, the newest wheels of wheels.yml; a
                   folder is missing if there is no wheel

`master` always names all three repos, because the judge reads their source.
Needs GH_TOKEN with `actions: read` for the wheels.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

REPOS = {
    "polars-bio": "polars-bio",
    "formats": "datafusion-bio-formats",
    "functions": "datafusion-bio-functions",
}
PYPI = "https://pypi.org/pypi/polars-bio/json"


def run(*args: str | Path) -> str:
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


def url(repo: str) -> str:
    return f"https://github.com/biodatageeks/{REPOS[repo]}.git"


def head(repo: str) -> str:
    return run("git", "ls-remote", url(repo), "HEAD").split()[0]


def polars_bio(out: Path) -> dict:
    release = json.loads(run("curl", "-fsSL", "--retry", "3", PYPI))["info"]["version"]
    found = {"release": {"polars-bio": release}, "master": None, "upstream": None}
    here = os.environ["GITHUB_REPOSITORY"]
    newest = run(
        *("gh", "run", "list", "--repo", here, "--workflow", "wheels.yml", "--branch", "main"),
        *("--status", "success", "--limit", "1", "--json", "databaseId", "--jq", ".[].databaseId"),
    )
    names = []
    if newest:
        artifacts = f"repos/{here}/actions/runs/{newest}/artifacts"
        # Only a wheel that GitHub does not list is missing. A failed request stops the triage.
        names = run(
            "gh", "api", artifacts, "--jq", ".artifacts[] | select(.expired | not) | .name"
        ).split()
    for target in ("master", "upstream"):
        if f"wheel-{target}" not in names:
            print(f"There is no wheel for {target}.")
            continue
        folder = out / "wheels" / target
        folder.mkdir(parents=True)
        name = f"wheel-{target}"
        run("gh", "run", "download", newest, "--repo", here, "--name", name, "--dir", folder)
        commits = json.loads((folder / "commits.json").read_text())
        found[target] = {repo: commits[repo.replace("-", "_")] for repo in REPOS}
    found["master"] = found["master"] or {repo: head(repo) for repo in REPOS}
    return found


def formats_pin() -> tuple[str, str]:
    """The newest commit of functions, and the tag or commit of formats that it uses."""
    with tempfile.TemporaryDirectory() as folder:
        run("git", "clone", "--quiet", "--depth", "1", url("functions"), folder)
        pins = set()
        for file in Path(folder).glob("datafusion/*/Cargo.toml"):
            crate = tomllib.loads(file.read_text())
            for kind in ("dependencies", "dev-dependencies"):
                for d in crate.get(kind, {}).values():
                    if isinstance(d, dict) and REPOS["formats"] in d.get("git", ""):
                        pins.add(d.get("rev") or d.get("tag"))
        if len(pins) != 1:
            raise SystemExit("functions does not use exactly one version of formats")
        return run("git", "-C", folder, "rev-parse", "HEAD"), pins.pop()


def rust(repo: str) -> dict:
    tag = run("gh", "api", f"repos/biodatageeks/{REPOS[repo]}/releases/latest", "--jq", ".tag_name")
    newest = {name: head(name) for name in REPOS}
    if repo == "formats":
        return {"release": {repo: tag}, "master": newest, "upstream": None}
    commit, pin = formats_pin()
    upstream = newest | {"functions": commit}
    return {
        "release": {repo: tag},
        "master": upstream | {"formats": pin},
        "upstream": upstream,
    }


def main() -> None:
    repo, out = sys.argv[1], Path(sys.argv[2])
    if repo not in REPOS:
        raise SystemExit("unknown repo")
    out.mkdir(parents=True, exist_ok=True)
    found = polars_bio(out) if repo == "polars-bio" else rust(repo)
    for versions in found.values():
        for version in (versions or {}).values():
            # They become arguments of git and pip.
            if not re.fullmatch(r"[0-9a-f]{40}|v?[0-9][0-9A-Za-z.]*", str(version)):
                raise SystemExit("a version has an unexpected shape")
    text = json.dumps(found, indent=2)
    (out / "versions.json").write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
