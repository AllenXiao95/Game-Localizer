"""Dashboard presentation layer: i18n + workflow UX over the core Review server.

Presentation now composes through ``render_index_html``.  It does not replace module
globals or bypass the core server's mandatory Review assets/routes.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Optional

from . import server as _core

_I18N_MARKER = "<!-- localizer-dashboard-i18n -->"
_WORKFLOW_MARKER = "<!-- localizer-dashboard-workflow-ux -->"
_ASSETS = {
    _I18N_MARKER: ("i18n.js", "i18n-additions.json", "workflow-i18n.json", "workflow-publish-i18n.json",
                   "project-config-i18n.json", "tm-audit-i18n.json", "prompt-workbench-i18n.json"),
    _WORKFLOW_MARKER: (
        "workflow-ux.js", "workflow-locale-bridge.js", "workflow-publish-ux.js", "tm-onboarding.js",
        "project-config.js",
        "quality-eval.js",
        "tm-audit.js",
        "prompt-workbench.js",
    ),
}


def _assets(html: str, marker: str) -> tuple[str, ...]:
    if marker in html:
        return ()
    return tuple((_core.STATIC_ROOT / name).read_text(encoding="utf-8") for name in _ASSETS[marker])


def _augment_runtime(script: str, *catalogs: str) -> str:
    """Merge all prose catalogs into the core runtime's PHRASES array."""
    rendered = []
    for catalog in catalogs:
        payload = json.loads(catalog)
        if not isinstance(payload, dict) or not isinstance(payload.get("phrases"), list):
            raise ValueError("dashboard i18n catalog must contain a phrases array")
        for pair in payload["phrases"]:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("dashboard i18n catalog phrases must be [source, target] pairs")
            rendered.append("    " + json.dumps([str(x) for x in pair], ensure_ascii=False) + ",")
    needle = "  const PHRASES = [\n"
    if needle not in script:
        raise ValueError("dashboard i18n runtime has no PHRASES catalog insertion point")
    return script.replace(needle, needle + "\n".join(rendered) + "\n", 1)


def _compose(html: str, i18n: tuple[str, ...] = (), workflow: tuple[str, ...] = ()) -> str:
    if i18n:
        runtime = f"{_I18N_MARKER}\n{_core._script(_augment_runtime(*i18n))}\n"
        for method in ("toLocaleString", "toLocaleTimeString"):
            html = html.replace(
                f'{method}("zh-CN")', f'{method}(window.LocalizerI18n?.locale() || "zh-CN")'
            )
        anchor = "<script>" if "<script>" in html else "</body>"
        html = html.replace(anchor, runtime + anchor, 1)
    if workflow:
        blocks = "\n".join(map(_core._script, workflow))
        runtime = f"{_WORKFLOW_MARKER}\n{blocks}\n"
        if "</body>" not in html:
            return html + runtime
        html = html.replace("</body>", runtime + "</body>", 1)
    return html


def inject_dashboard_i18n(html: str) -> str:
    """Inject one locale engine before the first Dashboard script."""
    return _compose(html, i18n=_assets(html, _I18N_MARKER))


def inject_dashboard_workflow(html: str) -> str:
    """Inject workflow UX after the core Dashboard/Review definitions."""
    return _compose(html, workflow=_assets(html, _WORKFLOW_MARKER))


def render_dashboard_html(html: str) -> str:
    """Apply presentation-only extensions in deterministic order."""
    return inject_dashboard_workflow(inject_dashboard_i18n(html))


# Only the static handler reuses its previous page. Re-read every dependency
# before lookup, including mandatory Review scripts, so a missing, broken or
# edited file can never be masked by stale metadata or a cached success.
_static_page = lru_cache(maxsize=1)(_compose)


class _I18nHandler(_core._Handler):
    def render_index_html(self, html: str) -> str:
        page = super().render_index_html(html)
        return _static_page(page, _assets(page, _I18N_MARKER), _assets(page, _WORKFLOW_MARKER))


class DashboardServer(_core.DashboardServer):
    """Core DashboardServer with a normal presentation handler subclass."""

    handler_class = _I18nHandler


def serve(
    config_path: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    repo_root: Optional[Path] = None,
    variant: Optional[str] = None,
) -> None:
    collector = _core.build_collector(config_path, repo_root, variant=variant)
    _core._run_server(DashboardServer(collector, host, port))
