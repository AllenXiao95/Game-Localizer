"""Adapter 专属配置 Schema。

每个 Adapter 在注册时携带自己的 options_model。这样 project.yaml 仍保持统一的
`resources.adapters[]` 外形，但 options 不再是无法校验的任意字典；新增 Adapter 也只需
在自身模块声明 Schema，不需要修改 Application 层。
"""
from __future__ import annotations

from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, Field, StrictStr, root_validator, validator


class AdapterOptionsModel(BaseModel):
    class Config:
        extra = "forbid"


class GettextOptions(AdapterOptionsModel):
    # standard: msgid=源文，msgstr=已有/目标译文（普通 PO/MO）。
    # keyed_source: msgid=稳定逻辑键，msgstr=源语言正文（WOT 等 keyed catalog）。
    layout: Literal["standard", "keyed_source"] = "standard"
    empty_source: Literal["skip", "error"] = "skip"
    source_filter: Literal["all", "cyrillic_without_cjk"] = "all"


class ParaTranzJsonOptions(AdapterOptionsModel):
    key_field: str = "key"
    source_field: str = "original"
    translation_field: str = "translation"
    context_field: str = "context"
    stage_field: str = "stage"
    id_field: str = "id"

    @validator(
        "key_field",
        "source_field",
        "translation_field",
        "context_field",
        "stage_field",
        "id_field",
    )
    def field_name_must_not_be_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("JSON field names must not be empty")
        return value

    @root_validator(skip_on_failure=True)
    def identity_fields_must_be_distinct(cls, values: dict) -> dict:
        names = [
            values.get("key_field"),
            values.get("source_field"),
            values.get("translation_field"),
        ]
        if len(set(names)) != len(names):
            raise ValueError("key/source/translation fields must be distinct")
        return values


class ParadoxYmlOptions(AdapterOptionsModel):
    locale_folders: Dict[str, str] = Field(default_factory=dict)

    @validator("locale_folders")
    def locale_folder_names_must_be_safe(cls, value: Dict[str, str]) -> Dict[str, str]:
        for locale, folder in value.items():
            if not locale.strip() or not folder.strip():
                raise ValueError("locale_folders cannot contain empty names")
            if any(part in folder for part in ("/", "\\", "..")):
                raise ValueError("locale folder must be one safe directory name")
        return value


class YamlRecords(AdapterOptionsModel):
    path: StrictStr = "[*]"
    key: StrictStr = "id"
    source: StrictStr = "text"
    translation: Optional[StrictStr] = None
    context: List[StrictStr] = Field(default_factory=list)

    @root_validator(skip_on_failure=True)
    def check_fields(cls, values):
        path = values["path"]
        if not path.endswith("[*]") or any(
            not part or "[" in part or "]" in part for part in path[:-3].split(".") if path != "[*]"
        ):
            raise ValueError("records.path must be [*] or a dotted path ending in [*]")
        names = [values["key"], values["source"], *values["context"]]
        if values.get("translation") is not None:
            names.append(values["translation"])
        if any(not name.strip() or not name.isprintable() for name in names) or len(names) != len(set(names)):
            raise ValueError("record keys, text and context fields must be distinct nonempty names")
        return values


class YamlFolders(AdapterOptionsModel):
    source_directory: StrictStr
    target_directory: StrictStr
    identity: Literal["key_path"] = "key_path"

    @root_validator(skip_on_failure=True)
    def check_paths(cls, values):
        paths = []
        for name in ("source_directory", "target_directory"):
            folder = values[name]
            if any(not part or part != part.strip() or part.endswith(".")
                   or any(char in part for char in '\\:*?"<>|') or not part.isprintable()
                   for part in folder.split("/")):
                raise ValueError("use safe relative directory names separated by /")
            paths.append(folder.casefold() + "/")
        if paths[0].startswith(paths[1]) or paths[1].startswith(paths[0]):
            raise ValueError("source and target directories must be separate")
        return values


class YamlSelection(AdapterOptionsModel):
    value_types: List[Literal["string"]] = Field(default_factory=lambda: ["string"])
    include_keys: List[StrictStr] = Field(default_factory=list)
    exclude_keys: List[StrictStr] = Field(default_factory=lambda: [
        "id", "key", "version", "icon", "resource_path", "path", "url",
    ])

    @validator("value_types")
    def only_strings(cls, value):
        if value != ["string"]:
            raise ValueError("only string translation is supported")
        return value


class YamlOptions(AdapterOptionsModel):
    layout: Literal["mapping", "nested", "records", "paired", "multilingual", "mixed"] = "nested"
    records: Optional[YamlRecords] = None
    mapping: Optional[YamlFolders] = None
    source_field: Optional[StrictStr] = None
    translation_field: Optional[StrictStr] = None
    translate: YamlSelection = Field(default_factory=YamlSelection)
    preserve: Dict[Literal["comments", "ordering", "quoting", "line_endings"], Literal[True]] = Field(default_factory=dict)

    @root_validator(skip_on_failure=True)
    def check_layout(cls, values):
        layout, records = values["layout"], values.get("records")
        if (layout == "paired") != bool(values.get("mapping")):
            raise ValueError("only paired YAML requires mapping.source_directory and target_directory")
        if layout == "mixed" and (records is None or records.path == "[*]"):
            raise ValueError("mixed YAML requires a named array path such as dialogues[*]")
        if layout == "records" and records is None:
            values["records"] = YamlRecords()
        if records and layout not in ("records", "paired", "mixed"):
            raise ValueError("records require records, paired or mixed layout")
        if layout == "paired" and records and records.translation:
            raise ValueError("paired records use the same text field in both files")
        names = [values.get("source_field"), values.get("translation_field")]
        if any(n is not None for n in names):
            if layout != "multilingual" or any(not n or not n.strip() for n in names) or names[0] == names[1]:
                raise ValueError("multilingual YAML needs two distinct language fields")
        return values


def model_to_dict(model: BaseModel) -> dict:
    return model.model_dump() if hasattr(model, "model_dump") else model.dict()


def normalize_options(model_type, values) -> dict:
    model = (
        model_type.model_validate(dict(values or {}))
        if hasattr(model_type, "model_validate")
        else model_type.parse_obj(dict(values or {}))
    )
    return model_to_dict(model)
