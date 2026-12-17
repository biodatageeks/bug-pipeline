"""Find the versions that a triage tests, once for all jobs.

    python3 scripts/triage_versions.py <polars-bio|formats|functions> <out-dir>
    python3 scripts/triage_versions.py --check <versions.json>

The second form only checks a file that another job has passed on.

Writes to <out-dir>:
  versions.json    for `release`, `master` and `upstream` the tag or commit of each
                   repo, or null if there is no such version
  wheels/<target>  for a polars-bio issue, the newest wheels of wheels.yml

Fails if there is no wheel for `master`, because there is no verdict without it, and
writes `waiting=true` to $GITHUB_OUTPUT: the issue is not at fault.
Without one for `upstream`, that target is not tested.

`master` always names all three repos, because the judge reads their source. `release`
names the repo of the issue, and the versions of the others that this release uses.
One that cannot be told is left out, and the judge does not get its source. This is only
one more thing for the judge, so a problem with it does not stop the triage.
Needs GH_TOKEN with `actions: read` for the wheels.
"""

import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from bugpipe.repin import pins  # noqa: E402
from bugpipe.versions import REPOS, InvalidVersions, check, is_version, parse  # noqa: E402

PYPI = "https://pypi.org/pypi/polars-bio/json"


def run(*args: str | Path) -> str:
    env = os.environ | {"GIT_LFS_SKIP_SMUDGE": "1"}  # no test data
    done = subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True, env=env)
    return done.stdout.strip()


def url(repo: str) -> str:
    return f"https://github.com/biodatageeks/{REPOS[repo]}.git"


def head(repo: str) -> str:
    return run("git", "ls-remote", url(repo), "HEAD").split()[0]


def release_pins(release: str) -> dict[str, str]:
    """The versions of formats and functions that a release of polars-bio uses.

    PyPI gets a release only from a tag of the same name.
    """
    options = ("--depth", "1", "--filter=blob:none", "--no-checkout", "--branch", release)
    try:
        with tempfile.TemporaryDirectory() as folder:
            run("git", "clone", "--quiet", *options, url("polars-bio"), folder)
            found = pins(run("git", "-C", folder, "show", "HEAD:Cargo.toml"))
    except (subprocess.CalledProcessError, ValueError):
        print("The versions that the release of polars-bio uses are not known.")
        return {}
    return {repo: pin for repo, pin in found.items() if is_version(pin)}


def polars_bio(out: Path) -> dict:
    release = json.loads(run("curl", "-fsSL", "--retry", "3", PYPI))["info"]["version"]
    if not is_version(release):
        raise SystemExit("the release of polars-bio has an unexpected shape")
    found = {"release": {"polars-bio": release} | release_pins(release), "upstream": None}
    here = os.environ["GITHUB_REPOSITORY"]
    newest = run(
        *("gh", "run", "list", "--repo", here, "--workflow", "wheels.yml", "--branch", "main"),
        # A pull request can bring its own wheels.yml, also from a branch of a fork called main.
        *("--event", "workflow_dispatch"),  # only with write access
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
        folder, name = out / "wheels" / target, f"wheel-{target}"
        if name in names:
            folder.mkdir(parents=True)
            run("gh", "run", "download", newest, "--repo", here, "--name", name, "--dir", folder)
        if not list(folder.glob("*.whl")):
            problem = f"There is no wheel for polars-bio {target}. Look at the runs of wheels.yml."
            if target == "master":
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                    f.write("waiting=true\n")
                raise SystemExit(problem)
            print(problem)
            continue
        commits = json.loads((folder / "commits.json").read_text())
        found[target] = {repo: commits[repo.replace("-", "_")] for repo in REPOS}
    return found


def formats_pins(*options: str) -> tuple[str, list[str]]:
    """The commit of functions that git clones, and the versions of formats that it uses."""
    with tempfile.TemporaryDirectory() as folder:
        options = ("-c", "advice.detachedHead=false", "--depth", "1", *options)
        run("git", "clone", "--quiet", *options, url("functions"), folder)
        found = set()
        for file in Path(folder).glob("datafusion/*/Cargo.toml"):
            crate = tomllib.loads(file.read_text())
            for kind in ("dependencies", "dev-dependencies"):
                for d in crate.get(kind, {}).values():
                    if isinstance(d, dict) and REPOS["formats"] in d.get("git", ""):
                        found.add(d.get("rev") or d.get("tag"))
        return run("git", "-C", folder, "rev-parse", "HEAD"), list(found)


def rust(repo: str) -> dict:
    tag = run("gh", "api", f"repos/biodatageeks/{REPOS[repo]}/releases/latest", "--jq", ".tag_name")
    newest = {name: head(name) for name in REPOS}
    if repo == "formats":
        return {"release": {repo: tag}, "master": newest, "upstream": None}
    commit, used = formats_pins()
    if len(used) != 1:
        raise SystemExit("functions does not use exactly one version of formats")
    release = {repo: tag}
    try:
        _, released = formats_pins("--branch", tag)
    except (subprocess.CalledProcessError, ValueError):
        released = []
        print("The version of formats that the release of functions uses is not known.")
    if len(released) == 1 and is_version(released[0]):
        release["formats"] = released[0]
    upstream = newest | {"functions": commit}
    return {
        "release": release,
        "master": upstream | {"formats": used[0]},
        "upstream": upstream,
    }


def main() -> None:
    if sys.argv[1] == "--check":
        try:
            parse(Path(sys.argv[2]).read_text(encoding="utf-8"))
        except InvalidVersions as e:
            raise SystemExit(str(e)) from None
        return
    repo, out = sys.argv[1], Path(sys.argv[2])
    if repo not in REPOS:
        raise SystemExit("unknown repo")
    out.mkdir(parents=True, exist_ok=True)
    found = polars_bio(out) if repo == "polars-bio" else rust(repo)
    check(found)
    text = json.dumps(found, indent=2)
    (out / "versions.json").write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
