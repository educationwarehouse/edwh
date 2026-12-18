"""Read-only Kubernetes health checks for the optional K3s backend."""

from __future__ import annotations

import fnmatch
import math
import os
import re
import time
import tomllib
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

import invoke

from .helpers import write_task_result

DEFAULT_WAIT_TIMEOUT = 120.0
API_REQUEST_TIMEOUT = 10.0
POLL_INTERVAL = 1.0
SERVICE_LABEL = "app.kubernetes.io/name"
TERMINAL_DEPLOYMENT_REASONS = {"ProgressDeadlineExceeded", "ReplicaSetCreateError"}

_LABEL_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?$")
_DNS_LABEL = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")
_DNS_SUBDOMAIN = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")
_LABEL_VALUE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?$")


class K3sHealthConfigError(ValueError):
    """A missing or invalid K3s health configuration value."""


class K3sHealthError(RuntimeError):
    """A sanitized operational error from the K3s health backend."""


@dataclass(frozen=True)
class K3sHealthConfig:
    context: str
    namespace: str
    selector: str
    selector_key: str
    selector_value: str
    wait_timeout: float
    health_services: tuple[str, ...] | None


@dataclass(frozen=True)
class DeploymentTarget:
    name: str
    uid: str
    service: str


@dataclass(frozen=True)
class ContainerDetail:
    pod: str
    container: str
    state: str
    probe: str
    reason: str | None = None


@dataclass(frozen=True)
class ServiceStatus:
    service: str
    ready: bool
    desired_replicas: int
    ready_replicas: int
    terminal_reason: str | None
    reasons: tuple[str, ...]
    containers: tuple[ContainerDetail, ...]


def _validate_label_key(key: str) -> bool:
    if len(key) > 317 or key.count("/") > 1:
        return False
    name = key.rsplit("/", 1)[-1]
    if len(name) > 63 or not _LABEL_NAME.fullmatch(name):
        return False
    if "/" not in key:
        return True
    prefix = key.split("/", 1)[0]
    return len(prefix) <= 253 and all(len(part) <= 63 and _DNS_SUBDOMAIN.fullmatch(part) for part in prefix.split("."))


def _validate_label_value(value: str) -> bool:
    return bool(value) and len(value) <= 63 and bool(_LABEL_VALUE.fullmatch(value))


def load_k3s_health_config(config_path: Path) -> K3sHealthConfig:
    """Read and validate the TOML config without loading the project environment."""
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise K3sHealthConfigError(f"Could not read K3s health configuration file: {config_path}.") from exc
    except (UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise K3sHealthConfigError(f"K3s health configuration is not valid TOML: {config_path}.") from exc

    k3s = config.get("k3s")
    if not isinstance(k3s, dict):
        raise K3sHealthConfigError("K3s health configuration must contain a [k3s] table.")

    context = k3s.get("context")
    namespace = k3s.get("namespace")
    selector = k3s.get("selector")
    if not isinstance(context, str) or not context.strip():
        raise K3sHealthConfigError("[k3s].context must be a non-empty kubeconfig context name.")
    if not isinstance(namespace, str) or len(namespace) > 63 or not _DNS_LABEL.fullmatch(namespace):
        raise K3sHealthConfigError("[k3s].namespace must be a valid Kubernetes namespace name.")
    if not isinstance(selector, str):
        raise K3sHealthConfigError("[k3s].selector must be one Kubernetes label equality, key=value.")
    if selector.count("=") != 1:
        raise K3sHealthConfigError("[k3s].selector must be one Kubernetes label equality, key=value.")
    selector_key, selector_value = selector.split("=", 1)
    if not _validate_label_key(selector_key) or not _validate_label_value(selector_value):
        raise K3sHealthConfigError("[k3s].selector must contain a valid label key and non-empty label value.")

    wait_timeout = k3s.get("wait_timeout", DEFAULT_WAIT_TIMEOUT)
    if isinstance(wait_timeout, bool) or not isinstance(wait_timeout, int | float):
        raise K3sHealthConfigError("[k3s].wait_timeout must be a finite positive number of seconds.")
    wait_timeout = float(wait_timeout)
    if not math.isfinite(wait_timeout) or wait_timeout <= 0:
        raise K3sHealthConfigError("[k3s].wait_timeout must be a finite positive number of seconds.")

    services = config.get("services", {})
    if not isinstance(services, dict):
        raise K3sHealthConfigError("[services] must be a TOML table.")
    health_services = services.get("health")
    if health_services is not None:
        if not isinstance(health_services, list) or any(
            not isinstance(service, str) or not service.strip() for service in health_services
        ):
            raise K3sHealthConfigError("[services].health must be a list of non-empty service-name strings.")
        health_services = tuple(health_services)

    return K3sHealthConfig(
        context=context.strip(),
        namespace=namespace,
        selector=selector,
        selector_key=selector_key,
        selector_value=selector_value,
        wait_timeout=wait_timeout,
        health_services=health_services,
    )


def _object_value(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_dict(obj: Any) -> Any:
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "__dict__"):
        return {key: value for key, value in vars(obj).items() if not key.startswith("_")}
    return obj


def _labels(obj: Any) -> dict[str, str]:
    labels = _object_value(_object_value(obj, "metadata"), "labels", {})
    return labels if isinstance(labels, dict) else {}


def _in_project(obj: Any, config: K3sHealthConfig) -> bool:
    return _labels(obj).get(config.selector_key) == config.selector_value


def _controller_owner(obj: Any, kind: str, uid: str) -> bool:
    metadata = _object_value(obj, "metadata")
    owners = _object_value(metadata, "owner_references", []) or []
    return any(
        _object_value(owner, "kind") == kind
        and _object_value(owner, "uid") == uid
        and _object_value(owner, "controller") is True
        for owner in owners
    )


def _service_name(deployment: Any) -> str | None:
    name = _labels(deployment).get(SERVICE_LABEL)
    return name if isinstance(name, str) and _validate_label_value(name) else None


def _service_patterns(service: str | Collection[str] | None) -> list[str]:
    if service is None:
        return []
    values = [service] if isinstance(service, str) else list(service)
    if any(not isinstance(value, str) for value in values):
        raise K3sHealthConfigError("Service selections must be strings.")
    patterns = [part.strip() for value in values for part in value.split(",")]
    if any(not pattern for pattern in patterns):
        raise K3sHealthConfigError("Service selections must not contain empty names.")
    return patterns


def select_deployments(
    deployments: list[Any],
    config: K3sHealthConfig,
    service: str | Collection[str] | None = None,
    show_all: bool = False,
) -> list[DeploymentTarget]:
    """Select scoped Deployments and resolve service names/globs deterministically."""
    by_service: dict[str, list[Any]] = {}
    for deployment in deployments:
        if not _in_project(deployment, config):
            continue
        name = _service_name(deployment)
        if not name:
            metadata_name = _object_value(_object_value(deployment, "metadata"), "name", "<unnamed>")
            raise K3sHealthConfigError(f"Scoped Deployment {metadata_name!r} has no valid {SERVICE_LABEL} label.")
        by_service.setdefault(name, []).append(deployment)

    patterns = ["*"] if show_all else _service_patterns(service) or _service_patterns(config.health_services) or ["*"]

    selected_names: set[str] = set()
    for pattern in patterns:
        matches = [name for name in by_service if fnmatch.fnmatchcase(name, pattern)]
        if not matches:
            raise K3sHealthConfigError(f"K3s service selection {pattern!r} matched no scoped Deployment.")
        selected_names.update(matches)

    for name in sorted(selected_names):
        if len(by_service[name]) != 1:
            names = sorted(
                _object_value(_object_value(deployment, "metadata"), "name", "<unnamed>")
                for deployment in by_service[name]
            )
            raise K3sHealthConfigError(f"Service {name!r} is ambiguous across Deployments: {', '.join(names)}.")

    targets = []
    for name in sorted(selected_names):
        deployment = by_service[name][0]
        metadata = _object_value(deployment, "metadata")
        deployment_name = _object_value(metadata, "name")
        uid = _object_value(metadata, "uid")
        if not isinstance(deployment_name, str) or not deployment_name or not isinstance(uid, str) or not uid:
            raise K3sHealthConfigError(f"Scoped Deployment for service {name!r} has no stable name or UID.")
        targets.append(DeploymentTarget(name=deployment_name, uid=uid, service=name))
    return targets


def _template_matches(deployment: Any, replica_set: Any) -> bool:
    deployment_template = _object_value(_object_value(deployment, "spec"), "template")
    replica_template = _object_value(_object_value(replica_set, "spec"), "template")
    if deployment_template is None or replica_template is None:
        return False

    deployment_data = _as_dict(deployment_template)
    replica_data = _as_dict(replica_template)
    if not isinstance(deployment_data, dict) or not isinstance(replica_data, dict):
        return False
    deployment_data = dict(deployment_data)
    replica_data = dict(replica_data)
    deployment_metadata = dict(deployment_data.get("metadata") or {})
    replica_metadata = dict(replica_data.get("metadata") or {})
    deployment_labels = dict(deployment_metadata.get("labels") or {})
    replica_labels = dict(replica_metadata.get("labels") or {})
    deployment_labels.pop("pod_template_hash", None)
    deployment_labels.pop("pod-template-hash", None)
    replica_labels.pop("pod_template_hash", None)
    replica_labels.pop("pod-template-hash", None)
    deployment_metadata["labels"] = deployment_labels
    replica_metadata["labels"] = replica_labels
    deployment_data["metadata"] = deployment_metadata
    replica_data["metadata"] = replica_metadata
    return deployment_data == replica_data


def _condition(deployment: Any, condition_type: str) -> Any | None:
    conditions = _object_value(_object_value(deployment, "status"), "conditions", []) or []
    return next(
        (condition for condition in conditions if _object_value(condition, "type") == condition_type),
        None,
    )


def _terminal_reason(deployment: Any) -> str | None:
    metadata = _object_value(deployment, "metadata")
    status = _object_value(deployment, "status")
    generation = _object_value(metadata, "generation", 0) or 0
    observed = _object_value(status, "observed_generation", 0) or 0
    if observed < generation:
        return None
    condition = _condition(deployment, "Progressing")
    if condition is None or str(_object_value(condition, "status", "")).lower() != "false":
        return None
    reason = _object_value(condition, "reason")
    return reason if reason in TERMINAL_DEPLOYMENT_REASONS else None


def _pod_container_details(pod: Any) -> tuple[bool, list[ContainerDetail]]:
    metadata = _object_value(pod, "metadata")
    pod_name = _object_value(metadata, "name", "<unnamed>")
    status = _object_value(pod, "status")
    spec = _object_value(pod, "spec")
    specs = _object_value(spec, "containers", []) or []
    statuses = _object_value(status, "container_statuses", []) or []
    status_by_name = {_object_value(item, "name"): item for item in statuses}
    details: list[ContainerDetail] = []
    all_ready = bool(specs)
    for container_spec in specs:
        name = _object_value(container_spec, "name", "<unnamed>")
        container_status = status_by_name.get(name)
        state = _object_value(container_status, "state")
        running = _object_value(state, "running") is not None
        ready = bool(_object_value(container_status, "ready", False))
        container_reason = _object_value(container_status, "reason") or _object_value(
            _object_value(state, "waiting"), "reason"
        )
        probe = (
            "readiness probe configured" if _object_value(container_spec, "readiness_probe") else "no readiness probe"
        )
        details.append(
            ContainerDetail(
                pod=str(pod_name),
                container=str(name),
                state="running and ready"
                if running and ready
                else "running but not ready"
                if running
                else "not running",
                probe=probe,
                reason=str(container_reason) if container_reason else None,
            )
        )
        all_ready = all_ready and running and ready
    ready_condition = any(
        _object_value(condition, "type") == "Ready" and str(_object_value(condition, "status", "")).lower() == "true"
        for condition in (_object_value(status, "conditions", []) or [])
    )
    phase = _object_value(status, "phase")
    return all_ready and ready_condition and phase == "Running", details


def evaluate_services(
    targets: list[DeploymentTarget],
    deployments: list[Any],
    replica_sets: list[Any],
    pods: list[Any],
    config: K3sHealthConfig,
) -> list[ServiceStatus]:
    """Evaluate target Deployments using current ReplicaSets and their owned Pods."""
    deployments_by_name = {
        _object_value(_object_value(deployment, "metadata"), "name"): deployment
        for deployment in deployments
        if _in_project(deployment, config)
    }
    results: list[ServiceStatus] = []
    for target in targets:
        deployment = deployments_by_name.get(target.name)
        metadata = _object_value(deployment, "metadata")
        if (
            deployment is None
            or _object_value(metadata, "uid") != target.uid
            or _object_value(metadata, "deletion_timestamp")
            or _service_name(deployment) != target.service
        ):
            raise K3sHealthError(f"Selected Deployment {target.name!r} disappeared, was replaced, or changed scope.")

        deployment_status = _object_value(deployment, "status")
        spec = _object_value(deployment, "spec")
        desired = _object_value(spec, "replicas", 1)
        desired = 1 if desired is None else int(desired)
        ready_replicas = int(_object_value(deployment_status, "ready_replicas", 0) or 0)
        observed = int(_object_value(deployment_status, "observed_generation", 0) or 0)
        generation = int(_object_value(metadata, "generation", 0) or 0)
        updated = int(_object_value(deployment_status, "updated_replicas", 0) or 0)
        reasons: list[str] = []
        if observed < generation:
            reasons.append(f"observed generation {observed} is behind generation {generation}")
        if desired <= 0:
            reasons.append("Deployment desires zero replicas")
        if updated < desired:
            reasons.append(f"{updated}/{desired} updated replicas")
        if ready_replicas < desired:
            reasons.append(f"{ready_replicas}/{desired} Deployment replicas ready")
        for condition in _object_value(deployment_status, "conditions", []) or []:
            condition_reason = _object_value(condition, "reason")
            condition_type = _object_value(condition, "type")
            if condition_reason and condition_type:
                reasons.append(f"{condition_type}: {condition_reason}")

        current_replica_sets = [
            replica_set
            for replica_set in replica_sets
            if _in_project(replica_set, config)
            and _labels(replica_set).get(SERVICE_LABEL) == target.service
            and _controller_owner(replica_set, "Deployment", target.uid)
            and _template_matches(deployment, replica_set)
        ]
        current_rs_uids = {
            _object_value(_object_value(replica_set, "metadata"), "uid") for replica_set in current_replica_sets
        }
        linked_pods = [
            pod
            for pod in pods
            if _in_project(pod, config)
            and _labels(pod).get(SERVICE_LABEL) == target.service
            and not _object_value(_object_value(pod, "metadata"), "deletion_timestamp")
            and any(_controller_owner(pod, "ReplicaSet", uid) for uid in current_rs_uids if uid)
        ]
        linked_pods.sort(key=lambda pod: _object_value(_object_value(pod, "metadata"), "name", ""))
        ready_pods = 0
        details: list[ContainerDetail] = []
        for pod in linked_pods:
            pod_ready, pod_details = _pod_container_details(pod)
            details.extend(pod_details)
            ready_pods += int(pod_ready)
        if ready_pods < desired:
            reasons.append(f"{ready_pods}/{desired} current Deployment Pods ready")

        terminal_reason = _terminal_reason(deployment)
        ready = (
            desired > 0
            and observed >= generation
            and updated >= desired
            and ready_replicas >= desired
            and ready_pods >= desired
        )
        results.append(
            ServiceStatus(
                service=target.service,
                ready=ready,
                desired_replicas=desired,
                ready_replicas=min(ready_replicas, ready_pods),
                terminal_reason=terminal_reason,
                reasons=tuple(reasons),
                containers=tuple(details),
            )
        )
    return results


def _create_kubernetes_apis(context: str) -> tuple[Any, Any, Any]:
    """Load an explicit kubeconfig context into a private, TLS-verified client."""
    try:
        from kubernetes import client, config
        from kubernetes.client import ApiClient, AppsV1Api, CoreV1Api
    except ImportError as exc:
        raise K3sHealthError("The K3s backend requires the optional 'k3s' extra (kubernetes>=37,<38).") from exc

    configuration = client.Configuration()
    try:
        config.load_kube_config(
            config_file=os.environ.get("KUBECONFIG") or str(Path.home() / ".kube" / "config"),
            context=context,
            client_configuration=configuration,
            persist_config=False,
        )
    except Exception as exc:
        raise K3sHealthError("Could not load kubeconfig for the configured K3s context.") from exc

    parsed_host = urlsplit(configuration.host or "")
    if (
        parsed_host.scheme.lower() != "https"
        or not parsed_host.hostname
        or parsed_host.username is not None
        or parsed_host.password is not None
        or parsed_host.query
        or parsed_host.fragment
        or configuration.verify_ssl is not True
    ):
        raise K3sHealthError("The configured K3s context must use an HTTPS API endpoint with TLS verification enabled.")

    # Avoid retries and shared global client configuration; every request is explicitly bounded below.
    configuration.retries = 0
    api_client = ApiClient(configuration=configuration)
    return api_client, AppsV1Api(api_client), CoreV1Api(api_client)


def _list_items(api: Any, method_name: str, namespace: str, selector: str, timeout: float) -> list[Any]:
    method = getattr(api, method_name)
    response = method(namespace, label_selector=selector, _request_timeout=timeout)
    return list(_object_value(response, "items", []) or [])


def _api_error_message(exc: Exception) -> str:
    status = _object_value(exc, "status")
    if isinstance(status, int):
        return f"Kubernetes API request failed (HTTP {status})."
    return f"Kubernetes API request failed ({type(exc).__name__})."


def _snapshot(
    apps_api: Any,
    core_api: Any,
    config: K3sHealthConfig,
    targets: list[DeploymentTarget] | None,
    deadline: float,
    service: str | Collection[str] | None,
    show_all: bool,
) -> tuple[list[DeploymentTarget], list[ServiceStatus]]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("health check deadline elapsed")
    timeout = min(API_REQUEST_TIMEOUT, remaining)
    deployments = _list_items(apps_api, "list_namespaced_deployment", config.namespace, config.selector, timeout)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("health check deadline elapsed")
    replica_sets = _list_items(
        apps_api, "list_namespaced_replica_set", config.namespace, config.selector, min(API_REQUEST_TIMEOUT, remaining)
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("health check deadline elapsed")
    pods = _list_items(
        core_api, "list_namespaced_pod", config.namespace, config.selector, min(API_REQUEST_TIMEOUT, remaining)
    )
    if time.monotonic() >= deadline:
        raise TimeoutError("health check deadline elapsed")

    if targets is None:
        targets = select_deployments(deployments, config, service=service, show_all=show_all)
    return targets, evaluate_services(targets, deployments, replica_sets, pods, config)


def _print_snapshot(statuses: list[ServiceStatus], verbose: bool, quiet: bool) -> None:
    if quiet:
        return
    for status in sorted(statuses, key=lambda item: item.service):
        state = "READY" if status.ready else "NOT READY"
        print(f"{status.service}: {state} ({status.ready_replicas}/{status.desired_replicas} replicas ready)")
        for detail in sorted(status.containers, key=lambda item: (item.pod, item.container)):
            message = f"  {detail.pod}/{detail.container}: {detail.state}; {detail.probe}"
            if verbose and detail.reason:
                message += f"; reason: {detail.reason}"
            print(message)
        if verbose:
            for reason in status.reasons:
                print(f"  reason: {reason}")
            if status.terminal_reason:
                print(f"  terminal rollout reason: {status.terminal_reason}")


def _fail(code: int, message: str) -> NoReturn:
    write_task_result("health", ok=False, result={"exit_code": code}, error=K3sHealthError(message))
    raise invoke.Exit(message=f"ERROR: {message}", code=code)


def _deadline_reached(wait: bool, timeout: float, statuses: list[ServiceStatus]) -> NoReturn:
    if not wait:
        _fail(3, "The Kubernetes API did not return a complete health snapshot within the request budget.")
    not_ready = ", ".join(status.service for status in statuses if not status.ready)
    details = f" Not ready: {not_ready}." if not_ready else ""
    _fail(2, f"Timed out waiting for K3s health after {timeout:g}s.{details}")


def run_k3s_health(
    *,
    service: str | Collection[str] | None,
    wait: bool,
    show_all: bool,
    quiet: bool,
    verbose: bool,
    config_path: Path = Path(".toml"),
) -> int:
    """Report scoped Deployment health using read-only Kubernetes API calls."""
    try:
        config = load_k3s_health_config(config_path)
    except K3sHealthConfigError as exc:
        _fail(3, str(exc))

    try:
        api_client, apps_api, core_api = _create_kubernetes_apis(config.context)
    except K3sHealthError as exc:
        _fail(3, str(exc))
    except Exception as exc:
        _fail(3, f"Could not initialize the Kubernetes API client ({type(exc).__name__}).")

    deadline = time.monotonic() + (config.wait_timeout if wait else 3 * API_REQUEST_TIMEOUT)
    targets: list[DeploymentTarget] | None = None
    last_statuses: list[ServiceStatus] = []
    try:
        while True:
            try:
                targets, statuses = _snapshot(
                    apps_api, core_api, config, targets, deadline, service=service, show_all=show_all
                )
                last_statuses = statuses
            except K3sHealthConfigError as exc:
                _fail(3, str(exc))
            except K3sHealthError as exc:
                _fail(3, str(exc))
            except TimeoutError:
                _deadline_reached(wait, config.wait_timeout, last_statuses)
            except Exception as exc:
                if wait and time.monotonic() >= deadline and _object_value(exc, "status") is None:
                    _deadline_reached(wait, config.wait_timeout, last_statuses)
                _fail(3, _api_error_message(exc))

            _print_snapshot(statuses, verbose, quiet)
            terminal = [status for status in statuses if status.terminal_reason]
            if terminal:
                failures = ", ".join(
                    f"{status.service} ({status.terminal_reason})"
                    for status in sorted(terminal, key=lambda item: item.service)
                )
                _fail(1, f"K3s Deployment rollout failed: {failures}.")
            if all(status.ready for status in statuses):
                return 0
            if not wait:
                services = ", ".join(status.service for status in statuses if not status.ready)
                _fail(1, f"K3s services are not ready: {services}.")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _deadline_reached(wait, config.wait_timeout, last_statuses)
            time.sleep(min(POLL_INTERVAL, remaining))
    finally:
        close = getattr(api_client, "close", None)
        if callable(close):
            close()
