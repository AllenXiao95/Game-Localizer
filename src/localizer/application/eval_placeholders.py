"""Independent placeholder checks for EvalCase. Never format or resolve supplied fields."""
from __future__ import annotations

import re
from collections.abc import Iterator
from string import Formatter


# Capture the argument selected by the conversion and by each dynamic size.
# Keep the entire specifier as one token, including flags, precision and length.
_PRINTF = re.compile(
    r"%%|%(?:(?P<key>\([^)]+\))|(?P<value>[0-9]+)\$)?"
    r"[-+ #0']*(?:[1-9][0-9]*|(?P<width>\*(?:[0-9]+\$)?))?"
    r"(?:\.(?:[0-9]*|(?P<precision>\*(?:[0-9]+\$)?)))?"
    r"(?:hh|ll|[hlLzjt])?[diuoxXfFeEgGcsarAp]"
    # A recognizable indexed/star prefix with no full conversion must not
    # disappear from both token lists, even when the same defect is repeated.
    r"|(?P<invalid>%(?:[0-9]+\$|[-+ #0']*(?:\*|(?:[1-9][0-9]*)?\.\*)))"
)
_ICU_PREFIX = re.compile(r"\{\s*[\w.-]+\s*,")
_ICU_TYPES = {"number", "date", "time", "spellout", "ordinal", "duration"}
_FORMATTER = Formatter()


class UnsupportedPlaceholder(ValueError):
    """A pattern outside the supported grammar must not pass as two empty token lists."""


def _implicit_printf(match: re.Match[str]) -> bool:
    value = match["value"]
    if match["invalid"] or (value and not value.strip("0")):
        raise UnsupportedPlaceholder("unsupported_printf_pattern")
    for size in (match["width"], match["precision"]):
        if not size:
            continue
        # A dynamic argument must use the same addressing mode as its value.
        indexed = size != "*"
        if match["key"] or indexed != bool(value) or (indexed and not size[1:-1].strip("0")):
            raise UnsupportedPlaceholder("unsupported_printf_pattern")
    return not (value or match["key"])


def _validate_icu(token: str) -> None:
    # Commas and colons inside a style (e.g. #,##0.00 or ::currency/USD)
    # belong to the same argument. Preserve the full spelling for comparison.
    parts = [part.strip() for part in token[1:-1].split(",", 2)]
    if (
        not re.fullmatch(r"[\w.-]+", parts[0])
        or (len(parts) > 1 and parts[1] not in _ICU_TYPES)
        or (len(parts) == 3 and not parts[2])
    ):
        raise UnsupportedPlaceholder("unsupported_icu_pattern")


def _python_positional(token: str) -> bool:
    """Validate one field and its dynamic format spec without evaluating attributes."""
    try:
        _, name, spec, conversion = next(_FORMATTER.parse(token))
        if name is None or conversion not in (None, "s", "r", "a"):
            raise ValueError
        positional = not name or name.startswith((".", "["))
        for _, nested, inner, conv in _FORMATTER.parse(spec):
            if nested is None:
                continue
            if "{" in inner or "}" in inner or conv not in (None, "s", "r", "a"):
                raise ValueError
            if not nested or nested.startswith((".", "[")):
                positional = True
        return positional
    except (ValueError, StopIteration):
        raise UnsupportedPlaceholder("unsupported_python_pattern") from None


def _brace_fields(text: str, syntax: str) -> Iterator[tuple[int, int, bool]]:
    """Yield complete spans. A dynamic width stays attached to its owning value."""
    i = 0
    quoted = False
    while i < len(text):
        ch = text[i]
        if syntax == "icu" and ch == "'":
            if text.startswith("''", i):
                i += 2
                continue
            if quoted or text.startswith(("{", "}"), i + 1):
                quoted = not quoted
            i += 1
            continue
        if quoted or ch not in "{}":
            i += 1
            continue
        if syntax != "icu" and text.startswith(("{{", "}}"), i):
            i += 2
            continue

        icu = syntax == "icu" or (syntax == "auto" and _ICU_PREFIX.match(text, i) is not None)
        error = "unsupported_icu_pattern" if icu else "unsupported_python_pattern"
        if ch == "}":
            raise UnsupportedPlaceholder(error)
        start = i
        depth = 1
        i += 1
        while i < len(text) and depth:
            if text[i] == "{":
                if icu:
                    raise UnsupportedPlaceholder(error)
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
        if depth:
            raise UnsupportedPlaceholder(error)
        token = text[start:i]
        if icu:
            _validate_icu(token)
            yield start, i, False
        else:
            yield start, i, _python_positional(token)


def placeholders(text: str, syntax: str, literals: list[str]) -> tuple[list[str], bool]:
    """Return tokens in source order and whether any depend on implicit positions."""
    if syntax == "custom":
        pattern = "|".join(map(re.escape, sorted(literals, key=len, reverse=True)))
        return re.findall(pattern, text), False

    tokens = []
    positional = False

    def append_printf(start: int, end: int) -> None:
        nonlocal positional
        if syntax not in ("printf", "auto"):
            return
        for match in _PRINTF.finditer(text, start, end):
            token = match[0]
            if token == "%%":
                continue
            # In auto mode a percentage followed by a word (e.g. "50% off")
            # isn't a space-flag conversion. Explicit printf keeps its grammar.
            if (syntax == "auto" and match.start() and text[match.start() - 1].isdecimal()
                    and token[1:-1].isspace() and token[-1].isalpha()
                    and match.end() < end and text[match.end()].isalpha()):
                continue
            positional |= _implicit_printf(match)
            tokens.append(token)

    cursor = 0
    if syntax != "printf":
        for start, end, implicit in _brace_fields(text, syntax):
            append_printf(cursor, start)
            tokens.append(text[start:end])
            positional |= implicit
            cursor = end
    append_printf(cursor, len(text))
    return tokens, positional
