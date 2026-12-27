"""Deterministic checks for project materials. Findings never contain material text."""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import yaml

from localizer.adapters.storage.glossary import GlossaryLoadError, GlossaryRepository
from localizer.config.models import _SECRET_PREFIXES
from localizer.rules.loader import RulesLoadError, load_filter_rules, load_validation_rule


# Never look up environment values to decide whether a string is safe.
_CREDENTIAL = re.compile(r"\b(?:" + "|".join(map(re.escape, _SECRET_PREFIXES)) + r")[\w-]{8,}", re.I)
_PRIVATE = re.compile(
    r"""(?ix)
    (?:api[ _-]?key|access[ _-]?key(?:[ _-]?id)?|secret(?:[ _-]?key)?|password|passwd|credentials?|
       (?:access[ _-]?|session[ _-]?|auth[ _-]?|refresh[ _-]?)?token|authorization|cookie|
       private[ _-]?key|client[ _-]?secret|密钥|密码|口令)["']?\s*[:=]
    |\bbearer\s+\S+|-----BEGIN\s+[\w\s]*PRIVATE\s+KEY-----
    |\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+
    |://[^\s/]+:[^\s/]+@|[?&](?:signature|x-amz-signature|sig)=
    |\$\{[^}]*?(?:key|password|token|secret)[^}]*\}
    |(?:locked[-_ /\\]*(?:eval|test|case|answer|reference)|cases[/\\]+locked)\b
    |(?:raw_response|checkpoint|session_id|case_id|references|expected_answer|ground_truth|
       locked_answers?|eval_answers?|run_id|request_id|stack_trace|tm_rows?|provider_response|
       input_tokens|output_tokens|finish_reason|api_key_env|dotenv_files)["']?\s*[:=]
    |traceback\s*\(most\s+recent\s+call\s+last\)
    """)
_MAPPING = re.compile(r"^\s*(?:[-*]\s*)?(.{1,100}?)\s*(?:=>|→|->|译为|翻译成)\s*(.+?)\s*$")
_RULE = re.compile(r"(?:regex|regular expression|exact_allowlist|path_glob|max_chars|正则|白名单|不得超过\s*\d+)", re.I)
_PROTOCOL = re.compile(r"---END---|(?:sequential|consecutive)\s+\[n\]|^\s*\[\d+\]\s", re.I)


def unsafe(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    return (any(ord(ch) < 32 and ch not in "\t\n\r" for ch in normalized)
            or ("---END---" in normalized and re.search(r"(?m)^\s*\[1\]\s+\S", normalized) is not None)
            or bool(_CREDENTIAL.search(normalized))
            or bool(_PRIVATE.search(normalized)))


def locked_path(path: Path) -> bool:
    return any(part.casefold() == "locked" for part in path.parts)


def _yaml_scalars(node, seen, name, findings):
    """Check the decoded spellings too. Visit an aliased node at most once."""
    if id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, yaml.ScalarNode):
        yield node.value
    elif isinstance(node, yaml.MappingNode):
        keys = {}
        for key, child in node.value:
            line = key.start_mark.line + 1
            if isinstance(key, yaml.ScalarNode):
                yield key.value + ":"
                if key.value in keys:
                    findings.append(_issue("duplicate_key", name, line, keys[key.value], error=True))
                keys[key.value] = line
            yield from _yaml_scalars(child, seen, name, findings)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield from _yaml_scalars(item, seen, name, findings)


def decoded_scalars(name: str, text: str, findings: list) -> list[str]:
    if name not in ("glossary", "rules"):
        return []
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    return list(_yaml_scalars(root, set(), name, findings))


def _issue(code, material, line=None, related=None, *, error=False):
    item = {"code": code, "material": material, "severity": "error" if error else "warning"}
    if line is not None:
        item["line"] = line
    if related is not None:
        item["related"] = related
    return item


def lint(config, files: dict[str, bytes]) -> list[dict]:
    findings, texts = [], {}
    for name, data in files.items():
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            findings.append(_issue("invalid_utf8", name, error=True))
            continue
        if unsafe(text):
            findings.append(_issue("private_or_runtime_input", name, error=True))
            continue
        texts[name] = text
        if name == "prompt" and not text.strip():
            findings.append(_issue("empty_prompt", name, error=True))
        if name in ("rules", "glossary"):
            try:
                if any(unsafe(value) for value in decoded_scalars(name, text, findings)):
                    findings.append(_issue("private_or_runtime_input", name, error=True))
                    del texts[name]
            except (yaml.YAMLError, RecursionError):
                findings.append(_issue("invalid_document", name, error=True))
                del texts[name]

    terms = {}
    if "glossary" in texts:
        try:
            repo = GlossaryRepository(config.glossary.file)
            language = config.languages
            entries = repo.parse(texts["glossary"], language_pair=(language.source, language.target))
            for index, term in enumerate(entries):
                if (not term.source.strip() or not term.target.strip()
                        or term.match_mode not in ("word", "exact", "substring")
                        or any(not isinstance(t, str) or not t.strip() for t in term.variants)):
                    findings.append(_issue("invalid_term", "glossary", related=index, error=True))
                if term.status == "reviewed" and not term.scope and not term.exclude_scope:
                    for source in (term.source, *term.variants):
                        if source in terms and terms[source][0] != term.target:
                            findings.append(_issue("conflicting_term", "glossary",
                                                   related=[terms[source][1], index], error=True))
                        terms[source] = (term.target, index)
        except (GlossaryLoadError, TypeError, AttributeError, ValueError, RecursionError):
            findings.append(_issue("invalid_or_duplicate_terms", "glossary", error=True))
    if "rules" in texts:
        try:
            path = config.rules.file
            raw = yaml.safe_load(texts["rules"])
            load_validation_rule(path, source_locale=config.languages.source, text=texts["rules"])
            load_filter_rules(path, raw=raw)
            residue = (raw.get("language") or {}).get("residue", {}) or raw.get("cyrillic") or {}
            for source, target in residue.get("mappings", {}).items():
                if source in terms and terms[source][0] != target:
                    findings.append(_issue("rule_glossary_conflict", "rules", related=terms[source][1]))
        except (RulesLoadError, yaml.YAMLError, TypeError, AttributeError, ValueError, RecursionError):
            findings.append(_issue("invalid_rules", "rules", error=True))

    lines, mappings = {}, {}
    for name in ("prompt", "background"):
        for number, line in enumerate(texts.get(name, "").splitlines(), 1):
            key = " ".join(line.split())
            location = {"material": name, "line": number}
            if not key:
                continue
            if key in lines:
                findings.append(_issue("duplicate_instruction", name, number, lines[key]))
            lines.setdefault(key, location)
            if _PROTOCOL.search(line):
                findings.append(_issue("runtime_protocol_in_material", name, number))
            if re.match(r"(?i)^\s*(?:return|respond with|output)\s+(?:only\s+)?(?:a\s+)?json\b", line):
                findings.append(_issue("conflicting_output_protocol", name, number, error=True))
            if _RULE.search(line):
                findings.append(_issue("move_to_rules", name, number))
            pair = _MAPPING.match(line)
            if pair:
                source, target = (value.strip(" \t`'\"") for value in pair.groups())
                if source in mappings and mappings[source][0] != target:
                    findings.append(_issue("conflicting_instruction", name, number, mappings[source][1], error=True))
                if source in terms:
                    conflict = terms[source][0] != target
                    findings.append(_issue("glossary_conflict" if conflict else "duplicate_glossary",
                                           name, number, terms[source][1], error=conflict))
                else:
                    findings.append(_issue("move_to_glossary", name, number))
                mappings[source] = (target, location)
    return findings
