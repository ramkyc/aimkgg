"""
scope_resolver.py
─────────────────
Determines which Graphiti group_ids (memory namespaces) to query for a given
request, in priority order. Uses cwd-to-project mapping and app config.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml


_CONFIG_PATH = Path(__file__).parents[2] / "config" / "scopes.yaml"
_APPS_CONFIG_PATH = Path(__file__).parents[2] / "config" / "apps.yaml"


def _load_config() -> tuple[dict, dict]:
    with open(_CONFIG_PATH) as f:
        scope_cfg = yaml.safe_load(f)
    with open(_APPS_CONFIG_PATH) as f:
        apps_cfg = yaml.safe_load(f)
    return scope_cfg, apps_cfg


def _git_root_basename(cwd: str) -> str | None:
    """Return the basename of the git root for the given directory, or None."""
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=3
        )
        if result.returncode == 0:
            return Path(result.stdout.strip()).name
    except Exception:
        pass
    return None


def resolve_project_name(cwd: str | None, scope_cfg: dict) -> str | None:
    """
    Given a working directory, return the project name to use in the
    `project:<name>` namespace.
    """
    if not cwd:
        return None

    known = scope_cfg.get("project_scope_detection", {}).get("known_projects", {}) or {}
    if cwd in known:
        return known[cwd]

    prefer_git = scope_cfg.get("project_scope_detection", {}).get("prefer_git_root", True)
    if prefer_git:
        git_name = _git_root_basename(cwd)
        if git_name:
            return git_name

    return Path(cwd).name


def resolve_namespaces(
    scope: str,
    app_id: str,
    cwd: str | None = None,
) -> list[str]:
    """
    Return an ordered list of Graphiti group_ids to query for this request.

    Scoping rules:
    ──────────────
    Explicit project scope (scope="project:<name>"):
        Search ONLY that project namespace.
        global:work is deliberately excluded to prevent cross-project
        contamination (e.g. trading-bot facts bleeding into aimkgg queries).

    No explicit project scope (scope="global:work" or omitted):
        Try to infer project from cwd; also include global:work as
        broader context. This is the Ollama CLI path.

    Personal scope (scope="global:personal" / "personal:*"):
        Search global:personal only.
    """
    scope_cfg, apps_cfg = _load_config()
    namespaces: list[str] = []

    is_personal = scope in ("global:personal", "personal") or scope.startswith("personal:")
    explicit_project = scope.startswith("project:")

    if is_personal:
        # Personal-only: no project, no global:work
        namespaces.append("global:personal")

    elif explicit_project:
        # Caller named a specific project — stay within it.
        # Do NOT add global:work; cross-project facts are contamination here.
        namespaces.append(scope)

    else:
        # No explicit project scope — infer from cwd and include global:work.
        project_name = resolve_project_name(cwd, scope_cfg)
        if project_name:
            namespaces.append(f"project:{project_name}")
        namespaces.append("global:work")

    # App scope appended last (usually sparse, lower priority)
    if app_id and app_id not in ("unknown", "admin-probe") and not is_personal:
        app_ns = f"app:{app_id}"
        if app_ns not in namespaces:
            namespaces.append(app_ns)

    # Deduplicate while preserving order
    seen: set[str] = set()
    result: list[str] = []
    for ns in namespaces:
        if ns not in seen:
            seen.add(ns)
            result.append(ns)

    return result
