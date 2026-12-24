"""Standard game YAML. Project selected scalar nodes and patch the original UTF-8 text."""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
from typing import Optional, Sequence

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from localizer.adapters.resources.options import YamlOptions, normalize_options
from localizer.adapters.resources.registry import register_adapter
from localizer.domain.translation_unit import TranslationUnit
from localizer.infrastructure.atomic_io import AtomicIO
from localizer.ports.resource import RenderResult, ResourceDescriptor, ValidationResult, index_units


_STR = "tag:yaml.org,2002:str"
_NULL = "tag:yaml.org,2002:null"
_INT = "tag:yaml.org,2002:int"


class _TreeLoader(yaml.SafeLoader):
    """Compose only. Never construct game objects or expand shared nodes."""
    depth = 0

    def compose_node(self, parent, index):
        event = self.peek_event()
        if event.anchor is not None or event.tag is not None:
            raise ValueError(f"unsupported YAML anchor, alias or explicit tag at line {event.start_mark.line + 1}")
        if self.depth >= 80:
            raise ValueError("YAML nesting exceeds 80 levels")
        self.depth += 1
        try:
            node = super().compose_node(parent, index)
        finally:
            self.depth -= 1
        if isinstance(node, MappingNode):
            seen = set()
            for key, _ in node.value:
                if not isinstance(key, ScalarNode) or key.tag not in (_STR, _INT) or not key.value.strip():
                    raise ValueError(f"expected a string or integer YAML key at line {key.start_mark.line + 1}")
                if key.value in seen:
                    raise ValueError(f"duplicate YAML key at line {key.start_mark.line + 1}")
                seen.add(key.value)
        return node


def _parse(text: str) -> Node:
    try:
        root = yaml.compose(text, Loader=_TreeLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        raise ValueError("invalid or multi-document YAML" + where) from None
    if not isinstance(root, (MappingNode, SequenceNode)):
        raise ValueError("YAML root must be a mapping or record sequence")
    return root


def _pointer(parts: tuple[str, ...]) -> str:
    # Separators in a real key must not collide with nesting or another record's ID.
    return "/" + "/".join(s.replace("~", "~0").replace("/", "~1") for s in parts)


def _fields(node: MappingNode) -> dict[str, Node]:
    return {key.value: value for key, value in node.value}


def _is_text(node: Optional[Node]) -> bool:
    return isinstance(node, ScalarNode) and node.tag == _STR


@dataclass(frozen=True)
class _Slot:
    source: ScalarNode
    output: Optional[ScalarNode]
    context: Optional[str] = None
    parent: Optional[MappingNode] = None
    field: Optional[str] = None

    @property
    def embedded(self) -> Optional[str]:
        if self.output is self.source or not _is_text(self.output):
            return None
        return self.output.value or None


def _signature(node: Node, edits: dict, inserts: dict):
    """Expected scalar contents and exact ordered structure, including all untouched fields."""
    if node in edits:
        return _STR, edits[node]
    if isinstance(node, ScalarNode):
        return node.tag, node.value
    if isinstance(node, SequenceNode):
        return node.tag, tuple(_signature(child, edits, inserts) for child in node.value)
    pairs = [(_signature(k, edits, inserts), _signature(v, edits, inserts)) for k, v in node.value]
    if node in inserts:
        key, value = inserts[node]
        pairs.insert(0, ((_STR, key), (_STR, value)))
    return node.tag, tuple(pairs)


def _quoted(value: str) -> str:
    return (json.dumps(value, ensure_ascii=False).replace("\x85", "\\u0085")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def _scalar(text: str, node: ScalarNode, value: str, newline: str) -> str:
    """Keep the original style when it can represent the translation without coercion."""
    raw = text[node.start_mark.index:node.end_mark.index]
    if node.style in ("|", ">"):
        header, _, body = raw.partition("\n")
        indent = next((re.match(r" *", s).group() for s in body.splitlines() if s.strip()), "")
        if not indent:
            raise ValueError("cannot infer YAML block indentation")
        content = value.rstrip("\n")
        if node.style == ">":
            content = re.sub(r"\n+", lambda m: "\n" + m.group(), content)
        lines = newline.join(indent + line if line else "" for line in content.split("\n"))
        trailing = len(value) - len(value.rstrip("\n"))
        # Adjust only chomping when the translated text has a different line ending.
        # Keep the original style, any explicit indentation and header comment.
        marker = re.match(r"[|>][0-9+-]*", header).group()
        original = len(node.value) - len(node.value.rstrip("\n"))
        if original != trailing:
            chomp = "-" if trailing == 0 else "+" if trailing > 1 else ""
            header = marker.replace("-", "").replace("+", "") + chomp + header[len(marker):]
        return header + "\n" + lines + newline * max(int(raw.endswith("\n")), trailing)
    if node.style == "'" and all(c.isprintable() for c in value):
        return "'" + value.replace("'", "''") + "'"
    if node.style is None and value and value == value.strip() and value.isprintable():
        if value[0] not in "-?:,[]{}#&*!|>'\"%@\x60" and not re.search(r"[:#\[\]{},]", value):
            # A terminator is meaningful only at document level. Quote it everywhere.
            if value == "...":
                return _quoted(value)
            scalar = yaml.compose(value, Loader=yaml.SafeLoader)
            if _is_text(scalar) and scalar.value == value:
                return value
    return _quoted(value)


@register_adapter
class YamlResourceAdapter:
    adapter_id = "yaml"
    # Report packaged strings as unmatched so they cannot silently disappear from a mixed scan.
    default_include = ("**/*.yml", "**/*.yaml", "**/*.yaml.dvpl", "**/*.yml.dvpl")
    options_model = YamlOptions

    def __init__(self, *, project_id, source_root, source_locale, target_locale, options=None):
        self.project_id = project_id
        self.source_root = Path(source_root).resolve()
        self.source_locale = source_locale
        self.target_locale = target_locale
        self.options = normalize_options(self.options_model, options)
        self.layout = self.options["layout"]
        self.folders = self.options["mapping"]
        self.record = self.options["records"]
        self.selection = self.options["translate"]

    def _relative(self, path: Path) -> Path:
        return Path(path).resolve().relative_to(self.source_root)

    def _source_relative(self, path: Path) -> Optional[Path]:
        relative = self._relative(path)
        if not self.folders:
            return relative
        directory = Path(self.folders["source_directory"])
        return relative.relative_to(directory) if relative.is_relative_to(directory) else None

    def probe(self, path: Path) -> float:
        path = Path(path)
        if path.suffix.lower() not in (".yaml", ".yml") or self._source_relative(path) is None:
            return 0.0
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                # Paradox uses a separate grammar, even for files ending in .yaml.
                if re.fullmatch(r"\s*l_[a-z_]+\s*:\s*", handle.readline()):
                    return 0.0
                handle.seek(0)
                events = yaml.parse(handle, Loader=yaml.SafeLoader)
                try:
                    for event in events:
                        if isinstance(event, yaml.MappingStartEvent):
                            return 0.8
                        if isinstance(event, yaml.SequenceStartEvent):
                            return 0.8 if self.record else 0.0
                        if isinstance(event, yaml.ScalarEvent):
                            return 0.0
                finally:
                    events.close()
        except (OSError, UnicodeError, yaml.YAMLError):
            return 0.0
        return 0.0

    def scan(self, path: Path) -> ResourceDescriptor:
        path = Path(path).resolve(strict=True)
        return ResourceDescriptor(self.adapter_id, path, self._relative(path).as_posix(),
                                  path.stat().st_size, self.probe(path))

    def paired_target(self, source: Path) -> Optional[Path]:
        if not self.folders:
            return None
        relative = self._source_relative(source)
        if relative is None:
            raise ValueError("YAML source outside configured source directory")
        target = self.source_root / self.folders["target_directory"] / relative
        if target.resolve() != target or not target.resolve().is_relative_to(self.source_root):
            raise ValueError("unsafe YAML translation companion")
        return target

    def plan_destination(self, source: Path, output_root: Path) -> Path:
        target = self.paired_target(source) or source
        return Path(output_root) / self._relative(target)

    def _selected(self, path: tuple[str, ...]) -> bool:
        def matches(patterns):
            return any(fnmatchcase(path[-1], p) or fnmatchcase(_pointer(path), p) for p in patterns)
        include = self.selection["include_keys"]
        return (not include or matches(include)) and not matches(self.selection["exclude_keys"])

    def _slots(self, root: Node, skipped: Optional[list[str]] = None) -> dict[str, _Slot]:
        slots = {}
        spec = self.record
        record_path = tuple(spec["path"][:-3].split(".")) if spec and spec["path"] != "[*]" else ()

        def add(path, source, context=None, parent=None, field=None):
            key = _pointer(path)
            if key in slots:
                raise ValueError(f"duplicate resource coordinate: {key}")
            output = _fields(parent).get(field) if field else source
            if output is not None and not _is_text(output) and output.tag != _NULL:
                raise ValueError(f"translation field must be a string or null at {key}")
            slots[key] = _Slot(source, output, context, parent, field)

        def records(node):
            if not isinstance(node, SequenceNode):
                raise ValueError("records.path must point to an array")
            seen = set()
            for row in node.value:
                if not isinstance(row, MappingNode):
                    raise ValueError("expected a YAML record mapping")
                fields = _fields(row)
                identity, source = fields.get(spec["key"]), fields.get(spec["source"])
                if (not isinstance(identity, ScalarNode) or identity.tag not in (_INT, _STR)
                        or not identity.value.strip() or not _is_text(source)):
                    raise ValueError(f"record needs a stable ID and string source at line {row.start_mark.line + 1}")
                if identity.value in seen:
                    raise ValueError(f"duplicate resource coordinate at line {row.start_mark.line + 1}")
                seen.add(identity.value)
                if not source.value.strip():
                    continue
                context = [f"{name}: {fields[name].value}" for name in spec["context"]
                           if _is_text(fields.get(name))]
                add((*record_path, identity.value), source, "\n".join(context) or None,
                    row, spec["translation"])

        # An explicit record selection must never include its siblings by accident.
        if spec:
            array = root
            for part in record_path:
                array = _fields(array).get(part) if isinstance(array, MappingNode) else None
                if array is None:
                    if skipped is not None:
                        skipped.append(spec["path"])
                    return slots
            records(array)
            if self.layout != "mixed":
                return slots

        def walk(node, path):
            if isinstance(node, SequenceNode) and node.value and skipped is not None:
                skipped.append(_pointer(path))
            if not isinstance(node, MappingNode):
                return
            fields = _fields(node)
            if self.layout == "multilingual":
                src = self.options["source_field"] or self.source_locale
                dst = self.options["translation_field"] or self.target_locale
                if src in fields:
                    if not _is_text(fields[src]):
                        raise ValueError(f"expected a language string at {_pointer(path)}")
                    if fields[src].value.strip() and self._selected(path or (src,)):
                        add(path, fields[src], parent=node, field=dst)
                    return
            for key, child in fields.items():
                child_path = (*path, key)
                if spec and child_path == record_path:
                    continue
                if any(fnmatchcase(key, p) or fnmatchcase(_pointer(child_path), p)
                       for p in self.selection["exclude_keys"]):
                    continue
                if _is_text(child) and child.value.strip():
                    if self.layout not in ("multilingual", "records") and self._selected(child_path):
                        add(child_path, child)
                elif self.layout != "mapping":
                    walk(child, child_path)

        walk(root, ())
        return slots

    def _read(self, path: Path, skipped: Optional[list[str]] = None):
        try:
            text = path.read_bytes().decode("utf-8")
            root = _parse(text)
            return text, root, self._slots(root, skipped)
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"{path.name}: {exc}") from None

    def extract(self, path: Path) -> Sequence[TranslationUnit]:
        return self.extract_with_diagnostics(path)[0]

    def extract_with_diagnostics(self, path: Path):
        skipped = []
        relative = self._relative(path).as_posix()
        _, _, slots = self._read(path, skipped)
        target = self.paired_target(path)
        paired = {}
        if target and target.is_file():
            _, _, other = self._read(target)
            paired = {key: slot.source.value for key, slot in other.items()}
        units = tuple(TranslationUnit(
            project_id=self.project_id, adapter_id=self.adapter_id, relative_path=relative,
            logical_key=key, source_text=slot.source.value, source_locale=self.source_locale,
            target_locale=self.target_locale, translation=paired.get(key) or slot.embedded,
            context=slot.context, metadata={"review_embedded": True},
        ) for key, slot in slots.items())
        return units, skipped

    def render(self, units: Sequence[TranslationUnit], source: Path, destination: Path) -> RenderResult:
        text, root, slots = self._read(source)
        edits, inserts, patches = {}, {}, []
        newline = "\r\n" if "\r\n" in text else "\n"
        for key, unit in index_units(units).items():
            slot = slots.get(key)
            if slot is None or slot.source.value != unit.source_text:
                raise ValueError(f"YAML source changed before render: {key}")
            value = unit.translation
            if value is None:
                continue
            node = slot.output
            if node is None:
                parent = slot.parent
                inserts[parent] = slot.field, value
                field = _quoted(slot.field) + ": " + _quoted(value)
                if parent.flow_style:
                    start = parent.start_mark.index + 1
                    patches.append((start, start, field + ", "))
                else:
                    start = parent.start_mark.index
                    patches.append((start, start, field + newline + " " * parent.start_mark.column))
            elif not _is_text(node) or value != node.value:
                edits[node] = value
                data = _scalar(text, node, value, newline)
                if node.start_mark.index == node.end_mark.index:
                    data = " " + data
                patches.append((node.start_mark.index, node.end_mark.index, data))

        chunks = []
        cursor = 0
        for start, end, replacement in sorted(patches):
            if start < cursor:
                raise ValueError("overlapping YAML edits")
            chunks.extend((text[cursor:start], replacement))
            cursor = end
        chunks.append(text[cursor:])
        rendered = "".join(chunks)
        # Verify all nodes, types and ordering before touching the output file.
        parsed = _parse(rendered)
        if _signature(parsed, {}, {}) != _signature(root, edits, inserts):
            raise ValueError(f"YAML round-trip changed unrelated data or translation in {source.name}")
        self._slots(parsed)
        output = AtomicIO.write_bytes(Path(destination), rendered.encode("utf-8"))
        return RenderResult(output, len(units), ValidationResult(True))

    def validate(self, path: Path) -> ValidationResult:
        try:
            self._read(Path(path))
        except (OSError, ValueError) as exc:
            return ValidationResult(False, (str(exc),))
        return ValidationResult(True)
