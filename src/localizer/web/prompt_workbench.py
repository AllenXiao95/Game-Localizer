"""Local, content-only bridge from Dashboard and the managed desktop to the workbench."""
from __future__ import annotations

from localizer.application import prompt_workbench as workbench
from localizer.application.eval_cases import decode_json
from localizer.application.prompt_bundle import digest
from localizer.application.prompt_proposal import PromptProject, WorkbenchError

from .project_config import ConfigConflict, ProjectSettings


_EVAL = {"proposal", "cases", "before", "after", "suite"}
_DECISION = {"proposal", "reviewer", "confirm"}
_FIELDS = {
    "inspect": set(),
    "materials": {"proposal"},
    "scaffold": {"style", "samples"},
    "propose": {"materials"},
    "review": {"proposal"},
    "evaluate": _EVAL,
    "accept": _EVAL | _DECISION | {"review_id"},
    "reject": _DECISION,
}
PROMPT_POSTS = {f"/api/prompt/{action}": action for action in _FIELDS}


def prompt_request(settings: ProjectSettings, variant: str, route: str, payload: dict) -> dict:
    """A new proposal must refer to what the operator originally saw, even before replay."""
    action = PROMPT_POSTS[route]
    fields = _FIELDS[action]
    expected = fields | ({"snapshot"} if action != "inspect" else set())
    if payload.keys() - {"variant"} != expected:
        raise WorkbenchError("Unexpected or missing workbench fields.")
    values = {k: payload[k] for k in fields}
    if any(not isinstance(value, str) for k, value in values.items()
           if k not in {"proposal", "samples", "materials", "confirm"}):
        raise WorkbenchError("Expected text inputs.")
    if action == "scaffold" and (type(values["samples"]) is not int or not 0 <= values["samples"] <= 50):
        raise WorkbenchError("Choose 0–50 samples.")
    if action == "review":
        try:
            values["proposal"] = decode_json(values["proposal"].removeprefix("\ufeff"))
        except (ValueError, AttributeError, RecursionError):
            raise WorkbenchError("Invalid proposal JSON.") from None
    if "proposal" in fields and not isinstance(values["proposal"], dict) and not (
            action == "materials" and values["proposal"] is None):
        raise WorkbenchError("Expected a proposal object.")

    # Project settings, task admission, TM maintenance and Review share this cross-variant lock.
    # Keep it through the final re-score and write. Read-only scoring uses an immutable snapshot.
    with settings.lock:
        path = settings.current_path(variant)
        project = PromptProject(path)
        snapshot = digest([variant, project.settings, project.manifest["revision"], project.baseline])
        if action == "inspect":
            return {**project.inspect(), "snapshot": snapshot, "variant": variant}
        if payload["snapshot"] != snapshot:
            raise ConfigConflict("提示词材料、配置或基线已变化，请重新检查。")
        if action in ("accept", "reject"):
            if values.pop("confirm") is not True:
                raise WorkbenchError("Explicit confirmation is required.")
            if settings.busy():
                raise ConfigConflict("项目任务正在排队或运行，请稍后再决定。")
            if action == "accept":
                return workbench.accept(path, **values)
            return workbench.reject(path, **values)

    if action == "evaluate":
        return workbench.compare(project, **values)
    if action == "materials":
        originals = project.editable_materials()
        changes = project.replay(values["proposal"]) if values["proposal"] is not None else {}
        return {"originals": originals, "changes": {k: data.decode() for k, data in changes.items()}}
    if action == "propose":
        return project.propose_text(values["materials"])
    if action == "scaffold":
        return project.scaffold(**values, variant=variant)
    project.replay(values["proposal"])
    return values["proposal"]
