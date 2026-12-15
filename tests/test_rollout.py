import pytest

from zenmanage import crc32b, is_in_bucket


def test_crc32b_deterministic() -> None:
    assert crc32b("salt:user-123") == crc32b("salt:user-123")


def test_is_in_bucket_deterministic() -> None:
    first = is_in_bucket("salt", "user-1", 50)
    second = is_in_bucket("salt", "user-1", 50)
    assert first == second


def test_is_in_bucket_percentage_edges() -> None:
    assert not is_in_bucket("salt", "user-1", 0)
    assert is_in_bucket("salt", "user-1", 100)
    assert not is_in_bucket("salt", None, 100)


@pytest.mark.parametrize(("percentage", "included"), [(-50, False), (-1, False), (101, True)])
def test_is_in_bucket_clamps_the_percentage(percentage: int, included: bool) -> None:
    for number in range(200):
        assert is_in_bucket("salt", f"user-{number}", percentage) is included
    assert not is_in_bucket("salt", None, percentage)
