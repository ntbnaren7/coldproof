"""Numbers check (HANDOFF 11.3): every number the model writes must come from the facts.

The facts are first rendered by code into a plain "facts sheet" (the only thing the model
sees). The allowed set is what is printed on that sheet, compared token by token:
  - clock times ("08:50") and dates ("03 Dec 2026") as whole strings,
  - identifiers (AWB numbers, ids with "_", hex fingerprints) as whole strings, so the digits
    inside them never widen the set of allowed numbers,
  - every other number by value, WITH its sign ("-8" never matches "8"), with formatting
    tolerance built in: 6300 mC is printed "6.3 °C", 64000 cents "$640.00" - so "6.3", "640",
    "640.00" all match.
Numbers written as words ("forty", "six hundred") and money written as words ("dollars",
"dirhams") fail outright: the model is told to copy digits from the sheet.

Limitation (shown in the UI): this proves every number appears in the evidence; it cannot
prove a correct number is used in the right place.
"""

import re

from app.ai.validator import numbers

_TIME = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
_DATE = re.compile(r"\b(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* "
                   r"(\d{4})\b")
_ID = re.compile(r"\b\d{3}-\d{8}\b|\b[A-Za-z0-9]*_[A-Za-z0-9_]+\b|\b(?=[0-9a-f]*\d)"
                 r"(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b")
_WORDS = re.compile(
    r"\b(zero|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|"
    r"eighty|ninety|hundred|thousand|million|billion|lakh|crore|dozen|"
    r"dollars?|euros?|pounds?|rupees?|dirhams?|cents?|bucks?|US\$|Rs\.?)\b", re.IGNORECASE)


def _times(text: str) -> set[str]:
    return {f"{int(h):02d}:{m}" for h, m in _TIME.findall(text or "")}


def _dates(text: str) -> set[str]:
    return {f"{int(d)} {mo} {y}" for d, mo, y in _DATE.findall(text or "")}


def _ids(text: str) -> set[str]:
    return set(_ID.findall(text or ""))


def _rest(text: str) -> str:
    return _ID.sub(" ", _DATE.sub(" ", _TIME.sub(" ", text or "")))


def unknown(text: str, sheet: str) -> list[str]:
    """Numbers / times / dates / ids in `text` not on the facts sheet (empty list = pass)."""
    bad = [t for t in sorted(_times(text)) if t not in _times(sheet)]
    bad += [d for d in sorted(_dates(text)) if d not in _dates(sheet)]
    bad += [i for i in sorted(_ids(text)) if i not in _ids(sheet)]
    bad += [m.group(0) for m in _WORDS.finditer(text or "")]
    allowed = {round(n, 6) for n in numbers(_rest(sheet))}
    bad += [f"{n:g}" for n in numbers(_rest(text)) if round(n, 6) not in allowed]
    return bad
