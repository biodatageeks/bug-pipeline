from polars_bio import midpoint


def test_midpoint():
    assert midpoint(1, 3) == 2
