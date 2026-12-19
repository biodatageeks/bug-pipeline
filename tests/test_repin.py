from pathlib import Path

import pytest

from bugpipe.repin import newer_tag, pins, repin, set_pins

CARGO = (Path(__file__).parent / "fixtures" / "polars_bio_Cargo.toml").read_text()
SHA = "a" * 40
SHA2 = "b" * 40
FORMATS = "https://github.com/biodatageeks/datafusion-bio-formats.git"
FUNCTIONS = "https://github.com/biodatageeks/datafusion-bio-functions.git"


def test_all_formats_pins_move_together():
    out = repin(CARGO, formats=SHA, functions=None)
    assert out.count(f'rev = "{SHA}"') == 17
    assert out.count('tag = "v0.27.0"') == 4


def test_functions_pins_move_together():
    out = repin(CARGO, formats=None, functions=SHA)
    assert out.count(f'rev = "{SHA}"') == 4
    assert out.count('tag = "v1.17.0"') == 17


def test_tag_after_commit():
    assert repin(repin(CARGO, SHA, None), "v1.17.0", None) == CARGO


def test_none_changes_nothing():
    assert repin(CARGO, None, None) == CARGO


def test_other_options_stay():
    out = repin(CARGO, None, SHA)
    assert "default-features = false" in out
    assert (
        f'datafusion-bio-function-pileup = {{ git = "{FUNCTIONS}", '
        f'rev = "{SHA}", default-features = false }}'
    ) in out


def test_rev_replaced_by_rev_and_tag_by_tag():
    once = repin(CARGO, SHA, None)
    assert repin(once, SHA2, None).count(f'rev = "{SHA2}"') == 17
    assert repin(CARGO, "v1.18.0", None).count('tag = "v1.18.0"') == 17


@pytest.mark.parametrize(
    "line",
    [
        f'x = {{ git = "{FORMATS}", tag = "v1.0.0", features = ["a", "b"] }}',
        f'x = {{git="{FORMATS}",rev="{SHA2}"}}',
        f'x = {{ tag = "v1.0.0", git = "{FORMATS}" }}',
        f"x = {{ git = '{FORMATS}', tag = 'v1.0.0' }}",
        f'x = {{ git = "{FORMATS[:-4]}", tag = "v1.0.0" }}',
        f'x = {{ git = "{FORMATS}", tag = "v1.0.0", optional = true }} # note',
    ],
)
def test_ways_of_writing_a_pin(line):
    out = repin(line + "\n", SHA, None)
    assert SHA in out
    assert "v1.0.0" not in out.split("#")[0]
    assert out.endswith("\n")
    assert out.count("\n") == 1
    # whatever else was on the line is still there
    for kept in ("features", "optional", "# note"):
        assert (kept in line) == (kept in out)


def test_commented_lines_stay():
    text = f'# x = {{ git = "{FORMATS}", tag = "v1.0.0" }}\n  #y = {{ git = "{FORMATS}", rev = "{SHA2}" }}\nz = {{ git = "{FORMATS}", tag = "v1.0.0" }}\n'
    out = repin(text, SHA, None)
    assert out.splitlines()[:2] == text.splitlines()[:2]
    assert f'rev = "{SHA}"' in out.splitlines()[2]


def test_other_repos_untouched():
    text = 'a = { git = "https://github.com/zaeleus/noodles.git", rev = "' + SHA2 + '" }\n'
    text += f'b = {{ git = "{FORMATS}", tag = "v1.0.0" }}\n'
    out = repin(text, SHA, None)
    assert out.splitlines()[0] == text.splitlines()[0]


def test_branch_name_raises():
    with pytest.raises(ValueError):
        repin(CARGO, "main", None)
    with pytest.raises(ValueError):
        repin(CARGO, None, "master")


@pytest.mark.parametrize(
    "bad",
    ["", "abc1234", "a" * 39, "a" * 41, "A" * 40, "v1.0\n", 'v1.0"', 'v1"x', "v", "1.17.0"],
)
def test_bad_values_raise(bad):
    with pytest.raises(ValueError):
        repin(CARGO, bad, None)
    with pytest.raises(ValueError):
        repin(CARGO, None, bad)


def test_bad_value_raises_even_without_matching_line():
    with pytest.raises(ValueError):
        repin("[package]\n", "", None)


def test_no_matching_line_raises():
    with pytest.raises(ValueError, match="formats"):
        repin("[package]\nname = 'x'\n", SHA, None)
    only_formats = "\n".join(
        line for line in CARGO.splitlines() if "bio-functions" not in line
    )
    with pytest.raises(ValueError, match="functions"):
        repin(only_formats, None, SHA)
    # a repo that is not being moved does not need to be present
    assert repin(only_formats, SHA, None).count(SHA) == 17


def test_pinless_line_raises():
    with pytest.raises(ValueError):
        repin(f'x = {{ git = "{FORMATS}" }}\n', SHA, None)


def test_pins_reads_what_is_there():
    assert pins(CARGO) == {"formats": "v1.17.0", "functions": "v0.27.0"}
    assert pins(repin(CARGO, SHA, None))["formats"] == SHA


def test_pins_with_mixed_values_raises():
    text = f'a = {{ git = "{FORMATS}", rev = "{SHA2}" }}\nb = {{ git = "{FORMATS}", tag = "v1.0.0" }}\n'
    with pytest.raises(ValueError, match="formats"):
        pins(text)


def test_pins_without_a_pin_raises():
    text = f'a = {{ git = "{FORMATS}", tag = "v1.0.0" }}\n'
    with pytest.raises(ValueError, match="functions"):
        pins(text)


def test_pins_with_a_branch_raises():
    text = f'a = {{ git = "{FORMATS}", branch = "main" }}\n' + f'b = {{ git = "{FUNCTIONS}", tag = "v0.1.0" }}\n'
    with pytest.raises(ValueError, match="formats"):
        pins(text)


def test_pins_with_the_same_value_everywhere_is_fine():
    text = f'a = {{ git = "{FORMATS}", rev = "{SHA2}" }}\nb = {{ git = "{FORMATS}", rev = "{SHA2}" }}\n'
    text += f'c = {{ git = "{FUNCTIONS}", tag = "v0.1.0" }}\n'
    assert pins(text) == {"formats": SHA2, "functions": "v0.1.0"}


def test_newer_tag_compares_by_numbers():
    assert newer_tag("v1.17.10", "v1.17.9") == "v1.17.10"
    assert newer_tag("v1.17.9", "v1.17.10") == "v1.17.10"
    assert newer_tag("v2.0.0", "v1.99.99") == "v2.0.0"
    assert newer_tag("v1.17.1", "v1.17") == "v1.17.1"
    assert newer_tag("v1.17.1", "v1.17.1") == "v1.17.1"


@pytest.mark.parametrize("bad", [SHA, "master", "1.17.1", "v1.17.1-rc.1", "v1..2", "v1.2\n", "v\u0662.1.0", ""])
def test_newer_tag_takes_only_release_tags(bad):
    for a, b in ((bad, "v1.0.0"), ("v1.0.0", bad)):
        with pytest.raises(ValueError):
            newer_tag(a, b)


def test_set_pins_reads_several_files():
    formats = f'x = {{ git = "{FORMATS}", tag = "v1.17.0" }}\n'
    functions = f'y = {{ git = "{FUNCTIONS}", rev = "{SHA}" }}\n'
    assert set_pins([formats, "[workspace]\n", functions, formats]) == {"formats": "v1.17.0", "functions": SHA}
    assert set_pins([formats, "[workspace]\n"]) == {"formats": "v1.17.0"}  # nobody uses functions
    assert set_pins([]) == {}
    assert set_pins([CARGO]) == pins(CARGO)


@pytest.mark.parametrize("other", ['tag = "v1.17.1"', f'rev = "{SHA}"', 'branch = "master"', 'version = "1"'])
def test_set_pins_with_another_pin_in_one_file_raises(other):
    files = [f'x = {{ git = "{FORMATS}", {pin} }}\n' for pin in ('tag = "v1.17.0"', other)]
    with pytest.raises(ValueError, match="formats"):
        set_pins(files)


def test_command_line_rewrites_the_file(tmp_path, capsys):
    from bugpipe.repin import main

    path = tmp_path / "Cargo.toml"
    path.write_text(CARGO)
    assert main([str(path), "--formats", SHA, "--functions", "v0.28.0"]) == 0
    assert path.read_text() == repin(repin(CARGO, SHA, None), None, "v0.28.0")
    assert main([str(path), "--show"]) == 0
    assert capsys.readouterr().out.strip() == (
        '{"formats": "%s", "functions": "v0.28.0"}' % SHA
    )


def test_command_line_keeps_the_line_ends(tmp_path):
    from bugpipe.repin import main

    path = tmp_path / "Cargo.toml"
    path.write_bytes(CARGO.replace("\n", "\r\n").encode())
    assert main([str(path), "--formats", SHA]) == 0
    assert path.read_bytes() == repin(CARGO, SHA, None).replace("\n", "\r\n").encode()


def test_command_line_bad_value_leaves_the_file(tmp_path):
    from bugpipe.repin import main

    path = tmp_path / "Cargo.toml"
    path.write_text(CARGO)
    with pytest.raises(ValueError):
        main([str(path), "--formats", "main"])
    assert path.read_text() == CARGO
