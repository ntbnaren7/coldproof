import pytest

from app import awb


@pytest.mark.parametrize("raw, prefix", [
    ("176-12345675", "176"), ("17612345675", "176"), ("176 12345675", "176"),
    ("074-00000000", "074"), ("125-99999992", "125"),
])
def test_valid(raw, prefix):
    assert awb.prefix_of(raw) == prefix
    assert awb.normalise(raw) == f"{prefix}-{raw[-8:]}"


@pytest.mark.parametrize("raw", [
    "176-12345674",      # wrong check digit
    "176-1234567",       # too short
    "17-612345675",      # bad prefix
    "ABC-12345675",
    "", None, 17612345675,
])
def test_invalid(raw):
    with pytest.raises(awb.InvalidAWB):
        awb.parse(raw)
