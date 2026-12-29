"""Text hygiene for values that come from files we do not control."""

from __future__ import annotations

import re

# Characters that are illegal in XML 1.0, and therefore in Tally XML and .xlsx files
_ILLEGAL = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def clean(value: str) -> str:
    return _ILLEGAL.sub("", value)
