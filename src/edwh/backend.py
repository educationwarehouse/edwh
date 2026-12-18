"""Backend selection for the incremental ``ew health`` migration."""

import os
from pathlib import Path
import re
import typing as t

import yaml

Backend = t.Literal["docker", "k3s"]


class ManifestDetectionError(ValueError):
    """A malformed manifest in the designated ``k8s/`` directory."""


def _is_kubernetes_resource(document: t.Any, seen_lists: set[int] | None = None) -> bool:
    if not isinstance(document, dict):
        return False

    if document.get("kind") == "Kustomization":
        return False

    if document.get("kind") == "List" and document.get("apiVersion") == "v1":
        seen_lists = seen_lists if seen_lists is not None else set()
        identity = id(document)
        if identity in seen_lists:
            return False
        seen_lists.add(identity)
        items = document.get("items")
        return isinstance(items, list) and any(_is_kubernetes_resource(item, seen_lists) for item in items)

    metadata = document.get("metadata")
    api_version = document.get("apiVersion")
    valid_api_version = isinstance(api_version, str) and re.fullmatch(
        r"v1|[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?/v[1-9][0-9]*(?:(?:alpha|beta)[1-9][0-9]*)?",
        api_version,
    )
    return (
        bool(valid_api_version)
        and isinstance(document.get("kind"), str)
        and bool(document["kind"].strip())
        and isinstance(metadata, dict)
        and isinstance(metadata.get("name"), str)
        and bool(metadata["name"].strip())
    )


def _looks_like_malformed_resource(document: t.Any) -> bool:
    """Recognize incomplete resource-shaped YAML in the designated manifest tree."""
    if not isinstance(document, dict) or document.get("kind") == "Kustomization":
        return False
    has_resource_fields = any(key in document for key in ("apiVersion", "kind", "metadata"))
    if not has_resource_fields:
        return False
    kind = document.get("kind")
    api_version = document.get("apiVersion")
    return (isinstance(kind, str) and bool(kind.strip())) or (
        isinstance(api_version, str) and bool(api_version.strip())
    )


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _project_yaml_files(project_root: Path) -> tuple[list[Path], list[Path]]:
    """Return root YAML files and YAML files under the project's ``k8s/``."""
    root_files: list[Path] = []
    for path in sorted((*project_root.glob("*.yaml"), *project_root.glob("*.yml"))):
        try:
            if path.is_file() and _is_within(path.resolve(), project_root):
                root_files.append(path)
        except OSError:
            continue

    k8s_files: list[Path] = []
    k8s_dir = project_root / "k8s"
    try:
        resolved_k8s_dir = k8s_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        return root_files, k8s_files

    if not resolved_k8s_dir.is_dir() or not _is_within(resolved_k8s_dir, project_root):
        return root_files, k8s_files

    for current, dirs, filenames in os.walk(resolved_k8s_dir, followlinks=False):
        current_path = Path(current)
        safe_dirs = []
        for name in dirs:
            path = current_path / name
            try:
                if not path.is_symlink() and _is_within(path.resolve(), project_root):
                    safe_dirs.append(name)
            except (OSError, RuntimeError):
                continue
        dirs[:] = sorted(safe_dirs)
        for filename in sorted(filenames):
            path = current_path / filename
            if path.suffix.lower() not in {".yaml", ".yml"}:
                continue
            try:
                if path.is_file() and _is_within(path.resolve(), project_root):
                    k8s_files.append(path)
            except OSError:
                continue

    return root_files, k8s_files


def _contains_resource(path: Path, *, strict: bool) -> bool:
    try:
        with path.open(encoding="utf-8") as stream:
            found_resource = False
            for document in yaml.safe_load_all(stream):
                if _is_kubernetes_resource(document):
                    found_resource = True
                elif strict and _looks_like_malformed_resource(document):
                    raise ManifestDetectionError(
                        f"invalid Kubernetes resource in {path}: expected apiVersion, kind, and metadata.name"
                    )
            return found_resource
    except ManifestDetectionError:
        raise
    except yaml.YAMLError as error:
        if strict:
            mark = getattr(error, "problem_mark", None)
            location = f":{mark.line + 1}:{mark.column + 1}" if mark is not None else ""
            raise ManifestDetectionError(f"invalid Kubernetes manifest {path}{location}") from error
        # Root-level YAML is also commonly Compose input and is not assumed to be
        # a Kubernetes manifest unless it can be parsed as one.
        return False
    except (OSError, UnicodeError) as error:
        if strict:
            raise ManifestDetectionError(f"could not read Kubernetes manifest {path}") from error
        # Root-level YAML is also commonly Compose input and is not assumed to be
        # a Kubernetes manifest unless it can be parsed as one.
        return False


def detect_backend(project_dir: Path | str | None = None) -> Backend:
    """Choose K3s when this project contains a recognizable Kubernetes resource."""
    project_root = Path(project_dir or Path.cwd()).resolve()
    root_files, k8s_files = _project_yaml_files(project_root)

    # Malformed files in k8s/ are configuration errors even if another file
    # already contains a resource, so inspect the full designated manifest set.
    found_resource = False
    for path in root_files:
        found_resource = _contains_resource(path, strict=False) or found_resource
    for path in k8s_files:
        found_resource = _contains_resource(path, strict=True) or found_resource

    return "k3s" if found_resource else "docker"


def selected_backend(explicit: Backend | None = None) -> Backend:
    """Return an explicit choice, or detect from the current project when omitted."""
    if explicit is not None:
        return explicit
    return detect_backend()
