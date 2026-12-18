"""Read-only K3s scope, inventory, and ``ps`` presentation support.

The module deliberately leaves transport, deadlines, log reads, and the CLI
result envelope to its caller. ``MetadataClient`` is a small async protocol;
responses may be plain dictionaries with Kubernetes JSON (camelCase) keys or
Kubernetes client models (snake_case attributes).
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import tabulate

from . import k3s_health
from .helpers import shorten
from .k3s_health import (
    DeploymentTarget,
    K3sHealthConfig,
    K3sHealthConfigError,
)

__all__ = [
    "ContainerRecord",
    "Inventory",
    "LogSource",
    "MetadataClient",
    "ObserveConfig",
    "ObserveConfigError",
    "ObserveError",
    "PodRecord",
    "PsOptionError",
    "PsOptions",
    "load_observe_config",
    "log_sources",
    "parse_ps_options",
    "ps_rows",
    "render_ps",
    "revalidate_source",
    "select_inventory",
]

PAGE_LIMIT = 100
DEFAULT_PS_COLUMNS = ("Service", "Pod", "Container", "Image", "State", "Ready")
ALL_PS_COLUMNS = ("Service", "Pod", "Container", "Image", "State", "Ready", "Restarts", "Command")
IMAGE_MAX_CHARS = 30
COMMAND_MAX_CHARS = 25

_CAMEL_FIRST = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_SECOND = re.compile(r"([a-z0-9])([A-Z])")


class ObserveError(RuntimeError):
    """A sanitized selection, validation, or observation error."""


class ObserveConfigError(K3sHealthConfigError, ObserveError):
    """An invalid observe configuration, also usable as a health config error."""


class PsOptionError(ValueError):
    """Invalid ``ps`` presentation options, detected before any API call."""


@dataclass(frozen=True)
class ObserveConfig:
    scope: K3sHealthConfig
    logs_services: tuple[str, ...] | None


@dataclass(frozen=True)
class ContainerRecord:
    name: str
    image: str
    state: str
    ready: bool
    restarts: int
    command: str
    available: bool


@dataclass(frozen=True)
class PodRecord:
    service: str
    deployment_name: str
    deployment_uid: str
    replica_set_name: str
    replica_set_uid: str
    pod_name: str
    pod_uid: str
    namespace: str
    containers: tuple[ContainerRecord, ...]


@dataclass(frozen=True)
class Inventory:
    deployments: tuple[DeploymentTarget, ...]
    pods: tuple[PodRecord, ...] = ()


@dataclass(frozen=True)
class LogSource:
    service: str
    deployment_name: str
    deployment_uid: str
    replica_set_name: str
    replica_set_uid: str
    pod_name: str
    pod_uid: str
    container: str


@dataclass(frozen=True)
class PsOptions:
    columns: tuple[str, ...] = DEFAULT_PS_COLUMNS
    quiet: bool = False
    full: bool = False


class MetadataClient(Protocol):
    """Structural async protocol for the scoped metadata reads."""

    async def list_deployments(
        self,
        namespace: str,
        selector: str,
        limit: int,
        continue_token: str | None,
    ) -> Any: ...

    async def list_replica_sets(
        self,
        namespace: str,
        selector: str,
        limit: int,
        continue_token: str | None,
    ) -> Any: ...

    async def list_pods(
        self,
        namespace: str,
        selector: str,
        limit: int,
        continue_token: str | None,
    ) -> Any: ...

    async def read_pod(self, namespace: str, name: str) -> Any: ...


def load_observe_config(path: Path) -> ObserveConfig:
    """Load the shared health scope and the optional explicit logs group."""
    try:
        scope = k3s_health.load_k3s_health_config(path)
    except K3sHealthConfigError as exc:
        raise ObserveConfigError(str(exc)) from exc

    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ObserveConfigError(f"Could not read K3s observe configuration file: {path}.") from exc
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ObserveConfigError(f"K3s observe configuration is not valid TOML: {path}.") from exc

    services = config.get("services", {})
    if not isinstance(services, dict):
        raise ObserveConfigError("[services] must be a TOML table.")
    logs_services: tuple[str, ...] | None = None
    if "logs" in services:
        logs_value = services["logs"]
        if not isinstance(logs_value, list) or any(
            not isinstance(service, str) or not service.strip() for service in logs_value
        ):
            raise ObserveConfigError("[services].logs must be a list of non-empty service-name strings.")
        logs_services = tuple(logs_value)
    return ObserveConfig(scope=scope, logs_services=logs_services)


def _snake_key(key: Any) -> str:
    text = key if isinstance(key, str) else str(key)
    first = _CAMEL_FIRST.sub(r"\1_\2", text)
    return _CAMEL_SECOND.sub(r"\1_\2", first).lower()


def _normalize(value: Any) -> Any:
    """Convert Kubernetes JSON/model data to snake_case plain containers."""
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dict):
        normalized = {}
        for field, item in value.items():
            key = _snake_key(field)
            normalized[key] = item if key == "labels" else _normalize(item)
        return normalized
    if isinstance(value, list | tuple):
        return [_normalize(item) for item in value]
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return _normalize(to_dict())
    if hasattr(value, "__dict__"):
        return _normalize(vars(value))
    return value


def _value(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _metadata(obj: Any) -> dict[str, Any]:
    metadata = _value(obj, "metadata")
    return metadata if isinstance(metadata, dict) else {}


def _labels(obj: Any) -> dict[str, Any]:
    labels = _value(_metadata(obj), "labels")
    return labels if isinstance(labels, dict) else {}


def _in_project(obj: Any, config: K3sHealthConfig) -> bool:
    return _labels(obj).get(config.selector_key) == config.selector_value


def _identity(value: Any, description: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ObserveError(f"{description} has no valid name or UID.")
    return value


def _strict_controller_owner(obj: Any, kind: str, name: str, uid: str) -> bool:
    metadata = _metadata(obj)
    references = _value(metadata, "owner_references", []) or []
    if not isinstance(references, list):
        return False
    return any(
        isinstance(reference, dict)
        and _value(reference, "kind") == kind
        and _value(reference, "name") == name
        and _value(reference, "uid") == uid
        and _value(reference, "controller") is True
        for reference in references
    )


def _parse_page(response: Any) -> tuple[list[Any], str | None]:
    data = _normalize(response)
    if not isinstance(data, dict):
        raise ObserveError("Kubernetes list response was not an object.")
    items = data.get("items")
    if not isinstance(items, list):
        raise ObserveError("Kubernetes list response items must be a list.")
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        raise ObserveError("Kubernetes list response metadata must be an object.")
    token = next((metadata[key] for key in ("continue", "_continue") if key in metadata), None)
    if token is None or token == "":
        return items, None
    if not isinstance(token, str):
        raise ObserveError("Kubernetes pagination token must be a non-empty string.")
    return items, token


async def _collect_pages(fetch: Any, namespace: str, selector: str) -> list[Any]:
    items: list[Any] = []
    seen_tokens: set[str] = set()
    token: str | None = None
    while True:
        try:
            response = await fetch(namespace, selector, PAGE_LIMIT, token)
        except ObserveError:
            raise
        except Exception as exc:
            raise ObserveError(f"Kubernetes metadata page request failed ({type(exc).__name__}).") from exc
        page_items, next_token = _parse_page(response)
        items.extend(page_items)
        if next_token is None:
            return items
        if next_token in seen_tokens:
            raise ObserveError("Kubernetes pagination token repeated; refusing to loop.")
        seen_tokens.add(next_token)
        token = next_token


def _service_patterns(service: str | Collection[str] | None) -> list[str]:
    try:
        return k3s_health._service_patterns(service)
    except K3sHealthConfigError as exc:
        raise ObserveError(str(exc)) from exc


def _effective_patterns(
    config: ObserveConfig,
    *,
    service: str | Collection[str] | None,
    logs: bool,
    show_all: bool,
) -> list[str]:
    if logs and show_all:
        return ["*"]
    explicit = _service_patterns(service)
    if explicit:
        return explicit
    if logs and config.logs_services is not None:
        if not config.logs_services:
            raise ObserveError("The configured [services].logs selection is empty.")
        return _service_patterns(config.logs_services)
    return ["*"]


def _select_targets(
    deployments: list[Any],
    scope: K3sHealthConfig,
    patterns: list[str],
) -> list[DeploymentTarget]:
    scoped_deployments = [
        deployment
        for deployment in deployments
        if isinstance(deployment, dict) and _metadata(deployment).get("namespace") == scope.namespace
    ]
    try:
        targets = k3s_health.select_deployments(
            scoped_deployments,
            scope,
            service=patterns,
            show_all=False,
        )
    except K3sHealthConfigError as exc:
        raise ObserveError(str(exc)) from exc
    for target in targets:
        _identity(target.name, f"Selected Deployment for service {target.service!r}")
        _identity(target.uid, f"Selected Deployment for service {target.service!r}")
    return targets


@dataclass(frozen=True)
class _ReplicaSetLink:
    service: str
    deployment_name: str
    deployment_uid: str
    name: str
    uid: str


def _state_name(container_status: Any) -> str:
    if not isinstance(container_status, dict):
        return "unknown"
    state = _value(container_status, "state")
    if not isinstance(state, dict):
        return "unknown"
    if _value(state, "running") is not None:
        return "running"
    if _value(state, "waiting") is not None:
        return "waiting"
    if _value(state, "terminated") is not None:
        return "terminated"
    return "unknown"


def _restart_count(container_status: Any) -> int:
    if not isinstance(container_status, dict):
        return 0
    value = _value(container_status, "restart_count", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _container_started(container_status: Any) -> bool:
    if not isinstance(container_status, dict):
        return False
    if _value(container_status, "container_id"):
        return True
    for key in ("state", "last_state"):
        state = _value(container_status, key)
        if not isinstance(state, dict):
            continue
        if _value(state, "running") is not None or _value(state, "terminated") is not None:
            return True
    return False


def _command_text(container_spec: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("command", "args"):
        value = _value(container_spec, key)
        if value is None:
            continue
        if isinstance(value, str):
            if value:
                parts.append(value)
        elif isinstance(value, list | tuple):
            parts.extend(str(item) for item in value if item is not None)
        else:
            parts.append(str(value))
    return " ".join(parts) if parts else "-"


def _parse_containers(pod: Any, pod_name: str) -> tuple[ContainerRecord, ...]:
    spec = _value(pod, "spec")
    raw_containers = _value(spec, "containers", []) if isinstance(spec, dict) else []
    if raw_containers is None:
        raw_containers = []
    if not isinstance(raw_containers, list):
        raise ObserveError(f"Selected Pod {pod_name!r} has an invalid containers list.")

    status = _value(pod, "status")
    raw_statuses = _value(status, "container_statuses", []) if isinstance(status, dict) else []
    status_by_name: dict[str, dict[str, Any]] = {}
    if isinstance(raw_statuses, list):
        for item in raw_statuses:
            if not isinstance(item, dict):
                continue
            name = _value(item, "name")
            if isinstance(name, str) and name and name not in status_by_name:
                status_by_name[name] = item

    records: list[ContainerRecord] = []
    seen_names: set[str] = set()
    for container_spec in raw_containers:
        if not isinstance(container_spec, dict):
            raise ObserveError(f"Selected Pod {pod_name!r} contains an invalid regular container.")
        name = _value(container_spec, "name")
        if not isinstance(name, str) or not name or name != name.strip():
            raise ObserveError(f"Selected Pod {pod_name!r} has a regular container without a valid name.")
        if name in seen_names:
            raise ObserveError(f"Selected Pod {pod_name!r} has duplicate regular container {name!r}.")
        seen_names.add(name)
        container_status = status_by_name.get(name)
        image = _value(container_spec, "image")
        records.append(
            ContainerRecord(
                name=name,
                image=image if isinstance(image, str) else "",
                state=_state_name(container_status),
                ready=_value(container_status, "ready", False) is True,
                restarts=_restart_count(container_status),
                command=_command_text(container_spec),
                available=_container_started(container_status),
            )
        )
    return tuple(records)


async def select_inventory(
    client: MetadataClient,
    config: ObserveConfig,
    *,
    service: str | Collection[str] | None = None,
    logs: bool = False,
    show_all: bool = False,
) -> Inventory:
    """Select scoped Deployments and their verified ReplicaSet/Pod inventory."""
    scope = config.scope
    patterns = _effective_patterns(config, service=service, logs=logs, show_all=show_all)
    deployments_raw = await _collect_pages(client.list_deployments, scope.namespace, scope.selector)
    targets = _select_targets(deployments_raw, scope, patterns)
    targets_by_service = {target.service: target for target in targets}

    replica_sets_raw = await _collect_pages(client.list_replica_sets, scope.namespace, scope.selector)
    links_by_service: dict[str, list[_ReplicaSetLink]] = {}
    for replica_set in replica_sets_raw:
        if not isinstance(replica_set, dict):
            continue
        metadata = _metadata(replica_set)
        if metadata.get("namespace") != scope.namespace or not _in_project(replica_set, scope):
            continue
        service_name = k3s_health._service_name(replica_set)
        if not service_name or service_name not in targets_by_service:
            continue
        target = targets_by_service[service_name]
        if not _strict_controller_owner(replica_set, "Deployment", target.name, target.uid):
            continue
        replica_set_name = _identity(metadata.get("name"), f"ReplicaSet for service {service_name!r}")
        replica_set_uid = _identity(metadata.get("uid"), f"ReplicaSet for service {service_name!r}")
        links_by_service.setdefault(service_name, []).append(
            _ReplicaSetLink(
                service=service_name,
                deployment_name=target.name,
                deployment_uid=target.uid,
                name=replica_set_name,
                uid=replica_set_uid,
            )
        )

    pods_raw = await _collect_pages(client.list_pods, scope.namespace, scope.selector)
    pod_records: list[PodRecord] = []
    for pod in pods_raw:
        if not isinstance(pod, dict):
            continue
        metadata = _metadata(pod)
        if metadata.get("namespace") != scope.namespace or not _in_project(pod, scope):
            continue
        service_name = k3s_health._service_name(pod)
        if not service_name or service_name not in targets_by_service:
            continue
        link = next(
            (
                candidate
                for candidate in links_by_service.get(service_name, [])
                if _strict_controller_owner(pod, "ReplicaSet", candidate.name, candidate.uid)
            ),
            None,
        )
        if link is None:
            continue
        pod_name = _identity(metadata.get("name"), f"Pod for service {service_name!r}")
        pod_uid = _identity(metadata.get("uid"), f"Pod for service {service_name!r}")
        pod_records.append(
            PodRecord(
                service=service_name,
                deployment_name=link.deployment_name,
                deployment_uid=link.deployment_uid,
                replica_set_name=link.name,
                replica_set_uid=link.uid,
                pod_name=pod_name,
                pod_uid=pod_uid,
                namespace=scope.namespace,
                containers=_parse_containers(pod, pod_name),
            )
        )
    pod_records.sort(key=lambda item: (item.service, item.pod_name))
    return Inventory(deployments=tuple(targets), pods=tuple(pod_records))


def log_sources(inventory: Inventory) -> tuple[LogSource, ...]:
    """Return frozen regular-container log sources, or diagnose missing ones."""
    pods_by_service: dict[str, list[PodRecord]] = {}
    for pod in inventory.pods:
        pods_by_service.setdefault(pod.service, []).append(pod)

    sources: list[LogSource] = []
    missing: list[str] = []
    for target in sorted(inventory.deployments, key=lambda item: item.service):
        service_name = target.service
        pods = pods_by_service.get(service_name, [])
        if not pods:
            missing.append(f"service {service_name!r} has no selected Pods with available container logs")
            continue
        service_has_containers = False
        for pod in sorted(pods, key=lambda item: item.pod_name):
            for container in sorted(pod.containers, key=lambda item: item.name):
                service_has_containers = True
                locator = f"{service_name}/{pod.pod_name}/{container.name}"
                if not container.available:
                    missing.append(f"{locator} has never been started and has no logs")
                    continue
                sources.append(
                    LogSource(
                        service=service_name,
                        deployment_name=pod.deployment_name,
                        deployment_uid=pod.deployment_uid,
                        replica_set_name=pod.replica_set_name,
                        replica_set_uid=pod.replica_set_uid,
                        pod_name=pod.pod_name,
                        pod_uid=pod.pod_uid,
                        container=container.name,
                    )
                )
        if not service_has_containers:
            missing.append(f"service {service_name!r} has no regular containers with logs")
    if missing:
        raise ObserveError(f"Missing log sources: {'; '.join(missing)}.")
    return tuple(sources)


def _reject_changed_scope(obj: Any, scope: K3sHealthConfig, service: str, kind: str) -> None:
    if _metadata(obj).get("namespace") != scope.namespace:
        raise ObserveError(f"Selected {kind} for service {service!r} is outside the configured namespace.")
    if not _in_project(obj, scope):
        raise ObserveError(f"Selected {kind} for service {service!r} left the configured project label scope.")
    if k3s_health._service_name(obj) != service:
        raise ObserveError(f"Selected {kind} for service {service!r} changed its service label.")


async def revalidate_source(client: MetadataClient, config: ObserveConfig, source: LogSource) -> None:
    """Recheck the frozen Deployment -> ReplicaSet -> Pod chain before a log read."""
    scope = config.scope

    deployments = await _collect_pages(client.list_deployments, scope.namespace, scope.selector)
    deployment_candidates = [
        item
        for item in deployments
        if isinstance(item, dict)
        and _metadata(item).get("namespace") == scope.namespace
        and _metadata(item).get("name") == source.deployment_name
    ]
    if not deployment_candidates:
        raise ObserveError(
            f"Selected Deployment {source.deployment_name!r} for service {source.service!r} "
            "is missing or outside scope."
        )
    if len(deployment_candidates) != 1:
        raise ObserveError(f"Selected Deployment {source.deployment_name!r} is ambiguous in the scoped response.")
    deployment = deployment_candidates[0]
    if _metadata(deployment).get("uid") != source.deployment_uid:
        raise ObserveError(f"Selected Deployment {source.deployment_name!r} was replaced (UID changed).")
    if _value(_metadata(deployment), "deletion_timestamp"):
        raise ObserveError(f"Selected Deployment {source.deployment_name!r} is being deleted.")
    _reject_changed_scope(deployment, scope, source.service, "Deployment")
    _identity(source.deployment_name, "Log source Deployment")
    _identity(source.deployment_uid, "Log source Deployment")

    replica_sets = await _collect_pages(client.list_replica_sets, scope.namespace, scope.selector)
    replica_set_candidates = [
        item
        for item in replica_sets
        if isinstance(item, dict)
        and _metadata(item).get("namespace") == scope.namespace
        and _metadata(item).get("name") == source.replica_set_name
    ]
    if not replica_set_candidates:
        raise ObserveError(
            f"Selected ReplicaSet {source.replica_set_name!r} for service {source.service!r} "
            "is missing or outside scope."
        )
    if len(replica_set_candidates) != 1:
        raise ObserveError(f"Selected ReplicaSet {source.replica_set_name!r} is ambiguous in the scoped response.")
    replica_set = replica_set_candidates[0]
    if _metadata(replica_set).get("uid") != source.replica_set_uid:
        raise ObserveError(f"Selected ReplicaSet {source.replica_set_name!r} was replaced (UID changed).")
    if _value(_metadata(replica_set), "deletion_timestamp"):
        raise ObserveError(f"Selected ReplicaSet {source.replica_set_name!r} is being deleted.")
    _reject_changed_scope(replica_set, scope, source.service, "ReplicaSet")
    if not _strict_controller_owner(replica_set, "Deployment", source.deployment_name, source.deployment_uid):
        raise ObserveError(
            f"Selected ReplicaSet {source.replica_set_name!r} is no longer controlled by Deployment "
            f"{source.deployment_name!r} (UID mismatch)."
        )
    _identity(source.replica_set_name, "Log source ReplicaSet")
    _identity(source.replica_set_uid, "Log source ReplicaSet")

    try:
        raw_pod = await client.read_pod(scope.namespace, source.pod_name)
    except ObserveError:
        raise
    except Exception as exc:
        raise ObserveError(f"Kubernetes metadata read request failed ({type(exc).__name__}).") from exc
    pod = _normalize(raw_pod)
    if not isinstance(pod, dict):
        raise ObserveError(f"Selected Pod {source.pod_name!r} could not be read as an object.")
    metadata = _metadata(pod)
    if metadata.get("namespace") != scope.namespace:
        raise ObserveError(f"Selected Pod {source.pod_name!r} is outside the configured namespace.")
    if metadata.get("name") != source.pod_name:
        raise ObserveError(f"Selected Pod {source.pod_name!r} was replaced (name mismatch).")
    if metadata.get("uid") != source.pod_uid:
        raise ObserveError(f"Selected Pod {source.pod_name!r} was replaced (UID changed).")
    _reject_changed_scope(pod, scope, source.service, "Pod")
    if not _strict_controller_owner(pod, "ReplicaSet", source.replica_set_name, source.replica_set_uid):
        raise ObserveError(
            f"Selected Pod {source.pod_name!r} is no longer controlled by ReplicaSet "
            f"{source.replica_set_name!r} (UID mismatch)."
        )
    _identity(source.pod_name, "Log source Pod")
    _identity(source.pod_uid, "Log source Pod")

    containers = _parse_containers(pod, source.pod_name)
    container = next((item for item in containers if item.name == source.container), None)
    if container is None:
        raise ObserveError(
            f"Selected container {source.pod_name}/{source.container} is no longer a current regular container."
        )
    if not container.available:
        raise ObserveError(
            f"Selected container {source.pod_name}/{source.container} has never been started and has no current logs."
        )


def parse_ps_options(
    *,
    columns: Collection[str] | str | None = None,
    quiet: bool = False,
    full: bool = False,
) -> PsOptions:
    """Validate ``ps`` presentation flags and canonicalize column headers."""
    raw_columns: list[str] = []
    explicit_columns = False
    if columns is not None:
        entries = ([columns] if columns != "" else []) if isinstance(columns, str) else list(columns)
        if entries:
            explicit_columns = True
        for entry in entries:
            if not isinstance(entry, str):
                raise PsOptionError("ps column names must be strings.")
            for part in entry.split(","):
                name = part.strip()
                if not name:
                    raise PsOptionError("ps column names must not be empty.")
                raw_columns.append(name)

    if quiet and explicit_columns:
        raise PsOptionError("--quiet cannot be combined with --columns.")
    if quiet and full:
        raise PsOptionError("--quiet cannot be combined with --full.")

    canonical_by_lower = {name.lower(): name for name in ALL_PS_COLUMNS}
    selected: list[str] = []
    seen: set[str] = set()
    for name in raw_columns:
        canonical = canonical_by_lower.get(name.lower())
        if canonical is None:
            raise PsOptionError(f"Unknown ps column {name!r}; choose from: {', '.join(ALL_PS_COLUMNS)}.")
        if canonical in seen:
            raise PsOptionError(f"Duplicate ps column {canonical!r}.")
        seen.add(canonical)
        selected.append(canonical)
    chosen = tuple(selected) if explicit_columns else DEFAULT_PS_COLUMNS
    return PsOptions(columns=chosen, quiet=bool(quiet), full=bool(full))


def ps_rows(inventory: Inventory, *, show_all: bool = False) -> list[dict[str, Any]]:
    """Build stable full rows for ``ps``; ``show_all`` only changes row visibility."""
    rows: list[dict[str, Any]] = []
    for pod in inventory.pods:
        for container in pod.containers:
            if not show_all and container.state != "running":
                continue
            rows.append(
                {
                    "Service": pod.service,
                    "Pod": pod.pod_name,
                    "Container": container.name,
                    "Image": container.image,
                    "State": container.state.lower(),
                    "Ready": container.ready,
                    "Restarts": container.restarts,
                    "Command": container.command,
                }
            )
    rows.sort(key=lambda row: (row["Service"], row["Pod"], row["Container"]))
    return rows


def render_ps(rows: list[dict[str, Any]], options: PsOptions) -> str:
    """Render ``ps`` rows as bare quiet locators or the projected table.

    Image values are shortened after 30 characters and Command values after 25
    characters unless ``options.full`` is set; the Compose text is retained as
    a prefix followed by ``...`` by the shared ``shorten`` helper.
    """
    if not rows:
        return ""
    if options.quiet:
        return "\n".join(f"{row['Pod']}/{row['Container']}" for row in rows)

    projected: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {}
        for column in options.columns:
            value = row.get(column, "")
            if not options.full:
                if column == "Image" and isinstance(value, str):
                    value = shorten(value, IMAGE_MAX_CHARS)
                elif column == "Command" and isinstance(value, str):
                    value = shorten(value, COMMAND_MAX_CHARS)
            item[column] = value
        projected.append(item)
    return tabulate.tabulate(projected, headers="keys")
