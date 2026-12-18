from pathlib import Path

import pytest

from bugpipe.cargo_graph import check_graph, main, used_crates

FIXTURES = Path(__file__).parent / "fixtures"
# `cargo tree --locked --target x86_64-unknown-linux-gnu -e normal,build --prefix none
# --format '{p}'` of polars-bio a870b2e, reduced to the lines that name datafusion-bio
# crates or the biodatageeks repos. The "upstream" one is the same tree after repin to
# formats 40dccdb2... and functions 350bdb1b... and `cargo metadata`.
MASTER = (FIXTURES / "cargo_tree_master.txt").read_text()
UPSTREAM = (FIXTURES / "cargo_tree_upstream.txt").read_text()
FORMATS = "40dccdb2d655d066d8360b4f6803c54da89ec7d5"
FUNCTIONS = "350bdb1be95667ec86263891a3e0210b12775bad"
FORMATS_URL = "https://github.com/biodatageeks/datafusion-bio-formats.git"


def test_master_graph_matches_its_pins():
    assert check_graph(MASTER, "v1.17.0", "v0.27.0") == []


def test_upstream_graph_matches_the_commits():
    assert check_graph(UPSTREAM, FORMATS, FUNCTIONS) == []


def test_tag_that_is_not_in_the_graph():
    problems = check_graph(MASTER, "v1.16.0", "v0.27.0")
    assert problems
    assert all("formats" in p for p in problems)


def test_commit_that_is_not_in_the_graph():
    # the graph was built from other commits than commits.json says
    assert check_graph(UPSTREAM, "b" * 40, FUNCTIONS)
    assert check_graph(UPSTREAM, FORMATS, "b" * 40)
    assert check_graph(MASTER, "b" * 40, "v0.27.0")


def test_two_copies_of_the_core_crate():
    # functions pulls formats-core by its own tag while polars-bio uses a commit
    extra = f"datafusion-bio-format-core v1.17.0 ({FORMATS_URL}?tag=v1.17.0#1b35426f)\n"
    problems = check_graph(UPSTREAM + extra, FORMATS, FUNCTIONS)
    assert any("datafusion-bio-format-core" in p and "more than one" in p for p in problems)


def test_two_copies_of_a_crate_from_one_commit_with_different_versions():
    extra = f"datafusion-bio-format-vcf v9.9.9 ({FORMATS_URL}?rev={FORMATS}#40dccdb2)\n"
    assert check_graph(UPSTREAM + extra, FORMATS, FUNCTIONS)


def test_same_repo_at_two_commits_under_different_crates():
    extra = f"datafusion-bio-format-extra v1.0.0 ({FORMATS_URL}?rev={'c' * 40}#cccccccc)\n"
    problems = check_graph(UPSTREAM + extra, FORMATS, FUNCTIONS)
    assert any("formats" in p for p in problems)


def test_bio_crate_from_the_registry_or_a_path():
    assert check_graph(UPSTREAM + "datafusion-bio-format-core v1.17.0\n", FORMATS, FUNCTIONS)
    path = "datafusion-bio-function-seq v0.27.0 (/home/x/datafusion-bio-functions/seq)\n"
    assert check_graph(UPSTREAM + path, FORMATS, FUNCTIONS)


LINKED = UPSTREAM.replace(f"({FORMATS_URL}?rev={FORMATS}#40dccdb2)", "(/src/formats/datafusion/x)")


def test_crates_from_a_folder():
    assert "/src/formats/" in LINKED and "formats.git" not in LINKED
    assert check_graph(LINKED, "/src/formats", FUNCTIONS) == []
    assert check_graph(LINKED, FORMATS, FUNCTIONS)
    assert check_graph(LINKED, "/src/format", FUNCTIONS)
    assert check_graph(UPSTREAM, "/src/formats", FUNCTIONS)


def test_one_crate_that_does_not_come_from_the_folder():
    line = f"datafusion-bio-format-extra v1.0.0 ({FORMATS_URL}?rev={FORMATS}#40dccdb2)\n"
    (problem,) = check_graph(LINKED + line, "/src/formats", FUNCTIONS)
    assert "datafusion-bio-format-extra" in problem and "/src/formats" in problem


def test_repeated_lines_are_not_copies():
    assert check_graph(UPSTREAM + UPSTREAM, FORMATS, FUNCTIONS) == []
    marked = UPSTREAM.replace("\n", " (*)\n")
    assert check_graph(UPSTREAM + marked, FORMATS, FUNCTIONS) == []


def test_empty_graph_fails():
    problems = check_graph("polars-bio v0.38.0 (/w)\n", FORMATS, FUNCTIONS)
    assert any("formats" in p for p in problems) and any("functions" in p for p in problems)


@pytest.mark.parametrize("bad", ["", "main", "abc", "v1\n"])
def test_bad_expected_value(bad):
    with pytest.raises(ValueError):
        check_graph(UPSTREAM, bad, FUNCTIONS)


def test_command_line(tmp_path, capsys):
    tree = tmp_path / "tree.txt"
    tree.write_text(UPSTREAM)
    assert main([str(tree), "--formats", FORMATS, "--functions", FUNCTIONS]) == 0
    tree.write_text(UPSTREAM + f"datafusion-bio-format-core v1.17.0 ({FORMATS_URL}?tag=v1.17.0#1b35426f)\n")
    assert main([str(tree), "--formats", FORMATS, "--functions", FUNCTIONS]) == 1
    assert "more than one" in capsys.readouterr().err


def test_the_crates_that_polars_bio_uses():
    lock = f"""\
version = 4
[[package]]
name = "datafusion-bio-format-bed"
version = "1.17.0"
source = "git+{FORMATS_URL}?tag=v1.17.0#{'1' * 40}"
[[package]]
name = "datafusion-bio-function-seq"
version = "0.27.0"
[[package]]
name = "arrow"
version = "59.3.2"
"""
    assert used_crates(lock) == {"bio-format-bed", "bio-function-seq"}
    with pytest.raises(ValueError, match="datafusion-bio"):
        used_crates("version = 4\n")
