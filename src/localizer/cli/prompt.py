"""Offline, project-local Prompt Workbench commands."""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import List, Optional

import typer

from localizer.application import eval_cases, prompt_workbench
from localizer.application.prompt_proposal import PromptProject, WorkbenchError


app = typer.Typer(no_args_is_help=True, help="Review project prompt materials and lock evaluated changes.")


@contextmanager
def _safe_errors():
    try:
        yield
    except typer.Exit:
        raise
    except WorkbenchError as exc:
        raise typer.BadParameter(str(exc)) from None
    except FileExistsError:
        raise typer.BadParameter("File already exists. Choose a new output path.") from None
    except (OSError, ValueError, RuntimeError):
        # Parser and filesystem errors can contain raw material, paths or credentials.
        raise typer.BadParameter("Check project inputs, permissions and file formats.") from None


def _show(data):
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _read(path):
    return eval_cases.decode_json(eval_cases.read_utf8(path))


@app.command("inspect")
def inspect(config: Path):
    """Inventory and lint without creating files or loading credentials."""
    with _safe_errors():
        report = PromptProject(config).inspect()
        _show(report)
        if not report["valid"]:
            raise typer.Exit(1)


@app.command("scaffold")
def scaffold(config: Path, style: str = typer.Option(..., "--style"),
             out: Path = typer.Option(..., "--out"),
             samples: int = typer.Option(0, "--samples", min=0, max=50,
                                         help="Opt in to sampling adapter-projected units."),
             variant: Optional[str] = typer.Option(None, "--variant")):
    """Generate a prompt proposal using locales, a style goal and optional unit features."""
    with _safe_errors():
        project = PromptProject(config)
        result = project.scaffold(style, samples=samples, variant=variant)
        project.export(result, out)
        _show(result)


@app.command("propose")
def propose(config: Path, out: Path = typer.Option(..., "--out"),
            prompt: Optional[Path] = typer.Option(None, "--prompt"),
            background: Optional[Path] = typer.Option(None, "--background"),
            glossary: Optional[Path] = typer.Option(None, "--glossary"),
            rules: Optional[Path] = typer.Option(None, "--rules")):
    """Diff proposed replacement files against configured materials. Never install them."""
    with _safe_errors():
        project = PromptProject(config)
        candidates = dict(prompt=prompt, background=background, glossary=glossary, rules=rules)
        result = project.propose({key: path for key, path in candidates.items() if path is not None})
        project.export(result, out)
        _show(result)


@app.command("evaluate")
def evaluate(config: Path, proposal: Path,
             cases: List[Path] = typer.Option(..., "--cases", help="Repeat for a single EvalCase suite."),
             before: Path = typer.Option(..., "--before", help="Baseline candidate outputs."),
             after: Path = typer.Option(..., "--after", help="Proposed candidate outputs."),
             suite: str = typer.Option("dev", "--suite"),
             accept: Optional[str] = typer.Option(None, "--accept", help="Explicitly accept this exact review ID."),
             reviewer: Optional[str] = typer.Option(None, "--reviewer")):
    """Compare two offline outputs. Add --accept REVIEW_ID --reviewer NAME to recheck, apply and lock."""
    with _safe_errors():
        data = _read(proposal)
        if accept is not None:
            _show(prompt_workbench.accept(config, data, reviewer=reviewer, review_id=accept,
                                          cases=cases, before=before, after=after, suite=suite))
            return
        if reviewer is not None:
            raise WorkbenchError("--reviewer requires --accept REVIEW_ID.")
        result = prompt_workbench.compare(PromptProject(config), data, cases=cases, before=before,
                                          after=after, suite=suite)
        _show(result)
        if not result["gate_passed"]:
            raise typer.Exit(1)


@app.command("reject")
def reject(config: Path, proposal: Path, reviewer: str = typer.Option(..., "--reviewer")):
    """Record a final rejection without changing materials or an accepted baseline."""
    with _safe_errors():
        _show(prompt_workbench.reject(config, _read(proposal), reviewer=reviewer))


@app.command("verify")
def verify(config: Path, expect: Optional[str] = typer.Option(None, "--expect", help="Pin a baseline ID.")):
    """Verify all materials and the acceptance receipt. Exit 1 on drift or a missing lock."""
    with _safe_errors():
        report = PromptProject(config).inspect()
        status = report["baseline"]
        ok = (report["valid"] and status["status"] == "locked"
              and (expect is None or status["baseline_id"] == expect))
        _show({"verified": ok, "baseline": status, "revision": report["bundle"]["revision"]})
        if not ok:
            raise typer.Exit(1)
