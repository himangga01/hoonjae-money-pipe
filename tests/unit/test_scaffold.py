"""Project scaffold smoke tests."""

import money_pipe


def test_package_is_importable() -> None:
    """The installed source-layout package can be imported."""
    assert money_pipe.__all__ == ()
