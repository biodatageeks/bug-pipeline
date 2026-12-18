import tomllib
from pathlib import Path

import pytest

from bugpipe.link import crates, link, main
from bugpipe.repin import repin

CARGO = (Path(__file__).parent / "fixtures" / "polars_bio_Cargo.toml").read_text()
FORMATS = "https://github.com/biodatageeks/datafusion-bio-formats.git"
FUNCTIONS = "https://github.com/biodatageeks/datafusion-bio-functions.git"


def make_source(root, *names):
    for name in names:
        folder = root / "datafusion" / name.removeprefix("datafusion-")
        folder.mkdir(parents=True)
        (folder / "Cargo.toml").write_text(f'[package]\nname = "{name}"\n')


@pytest.fixture
def polars_bio(tmp_path):
    root = tmp_path / "polars-bio"
    for repo, names in {
        "formats": ("datafusion-bio-format-core", "datafusion-bio-format-vcf"),
        "functions": ("datafusion-bio-function-seq",),
    }.items():
        make_source(root / ".bug-pipeline" / repo, *names)
    (root / "Cargo.toml").write_text(CARGO)
    return root


def test_crates_of_a_source(polars_bio):
    source = polars_bio / ".bug-pipeline/formats"
    (source / "datafusion/README").write_text("not a crate")
    (source / "benchmarks").mkdir()
    assert crates(source) == {
        "datafusion-bio-format-core": "datafusion/bio-format-core",
        "datafusion-bio-format-vcf": "datafusion/bio-format-vcf",
    }


def test_both_repos_are_linked(polars_bio):
    file = polars_bio / "Cargo.toml"
    assert main([str(file), "formats", "functions"]) == 0
    text = file.read_text()
    assert text.startswith(CARGO)  # the rest stays, with the pins of the starting point
    before, after = tomllib.loads(CARGO), tomllib.loads(text)
    assert after.pop("patch") == {
        FORMATS: {
            "datafusion-bio-format-core": {
                "path": ".bug-pipeline/formats/datafusion/bio-format-core"
            },
            "datafusion-bio-format-vcf": {
                "path": ".bug-pipeline/formats/datafusion/bio-format-vcf"
            },
        },
        FUNCTIONS: {
            "datafusion-bio-function-seq": {
                "path": ".bug-pipeline/functions/datafusion/bio-function-seq"
            }
        },
    }
    assert after == before


def test_one_repo_is_linked(polars_bio):
    file = polars_bio / "Cargo.toml"
    main([str(file), "formats"])
    assert set(tomllib.loads(file.read_text())["patch"]) == {FORMATS}


def test_pins_can_still_be_moved(polars_bio):
    """The URL of [patch] is in a line of its own and is no pin."""
    once = link(CARGO, {"formats": {"datafusion-bio-format-vcf": "x"}})
    assert repin(once, "a" * 40, None) == link(
        repin(CARGO, "a" * 40, None), {"formats": {"datafusion-bio-format-vcf": "x"}}
    )


@pytest.mark.parametrize(
    "url", [FORMATS, FORMATS.removesuffix(".git"), FORMATS + "/", FORMATS.upper()]
)
def test_patch_that_is_already_there(url):
    text = CARGO + f'\n[patch."{url}"]\ndatafusion-bio-format-vcf = {{ path = "elsewhere" }}\n'
    with pytest.raises(ValueError, match="already"):
        link(text, {"formats": {"datafusion-bio-format-vcf": "x"}})


def test_other_patches_stay():
    text = CARGO + '\n[patch.crates-io]\nflate2 = { path = "x" }'
    found = tomllib.loads(link(text, {"formats": {"datafusion-bio-format-vcf": "x"}}))["patch"]
    assert set(found) == {"crates-io", FORMATS}


@pytest.mark.parametrize(
    "name", ['x" = 1\n[profile]\n"', "", "datafusion bio", "serde", "datafusion-bio-function-x"]
)
def test_names_that_do_not_belong_to_the_repo(tmp_path, name):
    folder = tmp_path / "datafusion/crate"
    folder.mkdir(parents=True)
    (folder / "Cargo.toml").write_text(f"[package]\nname = '''{name}'''\n")
    with pytest.raises(ValueError):
        link(CARGO, {"formats": crates(tmp_path)})


def test_no_crates_and_unknown_repo(polars_bio):
    with pytest.raises(ValueError):
        link(CARGO, {"formats": {}})
    with pytest.raises(ValueError):
        link(CARGO, {"polars-bio": {"datafusion-bio-format-vcf": "x"}})


def test_a_link_as_cargo_toml_is_refused(polars_bio, tmp_path):
    file = polars_bio / "Cargo.toml"
    other = tmp_path / "other"
    file.rename(other)
    file.symlink_to(other)
    with pytest.raises(ValueError, match="symbolic link"):
        main([str(file), "formats"])
    assert other.read_text() == CARGO


WORKSPACE = """[workspace] # all crates
resolver = "2"
members = ["datafusion/bio-function-seq"]
{exclude}
[workspace.package]
exclude = ["not this one"]
"""


@pytest.mark.parametrize(
    "line,expected",
    [
        ("", [".bug-pipeline"]),
        ("exclude = []\n", [".bug-pipeline"]),
        ('exclude = ["a/b"]\n', [".bug-pipeline", "a/b"]),
        ('exclude = [\n  "a/b", # why\n  "c",\n]\n', [".bug-pipeline", "a/b", "c"]),
    ],
)
def test_sources_are_no_part_of_the_workspace(line, expected):
    text = WORKSPACE.replace("{exclude}", line)
    found = tomllib.loads(link(text, {"formats": {"datafusion-bio-format-vcf": "x"}}))
    assert found.pop("patch")
    assert found["workspace"].pop("exclude") == expected
    before = tomllib.loads(text)
    before["workspace"].pop("exclude", None)
    assert found == before


def test_workspace_in_another_form_is_refused():
    with pytest.raises(ValueError, match="workspace"):
        link('workspace = { members = ["a"] }\n', {"formats": {"datafusion-bio-format-vcf": "x"}})


def test_without_a_workspace_there_is_no_exclude(polars_bio):
    assert "workspace" not in tomllib.loads(
        link(CARGO, {"formats": {"datafusion-bio-format-vcf": "x"}})
    )
