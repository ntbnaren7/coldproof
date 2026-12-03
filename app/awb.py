"""Air waybill numbers: 3-digit airline prefix + 8-digit serial whose last digit is a mod-7 check
digit of the first 7 (IATA convention). e.g. 176-12345675: 1234567 mod 7 = 5.
"""

import re

_AWB_RE = re.compile(r"^(\d{3})[- ]?(\d{8})$")


class InvalidAWB(ValueError):
    pass


def parse(awb: str) -> tuple[str, str]:
    """Return (prefix, serial8) for a valid AWB, else raise InvalidAWB."""
    m = _AWB_RE.match(awb.strip()) if isinstance(awb, str) else None
    if not m:
        raise InvalidAWB(f"AWB must look like 176-12345675, got {awb!r}")
    prefix, serial = m.groups()
    if int(serial[:7]) % 7 != int(serial[7]):
        raise InvalidAWB(f"AWB {awb!r} fails the mod-7 check digit")
    return prefix, serial


def normalise(awb: str) -> str:
    prefix, serial = parse(awb)
    return f"{prefix}-{serial}"


def prefix_of(awb: str) -> str:
    return parse(awb)[0]
