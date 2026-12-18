"""check_patch and parts: the decision rests on what git applies, not on what the text looks like."""

import subprocess

import pytest

from bugpipe.patch import InvalidPatch, TooLarge, check_patch, parts
from source_repo import (
    CRATES_IO,
    FILES,
    FORMATS_URL,
    TAG_COMMIT,
    git,
    git_env,
    make_source,
)

COMMIT = "a" * 40
LIB = "src/lib.rs"


@pytest.fixture
def source(tmp_path):
    return make_source(tmp_path.resolve())


def check(source, size="M", repo="polars-bio", locked=False, **kw):
    patch = source.with_lockfiles() if locked else source.take(repo)
    return check_patch(repo, patch, source.clean, size, **kw)


def refused(source, match, **kw):
    with pytest.raises(InvalidPatch, match=match) as e:
        check(source, **kw)
    assert not isinstance(e.value, TooLarge)


def by_hand(source, text, **kw):
    patch = source.out / "hand.patch"
    source.out.mkdir(exist_ok=True)
    patch.write_bytes(text.encode() if isinstance(text, str) else text)
    return check_patch("polars-bio", patch, source.clean, kw.pop("size", "M"), **kw)


def lines(n):
    return "".join(f"// new {i}\n" for i in range(n))


def test_facts(source):
    source.write("src/new.rs", lines(3))
    source.replace(LIB, "line 1\n", "line one\n")
    source.write("tests/test_new.py", "def test_new():\n    pass\n")
    (source.tree / "src/old.rs").unlink()
    facts = check(source)
    assert facts.repo == "polars-bio"
    assert facts.files == ("src/lib.rs", "src/new.rs", "src/old.rs", "tests/test_new.py")
    assert facts.new_files == {"src/new.rs", "tests/test_new.py"}
    assert facts.lines == 3 + 2 + 1 and not facts.only_tests
    # The id of the tree: whoever applies the patch can compare.
    git("--git-dir", source.clean, "--work-tree", source.tree, "add", "-A", cwd=source.tree)
    written = git("--git-dir", source.clean, "--work-tree", source.tree, "write-tree", cwd=source.tree)
    assert facts.tree == written.strip()


def test_the_crates_that_change(source):
    source.write("datafusion/bio-format-bed/src/lib.rs", "fn new() {}\n")
    source.write("datafusion/bio-format-vcf/tests/new_test.rs", "#[test]\nfn new() {}\n")
    assert check(source, repo="formats").crates == {"bio-format-bed"}


def test_a_checkout_is_a_starting_point_too(source, tmp_path):
    source.write("src/new.rs", "new\n")
    patch = source.take()
    git("clone", "--quiet", source.clean, tmp_path / "checkout", cwd=tmp_path)
    facts = check_patch("polars-bio", patch, tmp_path / "checkout", "S")
    assert facts.files == ("src/new.rs",)
    assert not (tmp_path / "checkout/src/new.rs").exists()
    assert git("status", "--porcelain", cwd=tmp_path / "checkout") == ""


def test_a_folder_without_git_is_an_error_of_the_caller(source, tmp_path):
    source.write("src/new.rs", "new\n")
    patch = source.take()
    (tmp_path / "empty").mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        check_patch("polars-bio", patch, tmp_path / "empty", "S")


@pytest.mark.parametrize("args", [("vepyr", "S"), ("formats", "L"), ("formats", "")])
def test_wrong_arguments_are_not_claude_s_fault(source, args):
    source.write("src/new.rs", "new\n")
    patch = source.take()
    with pytest.raises(ValueError) as e:
        check_patch(args[0], patch, source.clean, args[1])
    assert not isinstance(e.value, InvalidPatch)


# --- size ---


@pytest.mark.parametrize("size, ok", [("S", 100), ("M", 400)])
def test_the_limit_of_a_size(source, size, ok):
    source.write("src/new.rs", lines(ok))
    assert check(source, size).lines == ok
    source.write("src/new.rs", lines(ok + 1))
    with pytest.raises(TooLarge) as e:
        check(source, size)
    assert e.value.lines == ok + 1
    assert e.value.needs == {"S": "M", "M": "L"}[size]


def test_a_small_set_can_need_a_spec_at_once(source):
    source.write("src/new.rs", lines(401))
    with pytest.raises(TooLarge) as e:
        check(source, "S")
    assert e.value.needs == "L"


def test_deleted_lines_count(source):
    source.write("src/new.rs", lines(81))
    source.write(LIB, "")
    with pytest.raises(TooLarge):
        check(source, "S")


def test_what_does_not_count(source):
    source.write("src/new.rs", lines(100))
    source.write("tests/test_new.py", "# x\n" * 1000)
    source.write("datafusion/bio-format-bed/tests/data/x.bed", "chr1\t1\t2\n" * 1000)
    locked = [f'[[package]]\nname = "x{i}"\nversion = "1.0.0"\nsource = "{CRATES_IO}"\n' for i in range(300)]
    source.write("Cargo.lock", (source.tree / "Cargo.lock").read_text() + "\n".join(locked))
    move_pins(source, COMMIT)
    facts = check(source, "S", locked=True, pins=frozenset({COMMIT}))
    assert facts.lines == 100 and "Cargo.lock" in facts.files


def test_tests_inside_the_code_count(source):
    source.write("src/tests/more.rs", lines(101))
    with pytest.raises(TooLarge):
        check(source, "S")


def test_another_change_next_to_a_pin(source):
    move_pins(source, COMMIT)
    source.replace("Cargo.toml", f'format-bed = {{ git = "{FORMATS_URL}",',
                   f'format-bed = {{ optional = true, git = "{FORMATS_URL}",')  # fmt: skip
    refused(source, "dependency", pins=frozenset({COMMIT}))


# --- forbidden paths ---

@pytest.mark.parametrize(
    "name", [".github/workflows/ci.yml", ".gitattributes", "AGENTS.md", "CHANGELOG.md"]
)
def test_a_protected_file_that_is_there(source, name):
    source.write(name, "changed\n")
    refused(source, "may not touch")


def new_file(name, content="x\n", mode="100644"):
    blob = subprocess.run(
        ["git", "hash-object", "--stdin"], input=content.encode(), capture_output=True, env=git_env()
    ).stdout.decode().strip()  # fmt: skip
    body = "".join(f"+{line}\n" for line in content.splitlines())
    n = len(content.splitlines())
    return (
        f"diff --git a/{name} b/{name}\nnew file mode {mode}\nindex {'0' * 40}..{blob}\n"
        f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1{f',{n}' if n > 1 else ''} @@\n{body}"
    )


# By hand, because macOS takes .GitHub for .github.
@pytest.mark.parametrize(
    "name",
    [
        ".github/new.yml",
        ".GitHub/workflows/new.yml",
        "vendor/.github/workflows/new.yml",
        "src/.gitattributes",
        ".GITATTRIBUTES",
        ".gitmodules",
        "CODEOWNERS",
        "docs/CODEOWNERS",
        "codeowners",
        ".claude/settings.json",
        ".Claude/settings.json",
        "src/agents.md",
        "CLAUDE.md",
        "CLAUDE.local.md",
        ".mcp.json",
        "tests/CHANGELOG.md",
        "CHANGELOG.MD.",
        "src/AGENTS.override.md",
        "Agents.Local.md",
        ".agents/skills/x/SKILL.md",
        ".codex/config.toml",
        "docs/review.md",
        "GEMINI.md",
        ".cursor/rules/x.mdc",
        ".cursorrules",
        ".bug-pipeline/formats/x.rs",
        ".cargo/config.toml",
        # More tools that read instructions or settings from a repo.
        "AGENT.md",
        ".rules",
        "CONVENTIONS.md",
        ".aider.conf.yml",
        ".aiderignore",
        ".continue/rules/x.md",
        ".roo/rules/x.md",
        ".roomodes",
        ".kiro/steering/x.md",
        ".junie/guidelines.md",
        ".amazonq/rules/x.md",
        ".opencode/agent/x.md",
        "opencode.json",
        ".vscode/mcp.json",
        ".idea/workspace.xml",
        ".zed/settings.json",
        # Files that run something when the branch is opened or committed.
        ".devcontainer/devcontainer.json",
        ".pre-commit-config.yaml",
        ".envrc",
        # Another index or another toolchain.
        "uv.toml",
        "pip.conf",
        "rust-toolchain",
        "rust-toolchain.toml",
    ],
)
def test_protected_names(source, name):
    with pytest.raises(InvalidPatch, match="may not touch"):
        by_hand(source, new_file(name))


def test_the_form_of_the_patches_by_hand_is_right(source):
    assert by_hand(source, new_file("src/new.rs", "a\nb\n")).lines == 2


def test_deleting_a_protected_file(source):
    (source.tree / ".github/workflows/ci.yml").unlink()
    refused(source, "may not touch")


def test_the_mode_of_a_protected_file(source):
    """Such a patch has no --- and +++ lines."""
    (source.tree / ".github/workflows/ci.yml").chmod(0o755)
    assert b"\n+++" not in source.take().read_bytes()
    refused(source, "may not touch")


@pytest.mark.parametrize("kind", ["rename", "copy"])
@pytest.mark.parametrize(
    "old, new", [("src/old.rs", ".github/workflows/x.yml"), (".github/workflows/ci.yml", "src/x.yml")]
)
def test_a_rename_or_copy_without_a_hunk(source, kind, old, new):
    text = (
        f"diff --git a/{old} b/{new}\nsimilarity index 100%\n"
        f"{kind} from {old}\n{kind} to {new}\n"
    )
    with pytest.raises(InvalidPatch):
        by_hand(source, text)


def test_a_harmless_rename_in_another_form(source):
    """git would apply it, but it is not how take_patch.sh writes it."""
    text = "diff --git a/src/old.rs b/src/new.rs\nsimilarity index 100%\nrename from src/old.rs\nrename to src/new.rs\n"
    with pytest.raises(InvalidPatch, match="form"):
        by_hand(source, text)


def test_names_that_differ_between_the_headers(source):
    good = new_file("src/new.rs")
    for text in (
        good.replace("+++ b/src/new.rs", "+++ b/.github/x.yml"),
        good.replace("diff --git a/src/new.rs b/src/new.rs", "diff --git a/.github/x.yml b/.github/x.yml"),
        good.replace("a/src/new.rs b/src/new.rs", "a/src/new.rs b/.github/x.yml"),
    ):
        with pytest.raises(InvalidPatch):
            by_hand(source, text)


def test_a_quoted_path(source):
    name = r'"b/.git\150ub/x.yml"'  # \150 is an h
    text = new_file("X").replace("a/X b/X", f'"a/.git\\150ub/x.yml" {name}').replace("b/X", name)
    with pytest.raises(InvalidPatch, match="may not touch"):
        by_hand(source, text)


@pytest.mark.parametrize("name", ["src/naïve.rs", "src/a b.rs", "src/a\nb.rs", 'src/a"b.rs', "src/x;y.rs"])
def test_unusual_names(source, name):
    source.write(name, "x\n")
    refused(source, "may only have letters")


@pytest.mark.parametrize("name", ["../x", "src/../../x", ".git/hooks/pre-commit", "src/.GIT/config", "/etc/x"])
def test_paths_that_leave_the_repo(source, name):
    with pytest.raises(InvalidPatch):
        by_hand(source, new_file(name))


def test_a_patch_without_git_s_header(source):
    with pytest.raises(InvalidPatch):
        by_hand(source, "--- /dev/null\n+++ b/.github/x.yml\n@@ -0,0 +1 @@\n+x\n")
    with pytest.raises(InvalidPatch, match="form"):
        by_hand(source, "--- /dev/null\n+++ b/src/x.rs\n@@ -0,0 +1 @@\n+x\n")


@pytest.mark.parametrize("where", ["before", "after"])
def test_text_around_the_change(source, where):
    good = new_file("src/new.rs")
    text = f"a message\n\n{good}" if where == "before" else f"{good}-- \na message\n"
    with pytest.raises(InvalidPatch, match="form"):
        by_hand(source, text)


def test_the_same_file_twice(source):
    first = new_file("src/new.rs")
    second = first.replace("new file mode 100644\n", "").replace("--- /dev/null", "--- a/src/new.rs")
    with pytest.raises(InvalidPatch):
        by_hand(source, first + second.replace("@@ -0,0 +1 @@\n+x", "@@ -1 +1 @@\n-x\n+y"))


@pytest.mark.parametrize("text", ["", "\n", "no patch", "diff --git a/x b/x\n"])
def test_no_patch_at_all(source, text):
    with pytest.raises(InvalidPatch):
        by_hand(source, text)


def test_a_patch_for_another_starting_point(source):
    source.replace(LIB, "line 1\n", "line one\n")
    patch = source.take().read_text().replace("// line 2\n", "// other\n")
    with pytest.raises(InvalidPatch, match="apply"):
        by_hand(source, patch)


# --- forbidden kinds ---


def test_a_link(source):
    (source.tree / "src/link").symlink_to("/etc/passwd")
    refused(source, "link")


def test_a_file_that_becomes_a_link(source):
    (source.tree / LIB).unlink()
    (source.tree / LIB).symlink_to("old.rs")
    refused(source, "link")


def test_a_submodule(source):
    nested = source.tree / "nested"
    nested.mkdir()
    git("init", "--quiet", cwd=nested)
    git("commit", "--quiet", "--allow-empty", "-m", "x", cwd=nested)
    assert b"Subproject commit" in source.take().read_bytes()
    refused(source, "submodule")


@pytest.mark.parametrize(
    "name", ["tests/data/x.bin", "datafusion/bio-format-bed/tests/x.bam", "testing/data/bam/x.bam"]
)
def test_large_binary_files(source, name):
    source.write(name, b"\x00" + b"x" * 199_999)
    check(source)
    source.write(name, b"\x00" + b"x" * 200_000)
    refused(source, "binary")


@pytest.mark.parametrize("content", [b"x" * 200_001 + b"\x00", b"\xff" + b"x" * 200_001])
def test_a_binary_file_that_git_takes_for_text(source, content):
    source.write("tests/data/x.bin", content)
    refused(source, "binary")


@pytest.mark.parametrize("name", ["polars_bio/_helper.so", "data/x.bin", "docs/x.png", "src/x.a"])
def test_a_binary_file_outside_of_the_tests(source, name):
    """It would ship in the wheel or the crate, and a reviewer sees only "binary file"."""
    source.write(name, bytes(range(256)) * 10)
    refused(source, "binary")


def test_a_large_text_file_in_the_tests(source):
    source.write("tests/data/x.bed", "chr1\t1\t2\n" * 50_000)
    assert check(source).lines == 0


def test_code_that_git_shows_as_binary(source):
    source.write("src/new.rs", b"// \x00\n" + lines(200).encode())
    refused(source, "binary")


def test_a_very_large_patch(source):
    source.write("tests/data/x.bed", "chr1\t1\t2\n" * 700_000)
    refused(source, "too large")


def test_a_program_stays_a_program(source):
    source.write("run.sh", "#!/bin/sh\necho\n")
    assert check(source).files == ("run.sh",)


# --- versions ---


@pytest.mark.parametrize(
    "name, old, new",
    [
        ("Cargo.toml", 'version = "0.38.0"', 'version = "0.38.1"'),
        ("Cargo.toml", 'version = "0.38.0"\n', ""),
        ("Cargo.toml", 'version = "0.38.0"', 'version.workspace = true'),
        ("Cargo.toml", "[dependencies]", '[workspace.package]\nversion = "1.0.0"\n\n[dependencies]'),
        ("datafusion/bio-format-bed/Cargo.toml", "1.17.0", "1.18.0"),
        ("pyproject.toml", 'version = "0.38.0"', 'version = "0.38.1"'),
        ("polars_bio/__init__.py", '"0.38.0"', '"0.38.1"'),
        ("polars_bio/__init__.py", "import polars\n", 'import polars\n\n__version__ = "9"\n'),
    ],
)
def test_version_numbers(source, name, old, new):
    source.replace(name, old, new)
    refused(source, "version")


def test_a_new_crate(source):
    source.write("datafusion/bio-format-new/Cargo.toml", '[package]\nname = "new"\nversion = "0.1.0"\n')
    refused(source, "Cargo.toml")


# --- dependencies ---

FOREIGN = [
    'evil = { git = "https://github.com/x/evil" }',
    'evil = { path = "../evil" }',
    'evil = { version = "1", registry = "mine" }',
    'evil = { version = "1", registry-index = "https://example.com" }',
    f'datafusion-bio-format-vcf = {{ git = "{FORMATS_URL}", tag = "v1.17.0" }}',
    "evil.path = '../evil'",
]


@pytest.mark.parametrize("line", FOREIGN)
@pytest.mark.parametrize(
    "table",
    ["dependencies", "dev-dependencies", "build-dependencies", "workspace.dependencies",
     "target.'cfg(unix)'.dependencies", "build_dependencies"],
)  # fmt: skip
def test_git_and_path_dependencies(source, table, line):
    if table == "dependencies":
        source.replace("Cargo.toml", "[dependencies]\n", f"[dependencies]\n{line}\n")
    else:
        source.write("Cargo.toml", (source.tree / "Cargo.toml").read_text() + f"\n[{table}]\n{line}\n")
    refused(source, "dependency")


@pytest.mark.parametrize(
    "text",
    [
        "[dependencies.evil]\ngit = 'https://github.com/x/evil'\n",
        f'[patch."{FORMATS_URL}"]\ndatafusion-bio-format-bed = {{ path = "../formats" }}\n',
        "[patch.crates-io]\narrow = { git = 'https://github.com/x/arrow' }\n",
        "[replace]\n'arrow:59.3.2' = { git = 'https://github.com/x/arrow' }\n",
    ],
)
def test_more_ways_to_another_source(source, text):
    source.write("Cargo.toml", (source.tree / "Cargo.toml").read_text() + "\n" + text)
    refused(source, "dependency")


def test_a_dependency_that_changes_its_source(source):
    source.replace("Cargo.toml", 'arrow = "59.3.2"', 'arrow = { git = "https://github.com/x/arrow" }')
    refused(source, "dependency")


def test_our_repo_under_another_owner(source):
    ours = "github.com/biodatageeks/datafusion-bio-formats"
    source.replace("Cargo.toml", ours, ours.replace("biodatageeks", "x"))
    refused(source, "dependency")


def test_a_manifest_that_cannot_be_read(source):
    source.write("Cargo.toml", "[[[")
    refused(source, "TOML")


def test_a_manifest_under_another_spelling(source):
    source.write("datafusion/new/CARGO.toml", '[dependencies]\nevil = { path = "/x" }\n')
    refused(source, "dependency")


@pytest.mark.parametrize(
    "text",
    [
        '\n[[test]]\nname = "x"\npath = "tests/x.rs"\n',
        "\n[features]\nx = []\n",
        '\n[[test]]\nname = "old_test"\npath = "tests/old_test.rs"\ntest = false\n',
        "\n[lib]\ntest = false\n",
        "\n[lib]\nharness = false\n",
        "\n[profile.test]\nopt-level = 3\n",
        "\n[lints.rust]\nunsafe_code = 'allow'\n",
    ],
)
def test_other_changes_of_a_manifest(source, text):
    """A fix needs no change in a manifest. Some would leave out old tests."""
    source.write("Cargo.toml", (source.tree / "Cargo.toml").read_text() + text)
    refused(source, "Cargo.toml")


def test_tests_that_a_crate_no_longer_finds(source):
    path = "datafusion/bio-format-bed/Cargo.toml"
    source.replace(path, 'version = "1.17.0"\n', 'version = "1.17.0"\nautotests = false\n\n[[test]]\nname = "new_test"\n')
    refused(source, "Cargo.toml")


@pytest.mark.parametrize(
    "old, new",
    [
        ('arrow = "59.3.2"', 'arrow = "59.3.2"\nevil-typo-crate = "0.1"'),
        ('arrow = "59.3.2"', 'arrow = "59.3.3"'),
        ('arrow = "59.3.2"', 'arrow = { version = "59.3.2", features = ["ffi"] }'),
        ('arrow = "59.3.2"\n', ""),
        ("[dependencies]", '[dev-dependencies]\nevil = "1"\n\n[dependencies]'),
        ("[dependencies]", '[target.\'cfg(unix)\'.build-dependencies]\nevil = "1"\n\n[dependencies]'),
        ("[dependencies]", '[workspace.dependencies]\nevil = "1"\n\n[dependencies]'),
    ],
)
def test_dependencies_from_crates_io(source, old, new):
    """A crate's build.rs runs in every later build, the CI of the repo too."""
    source.replace("Cargo.toml", old, new)
    refused(source, "dependency")


def test_a_new_crate_with_a_dependency(source):
    manifest = '[package]\nname = "new"\nversion = "0.1.0"\n\n[dependencies]\nx = "1"\n'
    source.write("datafusion/bio-format-new/Cargo.toml", manifest)
    refused(source, "dependency")


@pytest.mark.parametrize(
    "old, new",
    [
        ('"polars>=1.40.0,<2.2"', '"polars @ git+https://github.com/x/polars"'),
        ('"polars>=1.40.0,<2.2"', '"polars>=1.40.0,<2.2", "x @ https://example.com/x.whl"'),
        ("[dependency-groups]", '[project.optional-dependencies]\nx = ["x @ file:///x"]\n\n[dependency-groups]'),
        ('["maturin>=1.0,<2.0"]', '["maturin @ git+https://github.com/x/maturin"]'),
        ("[dependency-groups]", '[tool.uv.sources]\npolars = { path = "x" }\n\n[dependency-groups]'),
        ("[dependency-groups]", '[[tool.uv.index]]\nurl = "https://example.com"\n\n[dependency-groups]'),
    ],
)
def test_python_dependencies(source, old, new):
    source.replace("pyproject.toml", old, new)
    refused(source, "dependency")


@pytest.mark.parametrize(
    "line", ["git+https://github.com/x/y", "x @ https://example.com/x.whl", "-e .", "--index-url x", "./x", " /x"]
)
def test_requirement_files(source, line):
    source.write("requirements.txt", f"polars\n{line}\n")
    refused(source, "dependency")


@pytest.mark.parametrize(
    "old, new",
    [
        ('"polars>=1.40.0,<2.2"', '"polars>=1.40.0,<2.2", "reqeusts"'),
        ('"polars>=1.40.0,<2.2"', '"polars>=1.40.0,<2.3"'),
        ('"maturin>=1.0,<2.0"', '"maturin>=1.0,<2.0", "evil-backend"'),
        ("[build-system]", '[build-system]\nbuild-backend = "evil"'),
        ("[dependency-groups]", '[project.optional-dependencies]\nx = ["x"]\n\n[dependency-groups]'),
        ("[dependency-groups]", '[dependency-groups]\ntest = ["x"]'),
        ("[dependency-groups]", '[tool.maturin]\nfeatures = ["x"]\n\n[dependency-groups]'),
    ],
)
def test_python_dependencies_from_pypi(source, old, new):
    source.replace("pyproject.toml", old, new)
    refused(source, "dependency")


@pytest.mark.parametrize("name", ["requirements.txt", "docs/requirements-dev.txt", "environment.yml", "meta.yaml"])
def test_other_files_with_dependencies(source, name):
    source.write(name, "polars\npytest\n")
    refused(source, "dependency")


def test_other_changes_of_pyproject(source):
    source.write("pyproject.toml", (source.tree / "pyproject.toml").read_text() + '\n[tool.ruff]\nline-length = 100\n')
    check(source)


# --- pins ---


def move_pins(source, commit, lock=True, sha=None):
    for crate in ("bed", "core"):
        source.replace(
            "Cargo.toml",
            f'datafusion-bio-format-{crate} = {{ git = "{FORMATS_URL}", tag = "v1.17.0" }}',
            f'datafusion-bio-format-{crate} = {{ git = "{FORMATS_URL}", rev = "{commit}" }}',
        )
    if lock:
        source.replace(
            "Cargo.lock", f"{FORMATS_URL}?tag=v1.17.0#{TAG_COMMIT}", f"{FORMATS_URL}?rev={commit}#{sha or commit}"
        )


def test_a_pin_moves_only_to_a_commit_that_the_pipeline_names(source):
    """GitHub serves the commits of every fork under the address of our repo."""
    move_pins(source, COMMIT)
    facts = check(source, "S", locked=True, pins=frozenset({COMMIT}))
    assert facts.lines == 0 and not facts.only_tests
    refused(source, "new source", locked=True)  # the lockfile comes first
    refused(source, "pin")
    refused(source, "pin", pins=frozenset({"b" * 40}))


@pytest.mark.parametrize("new", ['tag = "v9.9.9"', 'branch = "master"', 'rev = "refs/pull/1/head"'])
def test_other_pins(source, new):
    source.replace("Cargo.toml", 'tag = "v1.17.0"', new)
    refused(source, "pin", pins=frozenset({COMMIT}))


def test_a_pin_of_the_other_repo(source):
    """functions has this tag, formats has not."""
    source.replace("Cargo.toml", f'format-bed = {{ git = "{FORMATS_URL}", tag = "v1.17.0"',
                   f'format-bed = {{ git = "{FORMATS_URL}", tag = "v0.27.0"')  # fmt: skip
    refused(source, "pin")


def test_a_lockfile_that_names_another_commit(source):
    move_pins(source, COMMIT, sha="b" * 40)
    refused(source, "Cargo.lock", locked=True, pins=frozenset({COMMIT}))


@pytest.mark.parametrize(
    "new",
    [
        f"git+{FORMATS_URL}?tag=v1.17.0#{'b' * 40}",
        "git+https://github.com/x/evil#" + "b" * 40,
        "registry+https://example.com/index",
    ],
)
def test_a_new_source_in_the_lockfile(source, new):
    source.replace("Cargo.lock", f"git+{FORMATS_URL}?tag=v1.17.0#{TAG_COMMIT}", new)
    refused(source, "Cargo.lock", locked=True)


def test_a_lockfile_left_from_a_build_with_a_local_folder(source):
    source.replace("Cargo.lock", f'source = "git+{FORMATS_URL}?tag=v1.17.0#{TAG_COMMIT}"\n', "")
    refused(source, "Cargo.lock", locked=True)


def test_the_lockfile_of_python(source):
    source.write("uv.lock", "version = 2\n")
    refused(source, "Python packages", locked=True)


# --- tests that the proof cannot run ---


@pytest.mark.parametrize(
    "line",
    [
        "import cooler",
        "    from hypothesis import given",
        "import bioframe as bf",
        "import pandas, bioframe",
        "bf = importlib.import_module('bioframe')",
        "cooler = __import__('cooler')",
    ],
)
def test_packages_that_the_proof_does_not_have(source, line):
    source.write("tests/test_new.py", f"import polars\n{line}\n")
    refused(source, "cooler")


def test_packages_that_the_proof_has(source):
    source.write("tests/test_new.py", "import pandas\nimport pysam\n# import cooler would not work\n")
    source.write("tests/test_old.py", "import bioframe\n")  # runs only in the CI
    check(source)


# --- tokens ---

TOKEN = "ghs_" + "Ab1" * 12


@pytest.mark.parametrize("name", ["src/new.rs", "tests/data/x.bin", "tests/test_new.py"])
def test_a_token(source, name):
    source.write(name, f"x = '{TOKEN}'\n" + ("\x00" if name.endswith("bin") else ""))
    with pytest.raises(InvalidPatch, match="token") as e:
        check(source)
    assert TOKEN not in str(e.value)


@pytest.mark.parametrize("content", ["x\n", ""])  # an empty file has no +++ line
def test_a_token_in_a_name(source, content):
    source.write(f"src/{TOKEN}", content)
    refused(source, "name of a file")


def test_a_word_that_only_looks_like_a_token(source):
    source.write("src/new.rs", "let highs_list = 1;\n")
    check(source)


def test_the_message_names_no_path_of_the_patch(source):
    source.write(".github/a-hidden-message", "x\n")
    with pytest.raises(InvalidPatch) as e:
        check(source)
    assert "hidden" not in str(e.value)


# --- parts ---


def test_parts(source):
    source.write("src/new.rs", "new\ndiff --git a/x b/x\n")
    source.write("tests/test_new.py", "def test_new():\n    pass\n")
    source.write("tests/data/x.bin", b"\x00\xff" * 500)
    source.write("datafusion/bio-format-bed/tests/new_test.rs", "#[test]\nfn new() {}\n")
    source.replace(LIB, "line 1\n", "line one\n")
    patch = source.take()
    check_patch("polars-bio", patch, source.clean, "S")
    tests, rest = parts(patch)

    def names(text):
        return [line.split(b" b/")[1].decode() for line in text.splitlines() if line.startswith(b"diff --git ")]

    assert names(tests) == ["datafusion/bio-format-bed/tests/new_test.rs", "tests/data/x.bin", "tests/test_new.py"]
    assert names(rest) == ["src/lib.rs", "src/new.rs"]
    # Each applies on its own, and both give the same as the whole patch.
    facts = [by_hand(source, part) for part in (tests, rest)]
    assert facts[0].only_tests and not facts[1].only_tests


def test_a_patch_with_only_tests(source):
    source.write("tests/test_new.py", "def test_new():\n    pass\n")
    patch = source.take()
    facts = check_patch("polars-bio", patch, source.clean, "S")
    assert facts.only_tests and facts.lines == 0
    assert parts(patch) == (patch.read_bytes(), b"")


def test_tests_inside_the_code_are_not_the_tests(source):
    source.write("datafusion/bio-format-bed/src/tests/x.rs", "x\n")
    source.write("other/tests/x.rs", "x\n")
    tests, rest = parts(source.take())
    assert tests == b"" and rest


def test_tests_that_need_the_rest_to_apply(tmp_path):
    """The proof applies the tests alone."""
    source = make_source(tmp_path.resolve(), FILES | {"datafusion/old/tests": "a file\n"})
    (source.tree / "datafusion/old/tests").unlink()
    source.write("datafusion/old/tests/new.rs", "x\n")
    refused(source, "apply")


@pytest.mark.parametrize(
    "text",
    ["", "x", "\n" + new_file("src/a.rs"), new_file("src/a b.rs"),
     new_file("X").replace("a/X b/X", "a/tests/x.py b/src/x.py")],
)  # fmt: skip
def test_parts_of_something_else(tmp_path, text):
    patch = tmp_path / "x.patch"
    patch.write_text(text)
    with pytest.raises(InvalidPatch):
        parts(patch)


# --- tests that disappear ---


@pytest.mark.parametrize(
    "name", ["tests/test_old.py", "datafusion/bio-format-bed/tests/old_test.rs", "testing/data/old.csv"]
)
def test_deleting_a_test(tmp_path, name):
    source = make_source(tmp_path.resolve(), FILES | {"testing/data/old.csv": "a\n"})
    (source.tree / name).unlink()
    refused(source, "delete")


@pytest.mark.parametrize(
    "name, line",
    [
        ("tests/test_old.py", "@pytest.mark.skip"),
        ("tests/test_old.py", "@pytest.mark.skipif(True, reason='x')"),
        ("tests/test_old.py", "@pytest.mark.xfail"),
        ("tests/test_old.py", "    pytest.skip('x')"),
        ("tests/test_new.py", "x = pytest.importorskip('x')"),
        ("tests/test_new.py", "collect_ignore = ['test_old.py']"),
        ("tests/test_new.py", "def pytest_collection_modifyitems(items):"),
        ("tests/test_new.py", "@unittest.skip('x')"),
        ("datafusion/bio-format-bed/tests/old_test.rs", "#[ignore]"),
        ("datafusion/bio-format-bed/tests/old_test.rs", '#[ignore = "slow"]'),
        ("datafusion/bio-format-bed/tests/old_test.rs", "#[cfg_attr(unix, ignore)]"),
        ("datafusion/bio-format-bed/tests/old_test.rs", "#[cfg(any())]"),
        ("src/lib.rs", "#[ignore]"),
    ],
)
def test_skipping_a_test(source, name, line):
    path = source.tree / name
    source.write(name, (path.read_text() if path.exists() else "") + f"{line}\n")
    refused(source, "skip")


@pytest.mark.parametrize(
    "name, content",
    [
        ("pytest.ini", "[pytest]\naddopts = --deselect tests/test_old.py::test_old\n"),
        (".pytest.ini", "[pytest]\naddopts = -k 'not test_old'\n"),
        ("pytest.toml", '[pytest]\ntestpaths = ["tests/test_new.py"]\n'),
        (".pytest.toml", '[pytest]\ntestpaths = ["tests/test_new.py"]\n'),
        ("tox.ini", "[pytest]\naddopts = -k 'not old'\n"),
        ("setup.cfg", "[tool:pytest]\naddopts = -k 'not old'\n"),
        ("tests/conftest.py", "import pytest\n"),
        (".config/nextest.toml", "[profile.default]\ndefault-filter = 'not test(old)'\n"),
    ],
)
def test_the_settings_of_the_tests(source, name, content):
    source.write(name, content)
    refused(source, "settings of the tests")


def test_the_settings_of_the_tests_in_pyproject(source):
    text = '\n[tool.pytest.ini_options]\naddopts = "-k \'not old\'"\n'
    source.write("pyproject.toml", (source.tree / "pyproject.toml").read_text() + text)
    refused(source, "settings of the tests")


def test_words_that_only_look_like_a_skip(source):
    source.write("tests/test_new.py", "def test_new():\n    rows = skip_header(x)\n    assert ignore_case\n")
    source.write("datafusion/bio-format-bed/tests/new_test.rs", "#[test]\nfn t() { v.iter().skip(1); }\n")
    check(source)


def test_edits_of_existing_tests_count(source):
    """New test files do not count, but what changes in the old ones does."""
    source.write("tests/test_old.py", lines(101))
    with pytest.raises(TooLarge):
        check(source, "S")
    source.write("tests/test_old.py", "def test_old():\n    pass\n")
    source.write("datafusion/bio-format-bed/tests/old_test.rs", "#[test]\nfn old() { assert!(true) }\n")
    assert check(source).lines == 2


# --- code that hides in the tests ---


@pytest.mark.parametrize(
    "name, line",
    [
        ("datafusion/bio-format-bed/src/lib.rs", 'include!("../tests/impl_part.rs");'),
        ("datafusion/bio-format-bed/src/lib.rs", 'include!(concat!(env!("CARGO_MANIFEST_DIR"), "/tes", "ts/impl_", "part.rs"));'),
        ("datafusion/bio-format-bed/src/lib.rs", 'include!(concat!(env!("OUT_DIR"), "/generated.rs"));'),
        ("datafusion/bio-format-bed/src/lib.rs", "    include ! (\"x.rs\");"),
        # Over two lines, with a comment, and a path on an inline module that names a folder.
        ("datafusion/bio-format-bed/src/lib.rs",
         'include\n!(concat!(env!("CARGO_MANIFEST_DIR"), "/tes", "ts/impl_", "part.rs"));'),
        ("datafusion/bio-format-bed/src/lib.rs",
         'include /* c */ ! (concat!(env!("CARGO_MANIFEST_DIR"), "/tes", "ts/impl_", "part.rs"));'),
        ("datafusion/bio-format-bed/src/lib.rs",
         '#[cfg_attr(all(), path = "../tests")]\nmod t {\n    pub mod impl_part;\n}'),
        ("datafusion/bio-format-bed/src/lib.rs", '#[\n    path = "../tests/impl_part.rs"]\nmod x;'),
        ("datafusion/bio-format-bed/src/lib.rs", '#![cfg_attr(all(), path = "x")]'),
        ("datafusion/bio-format-bed/src/lib.rs", 'const U: &str = "http://x"; include!("y.rs");'),
        ("datafusion/bio-format-bed/src/lib.rs", '#[path = "../tests/impl_part.rs"]'),
        ("datafusion/bio-format-bed/src/lib.rs", '#[path = "other.rs"]'),
        ("datafusion/bio-format-bed/build.rs", 'let x = std::fs::read("tests/impl_part.rs");'),
        ("polars_bio/io.py", "from tests.impl_part import helper"),
        ("polars_bio/io.py", "sys.path.insert(0, 'x')"),
    ],
)
def test_code_from_a_test_folder(source, name, line):
    source.write("datafusion/bio-format-bed/tests/impl_part.rs", lines(600))
    source.write(name, f"{line}\n")
    refused(source, "test folder")


@pytest.mark.parametrize(
    "old, new",
    [
        ('version = "1.17.0"\n', 'version = "1.17.0"\n\n[lib]\npath = "tests/impl_part.rs"\n'),
        ('version = "1.17.0"\n', 'version = "1.17.0"\n\n[[bin]]\nname = "x"\npath = "../../testing/x.rs"\n'),
        ('version = "1.17.0"\n', 'version = "1.17.0"\nbuild = "tests/b.rs"\n'),
    ],
)
def test_a_manifest_that_builds_from_a_test_folder(source, old, new):
    source.replace("datafusion/bio-format-bed/Cargo.toml", old, new)
    refused(source, "Cargo.toml")


def test_what_only_looks_like_an_include(tmp_path):
    """Comments, strings and other attributes; and an include! that was there already."""
    old = 'mod gen {\n    include!("generated.rs");\n}\n'
    source = make_source(tmp_path.resolve(), FILES | {"datafusion/bio-format-bed/src/gen.rs": old})
    text = old + '// include!("x.rs")\n/* #[path = "x"] */\nconst A: &str = "include!(x) #[path = y]";\n'
    text += "const B: char = '\"';\nconst C: &str = r#\"include!(\"x\")\"#;\n#[cfg_attr(test, derive(Debug))]\nstruct S<'a>(&'a str);\n"
    source.write("datafusion/bio-format-bed/src/gen.rs", text)
    check(source, repo="formats")


def test_a_new_test_file_without_a_test_counts(source):
    """Code put into a test folder, whichever way the code then reaches it."""
    source.write("datafusion/bio-format-bed/tests/impl_part.rs", lines(150))
    with pytest.raises(TooLarge):
        check(source, "S", repo="formats")
    for attribute in ("#[test]", "#[tokio::test]", "#[rstest]", "#[tokio::test(flavor = \"multi_thread\")]"):
        source.write("datafusion/bio-format-bed/tests/impl_part.rs", f"{attribute}\nfn t() {{}}\n" + lines(150))
        assert check(source, "S", repo="formats").lines == 0


def test_data_from_a_test_folder(source):
    """formats reads fixtures like this in the unit tests in src/."""
    text = '#[test]\nfn t() {\n    let x = include_bytes!("../../../testing/data/merge/input.csv");\n'
    text += '    let y = include_str!("../tests/data/x.txt");\n}\n'
    source.write("datafusion/bio-format-bed/src/tests.rs", text)
    assert check(source, repo="formats").lines == 5


def test_a_test_file_that_the_code_names_counts(source):
    """In case the name is put together in a way that the check above does not see."""
    source.write("datafusion/bio-format-bed/tests/impl_part.rs", lines(150))
    source.write("datafusion/bio-format-bed/src/lib.rs", 'const X: &[u8] = include_bytes!(\n    "../tests/impl_part.rs");\n')
    with pytest.raises(TooLarge):
        check(source, "S")


# --- fixtures ---


def test_fixtures_in_testing_are_tests(source):
    """formats and functions keep test data in testing/data; the proof needs them on the start side."""
    source.write("testing/data/merge/touching.csv", "a,b\n" * 150)
    source.write("datafusion/bio-format-bed/tests/new_test.rs", "#[test]\nfn t() {}\n")
    source.write("datafusion/bio-format-bed/src/lib.rs", "fn bed() { 1 }\n")
    facts = check(source, "S", repo="formats")
    assert facts.lines == 2
    tests, rest = parts(source.out / "formats.patch")
    assert b"touching.csv" in tests and b"touching.csv" not in rest


# --- what a reviewer cannot see ---


@pytest.mark.parametrize("char", ["\u202e", "\u2066", "\u2069", "\u200b", "\u200f", "\ufeff", "\u2028", "\u00ad"])
@pytest.mark.parametrize(
    "name", ["polars_bio/io.py", "datafusion/bio-format-bed/Cargo.toml", "run.sh", "README.md", "tests/test_new.py"]
)
def test_invisible_characters(source, name, char):
    text = (source.tree / name).read_text() if (source.tree / name).exists() else ""
    source.write(name, text + f"x = 'admin{char}' # ok\n")
    refused(source, "invisible")


def test_a_byte_order_mark_at_the_start(source):
    source.write("docs/new.md", "\ufeff# Title\n")
    check(source)


def test_invisible_characters_that_were_there(tmp_path):
    source = make_source(tmp_path.resolve(), FILES | {"docs/x.md": "a\u200bb\n"})
    source.write("docs/x.md", "a\u200bb\nc\n")
    check(source)


@pytest.mark.parametrize("new", ["src/Old.rs", "Tests/test_x.py", "SRC/x.rs"])
def test_names_that_differ_only_in_case(source, new):
    """On a Mac or Windows, one would take the place of the other."""
    with pytest.raises(InvalidPatch, match="case"):
        by_hand(source, new_file(new))


def test_two_new_names_that_differ_only_in_case(source):
    with pytest.raises(InvalidPatch, match="case"):
        by_hand(source, new_file("src/A.rs") + new_file("src/a.rs"))
