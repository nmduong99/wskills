#!/usr/bin/env python3
"""Manage a curated, portable set of agent skills with filesystem links."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable


SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 1
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_MANIFEST = SCRIPT_DIR / "manifest.json"
SKILL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class SkillCtlError(RuntimeError):
    """A user-actionable skillctl error."""


@dataclass(frozen=True)
class SkillSpec:
    collection_id: str
    source_id: str
    relative_path: str
    source_path: Path
    name: str
    description: str
    warnings: tuple[str, ...] = field(default_factory=tuple)
    disabled: bool = False

    @property
    def skill_id(self) -> str:
        return f"{self.source_id}:{self.relative_path}"


@dataclass(frozen=True)
class LinkAction:
    kind: str
    target_id: str
    name: str
    link_path: Path
    source_path: Path | None = None
    message: str = ""


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SkillCtlError(f"File not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SkillCtlError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillCtlError(f"Expected a JSON object in {path}")
    return data


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(temporary, path)


def load_manifest(path: Path) -> dict[str, Any]:
    manifest = read_json(path)
    if manifest.get("schemaVersion") != SCHEMA_VERSION:
        raise SkillCtlError(
            f"Unsupported manifest schemaVersion: {manifest.get('schemaVersion')!r}"
        )
    for key in ("targets", "sources", "collections"):
        if key not in manifest:
            raise SkillCtlError(f"Manifest is missing required field: {key}")
    if not isinstance(manifest["targets"], dict) or not manifest["targets"]:
        raise SkillCtlError("Manifest targets must be a non-empty object")
    if not isinstance(manifest["sources"], dict) or not manifest["sources"]:
        raise SkillCtlError("Manifest sources must be a non-empty object")
    if not isinstance(manifest["collections"], list):
        raise SkillCtlError("Manifest collections must be an array")
    return manifest


def state_path_for(manifest: dict[str, Any], manifest_path: Path) -> Path:
    value = manifest.get("statePath", ".skillctl/state.json")
    if not isinstance(value, str) or not value.strip():
        raise SkillCtlError("statePath must be a non-empty string")
    return resolve_manager_path(manifest_path.parent, value, "statePath")


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schemaVersion": STATE_SCHEMA_VERSION, "targets": {}}
    state = read_json(path)
    if state.get("schemaVersion") != STATE_SCHEMA_VERSION:
        raise SkillCtlError(
            f"Unsupported state schemaVersion: {state.get('schemaVersion')!r}"
        )
    if not isinstance(state.get("targets"), dict):
        raise SkillCtlError("State targets must be an object")
    return state


def resolve_manager_path(root: Path, value: str, label: str) -> Path:
    raw = Path(value)
    if raw.is_absolute():
        raise SkillCtlError(f"{label} must be relative to the manager directory: {value}")
    resolved_root = root.resolve()
    resolved = (resolved_root / raw).resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise SkillCtlError(f"{label} escapes the manager directory: {value}") from exc
    return resolved


def normalize_relative(value: str, label: str = "path") -> str:
    if not isinstance(value, str) or not value.strip():
        raise SkillCtlError(f"{label} must be a non-empty relative path")
    normalized = value.replace("\\", "/").strip()
    pure = PurePosixPath(normalized)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise SkillCtlError(f"Unsafe {label}: {value}")
    return pure.as_posix()


def resolve_inside(root: Path, relative: str, label: str = "path") -> Path:
    normalized = normalize_relative(relative, label)
    resolved_root = root.resolve()
    candidate = (resolved_root / Path(*PurePosixPath(normalized).parts)).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise SkillCtlError(f"{label} escapes source root: {relative}") from exc
    return candidate


def source_path_for(
    source_id: str, source: dict[str, Any], manifest_path: Path
) -> Path:
    value = source.get("path")
    if not isinstance(value, str):
        raise SkillCtlError(f"Source {source_id!r} is missing a path")
    return resolve_manager_path(manifest_path.parent, value, f"source {source_id} path")


def target_path_for(target_id: str, target: dict[str, Any]) -> Path:
    value = target.get("path")
    if not isinstance(value, str) or not value.strip():
        raise SkillCtlError(f"Target {target_id!r} is missing a path")
    expanded = os.path.expandvars(os.path.expanduser(value))
    return Path(expanded).resolve()


def parse_skill_metadata(skill_dir: Path) -> tuple[str, str]:
    skill_file = skill_dir / "SKILL.md"
    if not skill_file.is_file():
        raise SkillCtlError(f"Missing SKILL.md: {skill_dir}")
    try:
        lines = skill_file.read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError as exc:
        raise SkillCtlError(f"SKILL.md is not UTF-8: {skill_file}") from exc
    if not lines or lines[0].strip() != "---":
        raise SkillCtlError(f"SKILL.md is missing YAML frontmatter: {skill_file}")
    try:
        end = next(index for index in range(1, len(lines)) if lines[index].strip() == "---")
    except StopIteration as exc:
        raise SkillCtlError(f"SKILL.md has unterminated YAML frontmatter: {skill_file}") from exc

    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if line[:1].isspace():
            continue
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if match:
            fields[match.group(1)] = match.group(2).strip().strip("'\"")

    name = fields.get("name", "")
    description = fields.get("description", "")
    if not name:
        raise SkillCtlError(f"SKILL.md frontmatter is missing name: {skill_file}")
    if not SKILL_NAME_PATTERN.fullmatch(name):
        raise SkillCtlError(f"Unsafe skill name {name!r}: {skill_file}")
    if not description:
        raise SkillCtlError(f"SKILL.md frontmatter is missing description: {skill_file}")
    return name, description


def discover_source_paths(
    source_id: str, source: dict[str, Any], source_root: Path
) -> list[str]:
    catalog = source.get("catalog")
    if not isinstance(catalog, dict):
        raise SkillCtlError(
            f"Source {source_id!r} needs catalog metadata for include=all"
        )
    catalog_type = catalog.get("type")
    discovered: set[str] = set()

    if catalog_type == "codex-plugin":
        manifest_value = catalog.get("path")
        if not isinstance(manifest_value, str):
            raise SkillCtlError(f"Source {source_id!r} catalog is missing path")
        plugin_path = resolve_inside(source_root, manifest_value, "plugin catalog path")
        plugin = read_json(plugin_path)
        entries = plugin.get("skills")
        if not isinstance(entries, list):
            raise SkillCtlError(f"Plugin catalog has no skills array: {plugin_path}")
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            skill_source = entry.get("source")
            if not isinstance(skill_source, dict):
                continue
            value = skill_source.get("path")
            if isinstance(value, str):
                discovered.add(normalize_relative(value.lstrip("./"), "skill path"))
    elif catalog_type == "scan":
        roots = catalog.get("roots")
        if not isinstance(roots, list) or not roots:
            raise SkillCtlError(f"Source {source_id!r} scan catalog needs roots")
        for root_value in roots:
            if not isinstance(root_value, str):
                raise SkillCtlError(f"Source {source_id!r} has a non-string scan root")
            scan_root = resolve_inside(source_root, root_value, "scan root")
            if not scan_root.is_dir():
                raise SkillCtlError(f"Scan root does not exist: {scan_root}")
            for skill_file in scan_root.rglob("SKILL.md"):
                if skill_file.is_file():
                    discovered.add(skill_file.parent.relative_to(source_root).as_posix())
    else:
        raise SkillCtlError(
            f"Unsupported catalog type for source {source_id!r}: {catalog_type!r}"
        )

    if not discovered:
        raise SkillCtlError(f"No skills discovered for source {source_id!r}")
    return sorted(discovered)


def include_entry(entry: Any) -> tuple[str, tuple[str, ...]]:
    if isinstance(entry, str):
        return normalize_relative(entry, "skill path"), ()
    if isinstance(entry, dict) and isinstance(entry.get("path"), str):
        warnings = entry.get("warnings", [])
        if not isinstance(warnings, list) or not all(
            isinstance(item, str) for item in warnings
        ):
            raise SkillCtlError("Skill warnings must be an array of strings")
        return normalize_relative(entry["path"], "skill path"), tuple(warnings)
    raise SkillCtlError(f"Invalid skill include entry: {entry!r}")


def build_catalog(
    manifest: dict[str, Any], manifest_path: Path, include_disabled: bool = False
) -> list[SkillSpec]:
    sources = manifest["sources"]
    result: list[SkillSpec] = []
    seen_ids: set[str] = set()
    collection_ids: set[str] = set()

    for collection in manifest["collections"]:
        if not isinstance(collection, dict):
            raise SkillCtlError("Every collection must be an object")
        collection_id = collection.get("id")
        source_id = collection.get("source")
        if not isinstance(collection_id, str) or not collection_id:
            raise SkillCtlError("Every collection needs a non-empty id")
        if collection_id in collection_ids:
            raise SkillCtlError(f"Duplicate collection id: {collection_id}")
        collection_ids.add(collection_id)
        if not isinstance(source_id, str) or source_id not in sources:
            raise SkillCtlError(f"Collection {collection_id!r} has unknown source")

        source = sources[source_id]
        if not isinstance(source, dict):
            raise SkillCtlError(f"Source {source_id!r} must be an object")
        source_root = source_path_for(source_id, source, manifest_path)
        if not source_root.is_dir():
            raise SkillCtlError(
                f"Source {source_id!r} is missing at {source_root}; run setup first"
            )

        include = collection.get("include")
        entries: list[tuple[str, tuple[str, ...]]]
        if include == "all":
            entries = [
                (relative, ())
                for relative in discover_source_paths(source_id, source, source_root)
            ]
        elif isinstance(include, list):
            entries = [include_entry(item) for item in include]
        else:
            raise SkillCtlError(
                f"Collection {collection_id!r} include must be 'all' or an array"
            )

        excludes_value = collection.get("exclude", [])
        if not isinstance(excludes_value, list):
            raise SkillCtlError(f"Collection {collection_id!r} exclude must be an array")
        excludes = {
            normalize_relative(item, "excluded skill path")
            for item in excludes_value
            if isinstance(item, str)
        }
        if len(excludes) != len(excludes_value):
            raise SkillCtlError(
                f"Collection {collection_id!r} exclude values must be strings"
            )

        for relative, warnings in entries:
            skill_dir = resolve_inside(source_root, relative, "skill path")
            name, description = parse_skill_metadata(skill_dir)
            skill_id = f"{source_id}:{relative}"
            if skill_id in seen_ids:
                raise SkillCtlError(f"Skill is selected more than once: {skill_id}")
            seen_ids.add(skill_id)
            disabled = relative in excludes
            if disabled and not include_disabled:
                continue
            result.append(
                SkillSpec(
                    collection_id=collection_id,
                    source_id=source_id,
                    relative_path=relative,
                    source_path=skill_dir,
                    name=name,
                    description=description,
                    warnings=warnings,
                    disabled=disabled,
                )
            )

    enabled = [skill for skill in result if not skill.disabled]
    duplicates: dict[str, list[SkillSpec]] = {}
    for skill in enabled:
        duplicates.setdefault(skill.name, []).append(skill)
    collisions = {name: skills for name, skills in duplicates.items() if len(skills) > 1}
    if collisions:
        details = "; ".join(
            f"{name}: {', '.join(item.skill_id for item in skills)}"
            for name, skills in sorted(collisions.items())
        )
        raise SkillCtlError(f"Duplicate enabled skill names: {details}")
    return result


def enabled_skills(catalog: Iterable[SkillSpec]) -> list[SkillSpec]:
    return [skill for skill in catalog if not skill.disabled]


def selected_target_ids(manifest: dict[str, Any], agent: str) -> list[str]:
    targets = manifest["targets"]
    if agent == "all":
        return [
            target_id
            for target_id, target in targets.items()
            if isinstance(target, dict) and target.get("enabled", True)
        ]
    if agent not in targets:
        raise SkillCtlError(f"Unknown target: {agent}")
    target = targets[agent]
    if not isinstance(target, dict):
        raise SkillCtlError(f"Target {agent!r} must be an object")
    return [agent]


def path_lexists(path: Path) -> bool:
    return os.path.lexists(str(path))


def is_junction(path: Path) -> bool:
    checker = getattr(os.path, "isjunction", None)
    return bool(checker and checker(str(path)))


def is_link(path: Path) -> bool:
    return path.is_symlink() or is_junction(path)


def resolved_link_target(path: Path) -> Path | None:
    if not is_link(path):
        return None
    try:
        return path.resolve(strict=False)
    except OSError:
        return None


def same_path(left: Path | None, right: Path | None) -> bool:
    if left is None or right is None:
        return False
    left_text = os.path.normcase(os.path.abspath(str(left)))
    right_text = os.path.normcase(os.path.abspath(str(right)))
    return left_text == right_text


def create_directory_link(link: Path, target: Path) -> None:
    if path_lexists(link):
        raise SkillCtlError(f"Cannot create link; path already exists: {link}")
    if not target.is_dir():
        raise SkillCtlError(f"Cannot link missing source directory: {target}")
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            raise SkillCtlError(f"Failed to create junction {link}: {detail}")
    else:
        os.symlink(str(target), str(link), target_is_directory=True)


def remove_directory_link(link: Path) -> None:
    if not is_link(link):
        raise SkillCtlError(f"Refusing to remove a non-link path: {link}")
    if is_junction(link):
        os.rmdir(link)
    else:
        link.unlink()


def target_state(state: dict[str, Any], target_id: str) -> dict[str, Any]:
    targets = state.setdefault("targets", {})
    value = targets.setdefault(target_id, {"path": "", "links": {}})
    if not isinstance(value, dict) or not isinstance(value.get("links"), dict):
        raise SkillCtlError(f"Invalid state for target {target_id!r}")
    return value


def plan_target(
    target_id: str,
    target_root: Path,
    skills: list[SkillSpec],
    state: dict[str, Any],
) -> list[LinkAction]:
    actions: list[LinkAction] = []
    desired = {skill.name: skill for skill in skills}
    recorded = target_state(state, target_id).get("links", {})

    for name, skill in sorted(desired.items()):
        link = target_root / name
        if not path_lexists(link):
            actions.append(LinkAction("create", target_id, name, link, skill.source_path))
        elif not is_link(link):
            actions.append(
                LinkAction(
                    "conflict",
                    target_id,
                    name,
                    link,
                    skill.source_path,
                    "destination is a real file or directory",
                )
            )
        elif same_path(resolved_link_target(link), skill.source_path):
            actions.append(LinkAction("ok", target_id, name, link, skill.source_path))
        else:
            actions.append(
                LinkAction(
                    "conflict",
                    target_id,
                    name,
                    link,
                    skill.source_path,
                    f"destination links to {resolved_link_target(link)}",
                )
            )

    for name, record in sorted(recorded.items()):
        if name in desired:
            continue
        if not isinstance(record, dict):
            actions.append(
                LinkAction("conflict", target_id, name, target_root / name, message="invalid state record")
            )
            continue
        link_value = record.get("link")
        source_value = record.get("source")
        if not isinstance(link_value, str) or not isinstance(source_value, str):
            actions.append(
                LinkAction("conflict", target_id, name, target_root / name, message="invalid state record")
            )
            continue
        link = Path(link_value)
        expected_source = Path(source_value)
        if not path_lexists(link):
            actions.append(LinkAction("forget", target_id, name, link, expected_source))
        elif not is_link(link):
            actions.append(
                LinkAction(
                    "conflict",
                    target_id,
                    name,
                    link,
                    expected_source,
                    "managed path became a real file or directory",
                )
            )
        elif same_path(resolved_link_target(link), expected_source):
            actions.append(LinkAction("remove", target_id, name, link, expected_source))
        else:
            actions.append(
                LinkAction(
                    "conflict",
                    target_id,
                    name,
                    link,
                    expected_source,
                    f"managed link target drifted to {resolved_link_target(link)}",
                )
            )
    return actions


def build_plan(
    manifest: dict[str, Any],
    manifest_path: Path,
    state: dict[str, Any],
    agent: str,
) -> tuple[list[SkillSpec], list[LinkAction]]:
    catalog = build_catalog(manifest, manifest_path)
    skills = enabled_skills(catalog)
    actions: list[LinkAction] = []
    for target_id in selected_target_ids(manifest, agent):
        target = manifest["targets"][target_id]
        target_root = target_path_for(target_id, target)
        actions.extend(plan_target(target_id, target_root, skills, state))
    return skills, actions


def print_actions(actions: Iterable[LinkAction]) -> None:
    counts: dict[str, int] = {}
    for action in actions:
        counts[action.kind] = counts.get(action.kind, 0) + 1
        if action.kind == "ok":
            continue
        suffix = f" ({action.message})" if action.message else ""
        if action.kind == "create":
            suffix = f" -> {action.source_path}"
        print(f"{action.kind.upper():8} [{action.target_id}] {action.link_path}{suffix}")
    summary = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
    print(f"Plan: {summary or 'no actions'}")


def sync_links(
    manifest: dict[str, Any],
    manifest_path: Path,
    agent: str,
    dry_run: bool = False,
) -> int:
    state_path = state_path_for(manifest, manifest_path)
    state = load_state(state_path)
    skills, actions = build_plan(manifest, manifest_path, state, agent)
    print_actions(actions)
    conflicts = [action for action in actions if action.kind == "conflict"]
    if conflicts:
        raise SkillCtlError("Sync stopped because conflicts require manual resolution")
    if dry_run:
        return 0

    target_ids = selected_target_ids(manifest, agent)
    for action in actions:
        if action.kind == "remove":
            remove_directory_link(action.link_path)
        elif action.kind == "create":
            assert action.source_path is not None
            create_directory_link(action.link_path, action.source_path)

    desired_by_name = {skill.name: skill for skill in skills}
    for target_id in target_ids:
        target = manifest["targets"][target_id]
        target_root = target_path_for(target_id, target)
        entry = target_state(state, target_id)
        entry["path"] = str(target_root)
        entry["links"] = {
            name: {
                "link": str(target_root / name),
                "source": str(skill.source_path),
                "skillId": skill.skill_id,
            }
            for name, skill in sorted(desired_by_name.items())
        }
    write_json_atomic(state_path, state)
    print(f"Synced {len(skills)} skills to {len(target_ids)} target(s).")
    return 0


def run_git(repo: Path, arguments: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    resolved_repo = repo.resolve()
    completed = subprocess.run(
        ["git", "-c", f"safe.directory={resolved_repo}", *arguments],
        cwd=resolved_repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise SkillCtlError(f"git {' '.join(arguments)} failed in {resolved_repo}: {detail}")
    return completed


def normalized_remote(value: str) -> str:
    return value.strip().rstrip("/").removesuffix(".git").lower()


def validate_existing_repo(
    source_id: str, source: dict[str, Any], source_path: Path
) -> list[str]:
    errors: list[str] = []
    if not (source_path / ".git").exists():
        return [f"{source_id}: not a Git repository at {source_path}"]
    remote = run_git(source_path, ["remote", "get-url", "origin"], check=False)
    expected_url = source.get("url")
    if remote.returncode != 0:
        errors.append(f"{source_id}: origin remote is missing")
    elif isinstance(expected_url, str) and normalized_remote(remote.stdout) != normalized_remote(expected_url):
        errors.append(
            f"{source_id}: origin is {remote.stdout.strip()!r}, expected {expected_url!r}"
        )
    return errors


def ensure_sources(
    manifest: dict[str, Any], manifest_path: Path, dry_run: bool
) -> bool:
    missing = False
    for source_id, source in manifest["sources"].items():
        if not isinstance(source, dict):
            raise SkillCtlError(f"Source {source_id!r} must be an object")
        destination = source_path_for(source_id, source, manifest_path)
        url = source.get("url")
        branch = source.get("branch", "main")
        if destination.exists():
            errors = validate_existing_repo(source_id, source, destination)
            if errors:
                raise SkillCtlError("; ".join(errors))
            print(f"OK       [{source_id}] {destination}")
            continue
        if not isinstance(url, str) or not url:
            raise SkillCtlError(f"Source {source_id!r} is missing a clone URL")
        if not isinstance(branch, str) or not branch:
            raise SkillCtlError(f"Source {source_id!r} has an invalid branch")
        missing = True
        print(f"CLONE    [{source_id}] {url} -> {destination}")
        if dry_run:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.clone-{uuid.uuid4().hex}")
        try:
            completed = subprocess.run(
                [
                    "git",
                    "clone",
                    "--branch",
                    branch,
                    "--single-branch",
                    url,
                    str(temporary),
                ],
                cwd=manifest_path.parent,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout).strip()
                raise SkillCtlError(f"Clone failed for {source_id}: {detail}")
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return missing


def source_status(
    source_id: str, source: dict[str, Any], manifest_path: Path
) -> tuple[str, list[str]]:
    path = source_path_for(source_id, source, manifest_path)
    errors = validate_existing_repo(source_id, source, path) if path.exists() else []
    if not path.exists():
        return "missing", []
    if errors:
        return "invalid", errors
    branch = run_git(path, ["branch", "--show-current"], check=False).stdout.strip() or "detached"
    commit = run_git(path, ["rev-parse", "--short", "HEAD"], check=False).stdout.strip()
    dirty = bool(run_git(path, ["status", "--porcelain"], check=False).stdout.strip())
    return f"branch={branch} commit={commit} dirty={'yes' if dirty else 'no'}", []


def update_sources(
    manifest: dict[str, Any], manifest_path: Path, check_only: bool
) -> None:
    for source_id, source in manifest["sources"].items():
        if not isinstance(source, dict):
            raise SkillCtlError(f"Source {source_id!r} must be an object")
        path = source_path_for(source_id, source, manifest_path)
        errors = validate_existing_repo(source_id, source, path)
        if errors:
            raise SkillCtlError("; ".join(errors))
        branch = source.get("branch", "main")
        current = run_git(path, ["branch", "--show-current"]).stdout.strip()
        if current != branch:
            raise SkillCtlError(
                f"{source_id}: checked out branch is {current or 'detached'}, expected {branch}"
            )
        dirty = run_git(path, ["status", "--porcelain"]).stdout.strip()
        if dirty and not check_only:
            raise SkillCtlError(f"{source_id}: working tree is dirty; refusing to update")
        print(f"FETCH    [{source_id}] origin/{branch}")
        run_git(path, ["fetch", "origin", branch])
        behind = run_git(path, ["rev-list", "--count", f"HEAD..origin/{branch}"]).stdout.strip()
        ahead = run_git(path, ["rev-list", "--count", f"origin/{branch}..HEAD"]).stdout.strip()
        print(f"STATUS   [{source_id}] ahead={ahead} behind={behind}")
        if not check_only and behind != "0":
            run_git(path, ["merge", "--ff-only", f"origin/{branch}"])
            print(f"UPDATED  [{source_id}] {branch}")


def find_catalog_skill(catalog: list[SkillSpec], query: str) -> SkillSpec:
    exact_id = [skill for skill in catalog if skill.skill_id == query]
    if len(exact_id) == 1:
        return exact_id[0]
    matches = [skill for skill in catalog if skill.name == query]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SkillCtlError(f"Skill not found in configured collections: {query}")
    choices = ", ".join(skill.skill_id for skill in matches)
    raise SkillCtlError(f"Skill name is ambiguous; use one of: {choices}")


def set_skill_disabled(
    manifest: dict[str, Any], manifest_path: Path, query: str, disabled: bool
) -> SkillSpec:
    catalog = build_catalog(manifest, manifest_path, include_disabled=True)
    skill = find_catalog_skill(catalog, query)
    collection = next(
        item for item in manifest["collections"] if item.get("id") == skill.collection_id
    )
    excludes = collection.setdefault("exclude", [])
    if not isinstance(excludes, list):
        raise SkillCtlError(f"Collection {skill.collection_id!r} exclude must be an array")
    if disabled and skill.relative_path not in excludes:
        excludes.append(skill.relative_path)
        excludes.sort()
    elif not disabled and skill.relative_path in excludes:
        excludes.remove(skill.relative_path)
    write_json_atomic(manifest_path, manifest)
    return skill


def clean_links(
    manifest: dict[str, Any], manifest_path: Path, agent: str, dry_run: bool
) -> int:
    state_path = state_path_for(manifest, manifest_path)
    state = load_state(state_path)
    actions: list[LinkAction] = []
    for target_id in selected_target_ids(manifest, agent):
        entry = target_state(state, target_id)
        for name, record in sorted(entry.get("links", {}).items()):
            if not isinstance(record, dict):
                actions.append(
                    LinkAction("conflict", target_id, name, Path(name), message="invalid state record")
                )
                continue
            link = Path(record.get("link", ""))
            source = Path(record.get("source", ""))
            if not path_lexists(link):
                actions.append(LinkAction("forget", target_id, name, link, source))
            elif is_link(link) and same_path(resolved_link_target(link), source):
                actions.append(LinkAction("remove", target_id, name, link, source))
            else:
                actions.append(
                    LinkAction(
                        "conflict",
                        target_id,
                        name,
                        link,
                        source,
                        "path is not the unchanged link recorded by skillctl",
                    )
                )
    print_actions(actions)
    if any(action.kind == "conflict" for action in actions):
        raise SkillCtlError("Clean stopped because conflicts require manual resolution")
    if dry_run:
        return 0
    for action in actions:
        if action.kind == "remove":
            remove_directory_link(action.link_path)
    for target_id in selected_target_ids(manifest, agent):
        target_state(state, target_id)["links"] = {}
    write_json_atomic(state_path, state)
    print("Removed all managed links for the selected target(s); sources were preserved.")
    return 0


def doctor(manifest: dict[str, Any], manifest_path: Path, agent: str) -> int:
    errors: list[str] = []
    warnings: list[str] = []
    for source_id, source in manifest["sources"].items():
        if not isinstance(source, dict):
            errors.append(f"{source_id}: source definition is not an object")
            continue
        path = source_path_for(source_id, source, manifest_path)
        if not path.exists():
            errors.append(f"{source_id}: source is missing at {path}")
            continue
        errors.extend(validate_existing_repo(source_id, source, path))
        branch = run_git(path, ["branch", "--show-current"], check=False).stdout.strip()
        expected_branch = source.get("branch", "main")
        if branch != expected_branch:
            warnings.append(
                f"{source_id}: branch is {branch or 'detached'}, expected {expected_branch}"
            )
        if run_git(path, ["status", "--porcelain"], check=False).stdout.strip():
            warnings.append(f"{source_id}: working tree is dirty")

    catalog: list[SkillSpec] = []
    try:
        catalog = build_catalog(manifest, manifest_path, include_disabled=True)
        enabled = enabled_skills(catalog)
        print(f"Skills: {len(enabled)} enabled, {len(catalog) - len(enabled)} disabled")
        for skill in enabled:
            for warning in skill.warnings:
                warnings.append(f"{skill.name}: {warning}")
    except SkillCtlError as exc:
        errors.append(str(exc))

    try:
        state = load_state(state_path_for(manifest, manifest_path))
        if catalog:
            _, actions = build_plan(manifest, manifest_path, state, agent)
            for action in actions:
                if action.kind == "conflict":
                    errors.append(f"{action.target_id}/{action.name}: {action.message}")
    except SkillCtlError as exc:
        errors.append(str(exc))

    for message in warnings:
        print(f"WARNING  {message}")
    for message in errors:
        print(f"ERROR    {message}")
    if errors:
        print(f"Doctor: failed with {len(errors)} error(s), {len(warnings)} warning(s).")
        return 1
    print(f"Doctor: healthy with {len(warnings)} warning(s).")
    return 0


def show_catalog(manifest: dict[str, Any], manifest_path: Path) -> int:
    catalog = build_catalog(manifest, manifest_path, include_disabled=True)
    current_collection = None
    for skill in catalog:
        if skill.collection_id != current_collection:
            current_collection = skill.collection_id
            print(f"\n[{current_collection}]")
        state = "disabled" if skill.disabled else "enabled"
        print(f"  {skill.name:<42} {state:<8} {skill.skill_id}")
    enabled_count = len(enabled_skills(catalog))
    print(f"\nCatalog: {enabled_count} enabled, {len(catalog) - enabled_count} disabled")
    return 0


def show_status(
    manifest: dict[str, Any], manifest_path: Path, agent: str
) -> int:
    print("Sources:")
    has_errors = False
    for source_id, source in manifest["sources"].items():
        status, errors = source_status(source_id, source, manifest_path)
        print(f"  {source_id:<20} {status}")
        for error in errors:
            has_errors = True
            print(f"    ERROR {error}")

    try:
        state = load_state(state_path_for(manifest, manifest_path))
        skills, actions = build_plan(manifest, manifest_path, state, agent)
        print(f"Skills: {len(skills)} desired")
        for target_id in selected_target_ids(manifest, agent):
            relevant = [action for action in actions if action.target_id == target_id]
            counts: dict[str, int] = {}
            for action in relevant:
                counts[action.kind] = counts.get(action.kind, 0) + 1
            summary = ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            print(f"  {target_id:<20} {summary or 'no actions'}")
            if counts.get("conflict"):
                has_errors = True
    except SkillCtlError as exc:
        print(f"ERROR {exc}")
        has_errors = True
    return 1 if has_errors else 0


def add_agent_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--agent",
        default="all",
        help="Target id from manifest, or 'all' (default: all)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skillctl",
        description="Manage a curated set of global agent skills with safe filesystem links.",
    )
    parser.add_argument(
        "--manifest",
        default=str(DEFAULT_MANIFEST),
        help=f"Manifest path (default: {DEFAULT_MANIFEST})",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("catalog", help="List configured skills and collections")

    plan = subparsers.add_parser("plan", help="Preview changes without writing")
    add_agent_argument(plan)

    sync = subparsers.add_parser("sync", help="Apply manifest links to global targets")
    add_agent_argument(sync)
    sync.add_argument("--dry-run", action="store_true", help="Preview only")

    setup = subparsers.add_parser("setup", help="Clone missing sources and sync links")
    add_agent_argument(setup)
    setup.add_argument("--dry-run", action="store_true", help="Preview only")

    status = subparsers.add_parser("status", help="Show source and link status")
    add_agent_argument(status)

    check = subparsers.add_parser("doctor", help="Validate sources, skills, and targets")
    add_agent_argument(check)

    update = subparsers.add_parser("update", help="Manually update source repositories")
    add_agent_argument(update)
    update.add_argument(
        "--check", action="store_true", help="Fetch and report without updating working trees"
    )
    update.add_argument(
        "--no-sync", action="store_true", help="Do not sync links after updating"
    )

    clean = subparsers.add_parser("clean", help="Remove only links owned by skillctl")
    add_agent_argument(clean)
    clean.add_argument("--dry-run", action="store_true", help="Preview only")

    disable = subparsers.add_parser("disable", help="Exclude a skill and sync")
    disable.add_argument("skill", help="Unique skill name or source:path id")
    add_agent_argument(disable)
    disable.add_argument("--no-sync", action="store_true")

    enable = subparsers.add_parser("enable", help="Re-enable an excluded skill and sync")
    enable.add_argument("skill", help="Unique skill name or source:path id")
    add_agent_argument(enable)
    enable.add_argument("--no-sync", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manifest_path = Path(args.manifest).expanduser().resolve()
    try:
        manifest = load_manifest(manifest_path)
        if args.command == "catalog":
            return show_catalog(manifest, manifest_path)
        if args.command == "plan":
            state = load_state(state_path_for(manifest, manifest_path))
            _, actions = build_plan(manifest, manifest_path, state, args.agent)
            print_actions(actions)
            return 1 if any(action.kind == "conflict" for action in actions) else 0
        if args.command == "sync":
            return sync_links(manifest, manifest_path, args.agent, args.dry_run)
        if args.command == "setup":
            missing_sources = ensure_sources(manifest, manifest_path, args.dry_run)
            if args.dry_run and missing_sources:
                print("Dry run stopped before skill validation because missing sources are not cloned.")
                return 0
            return sync_links(manifest, manifest_path, args.agent, args.dry_run)
        if args.command == "status":
            return show_status(manifest, manifest_path, args.agent)
        if args.command == "doctor":
            return doctor(manifest, manifest_path, args.agent)
        if args.command == "update":
            update_sources(manifest, manifest_path, args.check)
            if not args.check and not args.no_sync:
                return sync_links(manifest, manifest_path, args.agent)
            return 0
        if args.command == "clean":
            return clean_links(manifest, manifest_path, args.agent, args.dry_run)
        if args.command in ("disable", "enable"):
            disabled = args.command == "disable"
            skill = set_skill_disabled(manifest, manifest_path, args.skill, disabled)
            verb = "Disabled" if disabled else "Enabled"
            print(f"{verb} {skill.name} in {manifest_path}")
            if not args.no_sync:
                manifest = load_manifest(manifest_path)
                return sync_links(manifest, manifest_path, args.agent)
            return 0
        raise SkillCtlError(f"Unsupported command: {args.command}")
    except SkillCtlError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
