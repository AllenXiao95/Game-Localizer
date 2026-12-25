"""Check numbered batches independently, then replay native responses offline."""
from __future__ import annotations

import re

from localizer.application.response_parser import ResponseParser
from localizer.ports.provider import ProviderResponse

_ITEM = re.compile(r"^\[([0-9]+)](.*)$")
_EMBEDDED = re.compile(r"\[\d+]")
_BRACKET = re.compile(r"^\s*\[\s*\d+")
_BULLET = re.compile(r"^\s*([0-9]+)\)")


def _malformed_marker(line):
    # Reject indented, spaced or unterminated numeric boundaries. A complete
    # bracket containing a unit, ratio or other text is ordinary content.
    prefix = _BRACKET.match(line)
    return prefix is not None and ("]" not in line or line[prefix.end():].lstrip().startswith("]"))


def _structure(raw, opts):
    if not raw or not raw.strip():
        return "protocol_missing_item", {"actual": 0}
    lines = raw.replace("\r\n", "\n").rstrip().split("\n")
    end = opts.get("terminator")
    if end and lines[-1].strip() != end:
        return "protocol_missing_terminator", {"line": len(lines)}
    if end or lines[-1].strip() == ResponseParser.END_SENTINEL:
        lines.pop()

    count = 0
    content = False
    in_list = False
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        if line.strip() in (end, ResponseParser.END_SENTINEL):
            return "protocol_malformed_terminator", {"line": number}
        item = _ITEM.match(line)
        if item:
            if (count and not content) or item[1] != str(count + 1):
                return "protocol_malformed_item", {"line": number, "index": count + 1}
            count += 1
            content = False
            in_list = False
            line = item[2]
        elif not count or _malformed_marker(line):
            return "protocol_malformed_item", {"line": number, "index": count + 1}
        bullet = _BULLET.match(line)
        if bullet:
            # An isolated next number can be a damaged batch boundary. A list
            # begun within this translation cannot continue into another one.
            if not item and not in_list and bullet[1] == str(count + 1):
                return "protocol_malformed_item", {"line": number, "index": count + 1}
            in_list = True
        if _EMBEDDED.search(line):
            return "protocol_malformed_item", {"line": number, "index": count}
        content |= bool(line.strip())
    if count and not content:
        return "protocol_malformed_item", {"index": count}
    expected = opts.get("expected_items", 1)
    if count < expected or (count > expected and not opts.get("allow_extra_items")):
        return ("protocol_missing_item" if count < expected else "protocol_extra_item",
                {"expected": expected, "actual": count})
    return "", {"actual": count}


def protocol(raw, opts, finish_reason=None):
    if finish_reason == "length":
        return "protocol_truncated", {"finish_reason": "length"}
    code, evidence = _structure(raw, opts)
    if code:
        return code, evidence
    # Only replay the production dialect. Bound the count by the items actually
    # present, never by an unrestricted expected_items value from a fixture.
    if opts.get("terminator", ResponseParser.END_SENTINEL) == ResponseParser.END_SENTINEL and (
        raw.rstrip().endswith(ResponseParser.END_SENTINEL)
    ):
        try:
            ResponseParser().parse(ProviderResponse(raw, finish_reason), evidence["actual"])
        except ValueError:
            return "protocol_runtime_rejected", {"runtime": "rejected"}
        evidence["runtime"] = "accepted"
    return "", evidence
