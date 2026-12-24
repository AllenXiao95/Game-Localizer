"""Advisory review scores. No score grants permission to reuse or publish a translation."""
from __future__ import annotations

from collections import Counter
import unicodedata

DEFAULT_THRESHOLD = 80


def threshold(value):
    if type(value) is not int or not 0 <= value <= 100:
        raise ValueError("Review threshold must be an integer from 0 to 100")
    return value


def semantic_score(code):
    # A declared exclusion is stronger than not finding a listed synonym.
    return {"avoided_rendering": 95, "inconsistent_rendering": 85, "missing_rendering": 70,
            "ambiguous_rendering": 50, "matched": 0}[code]


def _content(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold()
                   if not c.isspace() and not unicodedata.category(c).startswith("P"))


def variant_score(translations: Counter, *, explicit: bool):
    """Rank a single scope, counting each coordinate once. Scores are not probabilities."""
    normalized = Counter()
    for text, count in translations.items():
        normalized[_content(text)] += count
    if len(normalized) < 2:
        return 20, "presentation_only"
    majority = max(normalized.values())
    if majority >= 3 and majority * 5 >= sum(normalized.values()) * 4:
        return (95 if explicit else 85), "dominant_variant"
    if explicit:
        return 90, "explicit_context"
    return 55, "shared_path"
