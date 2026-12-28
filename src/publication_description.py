"""Shared syntax for operator descriptions and numbered commit subjects."""
import re

MAX_DESCRIPTION = 120
_DESCRIPTION_BODY = r"[A-Za-z0-9][A-Za-z0-9 .,_/()-]{0,%d}" % (MAX_DESCRIPTION - 1)
DESCRIPTION = re.compile(_DESCRIPTION_BODY)
SUBJECT = re.compile(r"ai-proj:[1-9][0-9]{0,17}-(" + _DESCRIPTION_BODY + r")")
