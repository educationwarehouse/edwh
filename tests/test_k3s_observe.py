"""Contract tests for the read-only K3s ``ps`` inventory and log sources."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from edwh import k3s_observe


NAMESPACE = "test-namespace"
PROJECT_LABEL = "app.kubernetes.io/part-of"
SERVICE_LABEL = "app.kubernetes.io/name"
PROJECT_SELECTOR = f"{PROJECT_LABEL}=demo"


def _config_file(
    tmp_path: Path,
    *,
    logs: tuple[str, ...] | None = ("api",),
    logs_key: bool = True,
) -> Path:
    path = tmp_path / "edwh.toml"
    services = "[services]\n"
    if logs_key:
        values = ", ".join(repr(value) for value in (logs or ()))
        services += f"logs = [{values}]\n"
    path.write_text(
        f'[k3s]\ncontext = "test-context"\nnamespace = "{NAMESPACE}"\nselector = "{PROJECT_SELECTOR}"\n\n{services}',
        encoding="utf-8",
    )
    return path


def _labels(service: str, **extra: str) -> dict[str, str]:
    return {PROJECT_LABEL: "demo", SERVICE_LABEL: service, **extra}


def _deployment(
    service: str = "api",
    *,
    name: str | None = None,
    uid: str | None = None,
    labels: dict[str, str] | None = None,
    namespace: str = NAMESPACE,
    deleting: bool = False,
) -> dict[str, Any]:
    return {
        "metadata": {
            "name": name or f"{service}-deployment",
            "namespace": namespace,
            "uid": uid or f"{service}-deployment-uid",
            "labels": labels if labels is not None else _labels(service),
            **({"deletionTimestamp": "2026-01-01T00:00:00Z"} if deleting else {}),
        },
        "spec": {
            "replicas": 1,
            "template": {
                "metadata": {"labels": _labels(service)},
                "spec": {
                    "containers": [
                        {"name": "main", "image": "example/main:latest"},
                        {"name": "sidecar", "image": "example/sidecar:latest"},
                    ]
                },
            },
        },
    }


def _replica_set(
    deployment: dict[str, Any],
    *,
    name: str | None = None,
    uid: str | None = None,
    owner_uid: str | None = None,
    labels: dict[str, str] | None = None,
    namespace: str = NAMESPACE,
    deleting: bool = False,
) -> dict[str, Any]:
    metadata = deployment["metadata"]
    service = metadata["labels"][SERVICE_LABEL]
    return {
        "metadata": {
            "name": name or f"{metadata['name']}-rs",
            "namespace": namespace,
            "uid": uid or f"{service}-rs-uid",
            "labels": labels if labels is not None else dict(metadata["labels"]),
            "ownerReferences": [
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "name": metadata["name"],
                    "uid": owner_uid or metadata["uid"],
                    "controller": True,
                }
            ],
            **({"deletionTimestamp": "2026-01-01T00:00:00Z"} if deleting else {}),
        },
        "spec": {"template": {"spec": {"containers": [{"name": "main"}]}}},
    }


def _pod(
    replica_set: dict[str, Any],
    name: str = "api-pod",
    *,
    uid: str | None = None,
    owner_uid: str | None = None,
    owner_name: str | None = None,
    owner_kind: str = "ReplicaSet",
    labels: dict[str, str] | None = None,
    namespace: str = NAMESPACE,
    deleting: bool = False,
    main_state: str = "running",
    main_restarts: int = 0,
    main_ready: bool = True,
    include_main_status: bool = True,
) -> dict[str, Any]:
    rs_meta = replica_set["metadata"]
    container_states = {
        "running": {"running": {"startedAt": "2026-01-01T00:00:00Z"}},
        "waiting": {"waiting": {"reason": "ContainerCreating"}},
        "terminated": {"terminated": {"exitCode": 0, "finishedAt": "2026-01-01T00:00:00Z"}},
    }
    container_statuses = [
        {
            "name": "sidecar",
            "ready": True,
            "restartCount": 2,
            "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}},
        }
    ]
    if include_main_status:
        container_statuses.insert(
            0,
            {
                "name": "main",
                "ready": main_ready,
                "restartCount": main_restarts,
                "state": container_states[main_state],
            },
        )
    pod_labels = labels if labels is not None else dict(rs_meta["labels"])
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": uid or f"{name}-uid",
            "labels": pod_labels,
            "ownerReferences": [
                {
                    "apiVersion": "apps/v1",
                    "kind": owner_kind,
                    "name": owner_name or rs_meta["name"],
                    "uid": owner_uid or rs_meta["uid"],
                    "controller": True,
                }
            ],
            **({"deletionTimestamp": "2026-01-01T00:00:00Z"} if deleting else {}),
        },
        "spec": {
            "containers": [
                {"name": "main", "image": "example/main:latest"},
                {"name": "sidecar", "image": "example/sidecar:latest"},
            ],
            "initContainers": [{"name": "init-only", "image": "example/init:latest"}],
            "ephemeralContainers": [{"name": "debug-only", "image": "example/debug:latest"}],
        },
        "status": {"containerStatuses": container_statuses},
    }


class AsyncMetadataClient:
    """A pages-aware fake which makes every metadata read visible to tests."""

    def __init__(
        self,
        *,
        deployments: list[dict[str, Any]] | None = None,
        replica_sets: list[dict[str, Any]] | None = None,
        pods: list[dict[str, Any]] | None = None,
        pages: dict[str, list[tuple[list[dict[str, Any]], str | None]]] | None = None,
        failures: dict[tuple[str, str | None], Exception] | None = None,
        pod_reads: dict[tuple[str, str], dict[str, Any] | Exception] | None = None,
    ):
        self.items = {
            "deployments": deployments or [],
            "replica_sets": replica_sets or [],
            "pods": pods or [],
        }
        self.pages = pages or {}
        self.failures = failures or {}
        self.pod_reads = pod_reads or {}
        self.calls: list[tuple[Any, ...]] = []

    async def _list(self, kind, namespace, selector, limit, continue_token):
        self.calls.append((kind, namespace, selector, limit, continue_token))
        failure_key = (kind, continue_token)
        if failure_key in self.failures:
            raise self.failures[failure_key]
        pages = self.pages.get(kind)
        if pages is not None:
            index = 0 if continue_token is None else int(continue_token)
            items, next_token = pages[index]
            return {"items": items, "metadata": {"continue": next_token or ""}}
        return {"items": self.items[kind], "metadata": {"continue": ""}}

    async def list_deployments(self, namespace, selector, limit, continue_token):
        return await self._list("deployments", namespace, selector, limit, continue_token)

    async def list_replica_sets(self, namespace, selector, limit, continue_token):
        return await self._list("replica_sets", namespace, selector, limit, continue_token)

    async def list_pods(self, namespace, selector, limit, continue_token):
        return await self._list("pods", namespace, selector, limit, continue_token)

    async def read_pod(self, namespace, name):
        self.calls.append(("read_pod", namespace, name))
        value = self.pod_reads.get((namespace, name))
        if isinstance(value, Exception):
            raise value
        if value is not None:
            return value
        return next((pod for pod in self.items["pods"] if pod["metadata"]["name"] == name), None)


def _run(awaitable):
    return asyncio.run(awaitable)


def _inventory(
    tmp_path,
    *,
    services=("api",),
    logs=("api",),
    logs_key=True,
    deployments=None,
    replica_sets=None,
    pods=None,
    client=None,
    service=None,
    logs_mode=False,
    show_all=False,
):
    config = k3s_observe.load_observe_config(_config_file(tmp_path, logs=logs, logs_key=logs_key))
    if deployments is None:
        deployments = [_deployment(item) for item in services]
    if replica_sets is None:
        rs_by_service = {d["metadata"]["labels"][SERVICE_LABEL]: _replica_set(d) for d in deployments}
        replica_sets = list(rs_by_service.values())
    if pods is None:
        pods = [
            _pod(rs, f"{rs['metadata']['name']}-pod")
            for rs in replica_sets
            if rs["metadata"]["labels"].get(PROJECT_LABEL) == "demo"
        ]
    client = client or AsyncMetadataClient(
        deployments=deployments,
        replica_sets=replica_sets,
        pods=pods,
    )
    inventory = _run(
        k3s_observe.select_inventory(
            client,
            config,
            service=service,
            logs=logs_mode,
            show_all=show_all,
        )
    )
    return config, client, inventory


def test_load_observe_config_exposes_shared_scope_and_log_group(tmp_path):
    config = k3s_observe.load_observe_config(_config_file(tmp_path, logs=("api", "worker")))

    assert config.scope.namespace == NAMESPACE
    assert config.scope.selector == PROJECT_SELECTOR
    assert config.logs_services == ("api", "worker")


def test_selection_paginates_every_collection_with_same_scope_and_no_retry(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs)
    client = AsyncMetadataClient(
        pages={
            "deployments": [([deployment], "1"), ([], None)],
            "replica_sets": [([rs], "1"), ([], None)],
            "pods": [([pod], "1"), ([], None)],
        }
    )
    config = k3s_observe.load_observe_config(_config_file(tmp_path))

    inventory = _run(k3s_observe.select_inventory(client, config))

    assert k3s_observe.ps_rows(inventory)
    assert [(call[0], call[4]) for call in client.calls] == [
        ("deployments", None),
        ("deployments", "1"),
        ("replica_sets", None),
        ("replica_sets", "1"),
        ("pods", None),
        ("pods", "1"),
    ]
    for kind, namespace, selector, limit, _token in client.calls:
        assert kind in {"deployments", "replica_sets", "pods"}
        assert namespace == NAMESPACE
        assert PROJECT_LABEL in selector and "demo" in selector
        assert limit > 0


def test_model_list_metadata_continue_is_followed(tmp_path):
    class ModelPageClient(AsyncMetadataClient):
        async def list_deployments(self, namespace, selector, limit, continue_token):
            self.calls.append(("deployments", namespace, selector, limit, continue_token))
            if continue_token is None:
                return SimpleNamespace(items=[], metadata=SimpleNamespace(_continue="next"))
            model = SimpleNamespace(metadata=SimpleNamespace(**_deployment()["metadata"]))
            return SimpleNamespace(items=[model], metadata=SimpleNamespace(_continue=None))

    _config, client, inventory = _inventory(tmp_path, client=ModelPageClient())

    assert [target.service for target in inventory.deployments] == ["api"]
    assert [call[4] for call in client.calls if call[0] == "deployments"] == [None, "next"]


def test_selection_rejects_repeated_continuation_token(tmp_path):
    client = AsyncMetadataClient(pages={"deployments": [([], "1"), ([], "1")]})
    config = k3s_observe.load_observe_config(_config_file(tmp_path))

    with pytest.raises(k3s_observe.ObserveError):
        _run(k3s_observe.select_inventory(client, config))

    assert [call[4] for call in client.calls] == [None, "1"]


@pytest.mark.parametrize("page", [{"metadata": {}}, {"items": []}, {"items": [], "metadata": "invalid"}])
def test_malformed_page_cannot_be_treated_as_an_empty_final_page(tmp_path, page):
    class MalformedPageClient(AsyncMetadataClient):
        async def list_pods(self, namespace, selector, limit, continue_token):
            self.calls.append(("pods", namespace, selector, limit, continue_token))
            return page

    client = MalformedPageClient(deployments=[_deployment()])
    config = k3s_observe.load_observe_config(_config_file(tmp_path))

    with pytest.raises(k3s_observe.ObserveError, match="list response"):
        _run(k3s_observe.select_inventory(client, config))

    assert [call[4] for call in client.calls if call[0] == "pods"] == [None]


@pytest.mark.parametrize("kind", ["deployments", "replica_sets", "pods"])
def test_page_failure_is_an_observe_error_without_retry(tmp_path, kind):
    deployment = _deployment()
    replica_set = _replica_set(deployment)
    pod = _pod(replica_set)
    first_page = {"deployments": deployment, "replica_sets": replica_set, "pods": pod}[kind]
    client = AsyncMetadataClient(
        deployments=[deployment],
        replica_sets=[replica_set],
        pods=[pod],
        pages={kind: [([first_page], "1")]},
        failures={(kind, "1"): RuntimeError("synthetic page failure")},
    )
    config = k3s_observe.load_observe_config(_config_file(tmp_path))

    with pytest.raises(k3s_observe.ObserveError, match=r"page|read|metadata|failed"):
        _run(k3s_observe.select_inventory(client, config))
    assert [call[4] for call in client.calls if call[0] == kind] == [None, "1"]


def test_selection_filters_namespace_project_and_owner_decoys_but_keeps_old_rs(tmp_path):
    deployment = _deployment()
    current = _replica_set(deployment, name="api-current", uid="current-rs")
    old = _replica_set(deployment, name="api-old", uid="old-rs")
    wrong_project_rs = _replica_set(
        deployment,
        name="other-project-rs",
        uid="other-project-rs-uid",
        labels={PROJECT_LABEL: "other", SERVICE_LABEL: "api"},
    )
    wrong_owner_rs = _replica_set(
        deployment,
        name="other-owner-rs",
        uid="other-owner-rs-uid",
        owner_uid="some-other-deployment-uid",
    )
    non_controller_rs = _replica_set(deployment, name="non-controller-rs", uid="non-controller-rs-uid")
    non_controller_rs["metadata"]["ownerReferences"][0]["controller"] = False
    non_controller_pod = _pod(current, "non-controller-pod")
    non_controller_pod["metadata"]["ownerReferences"][0]["controller"] = False
    pods = [
        _pod(current, "current-pod"),
        _pod(old, "old-pod"),
        _pod(current, "wrong-owner-pod", owner_uid="stale-rs-uid"),
        _pod(current, "wrong-name-pod", owner_name="decoy-rs"),
        _pod(current, "wrong-project-pod", labels={PROJECT_LABEL: "elsewhere", SERVICE_LABEL: "api"}),
        _pod(current, "wrong-service-pod", labels=_labels("worker")),
        _pod(current, "wrong-namespace-pod", namespace="another-namespace"),
        _pod(wrong_project_rs, "other-project-pod"),
        _pod(wrong_owner_rs, "other-owner-pod"),
        _pod(non_controller_rs, "non-controller-parent-pod"),
        non_controller_pod,
        _pod(current, "job-pod", owner_kind="Job"),
    ]
    config, _client, inventory = _inventory(
        tmp_path,
        deployments=[deployment],
        replica_sets=[current, old, wrong_project_rs, wrong_owner_rs, non_controller_rs],
        pods=pods,
    )

    rows = k3s_observe.ps_rows(inventory)

    assert {row["Pod"] for row in rows} == {"current-pod", "old-pod"}
    sources = k3s_observe.log_sources(inventory)
    assert {source.pod_name for source in sources} == {"current-pod", "old-pod"}
    assert all(source.deployment_uid == deployment["metadata"]["uid"] for source in sources)
    assert config.scope.namespace == NAMESPACE


def test_custom_mixed_case_project_label_does_not_match_case_decoy(tmp_path):
    selector_key = "TeamID"
    config_path = _config_file(tmp_path)
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            f'selector = "{PROJECT_SELECTOR}"',
            f'selector = "{selector_key}=demo"',
        ),
        encoding="utf-8",
    )
    config = k3s_observe.load_observe_config(config_path)

    deployment = _deployment(
        labels={
            selector_key: "demo",
            "team_id": "other",
            SERVICE_LABEL: "api",
        }
    )
    decoy = _deployment(
        "decoy",
        labels={"team_id": "demo", SERVICE_LABEL: "decoy"},
    )
    replica_set = _replica_set(deployment)
    pod = _pod(replica_set, "api-pod")
    client = AsyncMetadataClient(
        deployments=[deployment, decoy],
        replica_sets=[replica_set],
        pods=[pod],
    )

    inventory = _run(k3s_observe.select_inventory(client, config, service="api"))

    assert config.scope.selector == f"{selector_key}=demo"
    assert {target.name for target in inventory.deployments} == {"api-deployment"}
    assert {record.pod_name for record in inventory.pods} == {"api-pod"}
    assert all(call[2] == f"{selector_key}=demo" for call in client.calls)


def test_known_deployment_with_no_pods_has_no_ps_rows(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    _config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[])

    assert k3s_observe.ps_rows(inventory) == []
    assert k3s_observe.render_ps([], k3s_observe.parse_ps_options()) == ""


def test_service_selection_supports_repeated_comma_and_glob_terms(tmp_path):
    deployments = [_deployment("api"), _deployment("worker"), _deployment("web")]
    _config, _client, inventory = _inventory(
        tmp_path,
        services=("api", "worker", "web"),
        logs=("api",),
        deployments=deployments,
        service=["a*", "worker,web"],
    )

    assert {row["Service"] for row in k3s_observe.ps_rows(inventory)} == {"api", "worker", "web"}


@pytest.mark.parametrize(
    "selection",
    [["missing"], ["api", "missing"], ["api,missing"], ["api", "nomatch*"]],
)
def test_unknown_service_term_fails_even_when_another_term_matches(tmp_path, selection):
    config = k3s_observe.load_observe_config(_config_file(tmp_path, logs=("api",)))
    client = AsyncMetadataClient(deployments=[_deployment()], replica_sets=[], pods=[])

    with pytest.raises(k3s_observe.ObserveError, match=r"missing|nomatch|match|service"):
        _run(k3s_observe.select_inventory(client, config, service=selection))


def test_ambiguous_service_mapping_is_rejected(tmp_path):
    first = _deployment("api", name="api-a", uid="api-a-uid")
    second = _deployment("api", name="api-b", uid="api-b-uid")
    config = k3s_observe.load_observe_config(_config_file(tmp_path))
    client = AsyncMetadataClient(deployments=[first, second])

    with pytest.raises(k3s_observe.ObserveError, match="ambiguous"):
        _run(k3s_observe.select_inventory(client, config))


def test_logs_selection_uses_group_and_all_overrides_explicit_missing_service(tmp_path):
    deployments = [_deployment("api"), _deployment("worker")]
    config = k3s_observe.load_observe_config(_config_file(tmp_path, logs=("worker",)))
    client = AsyncMetadataClient(
        deployments=deployments,
        replica_sets=[_replica_set(item) for item in deployments],
        pods=[],
    )

    grouped = _run(k3s_observe.select_inventory(client, config, logs=True))
    assert {target.service for target in grouped.deployments} == {"worker"}

    all_services = _run(
        k3s_observe.select_inventory(client, config, service=["does-not-exist"], logs=True, show_all=True)
    )
    assert {target.service for target in all_services.deployments} == {"api", "worker"}


def test_ps_all_preserves_explicit_service_and_compose_group_names_are_literal(tmp_path):
    _config, _client, inventory = _inventory(tmp_path, services=("api", "all", "logs"), service=["all"], show_all=True)

    assert {target.service for target in inventory.deployments} == {"all"}
    assert {row["Service"] for row in k3s_observe.ps_rows(inventory, show_all=True)} == {"all"}


def test_absent_log_group_defaults_to_scope_but_explicit_empty_group_fails(tmp_path):
    deployments = [_deployment("api"), _deployment("worker")]
    absent_config = k3s_observe.load_observe_config(_config_file(tmp_path, logs_key=False))
    client = AsyncMetadataClient(deployments=deployments)
    selected = _run(k3s_observe.select_inventory(client, absent_config, logs=True))
    assert {target.service for target in selected.deployments} == {"api", "worker"}

    empty_config = k3s_observe.load_observe_config(_config_file(tmp_path, logs=(), logs_key=True))
    with pytest.raises(k3s_observe.ObserveError, match=r"empty|log|service"):
        _run(k3s_observe.select_inventory(client, empty_config, logs=True))

    bypassed = _run(k3s_observe.select_inventory(client, empty_config, logs=True, service="api"))
    assert {target.service for target in bypassed.deployments} == {"api"}


def test_ps_rows_project_regular_containers_and_current_container_status(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs, "api-pod", main_restarts=4, main_ready=False)
    _config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])

    rows = k3s_observe.ps_rows(inventory)

    assert [(row["Container"], row["State"]) for row in rows] == [
        ("main", "running"),
        ("sidecar", "running"),
    ]
    assert rows[0]["Ready"] is False
    assert rows[0]["Restarts"] == 4
    assert rows[0]["Command"] == "-"
    assert all(row["Container"] not in {"init-only", "debug-only"} for row in rows)


def test_ps_default_hides_nonrunning_all_includes_them_and_deleting_pods(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pods = [
        _pod(rs, "running-pod"),
        _pod(rs, "waiting-pod", main_state="waiting"),
        _pod(rs, "terminated-pod", main_state="terminated"),
        _pod(rs, "terminating-pod", deleting=True),
    ]
    _config, _client, default_inventory = _inventory(
        tmp_path,
        deployments=[deployment],
        replica_sets=[rs],
        pods=pods,
    )
    default_rows = k3s_observe.ps_rows(default_inventory)
    assert {row["Pod"] for row in default_rows if row["Container"] == "main"} == {
        "running-pod",
        "terminating-pod",
    }
    assert {row["Pod"] for row in default_rows if row["Container"] == "sidecar"} == {
        "running-pod",
        "waiting-pod",
        "terminated-pod",
        "terminating-pod",
    }

    _config, _client, all_inventory = _inventory(
        tmp_path,
        deployments=[deployment],
        replica_sets=[rs],
        pods=pods,
        show_all=True,
    )
    all_rows = k3s_observe.ps_rows(all_inventory, show_all=True)
    assert {row["Pod"] for row in all_rows} == {
        "running-pod",
        "waiting-pod",
        "terminated-pod",
        "terminating-pod",
    }
    assert {row["State"] for row in all_rows} >= {"running", "waiting", "terminated"}


def test_ps_columns_case_insensitive_order_full_command_and_quiet_locators(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs, "api-pod")
    image = "registry.example.com/project/api:long-pinned-tag"
    pod["spec"]["containers"][0]["image"] = image
    pod["spec"]["containers"][0]["command"] = ["python", "-m", "some.really.long.module"]
    pod["spec"]["containers"][0]["args"] = ["--serve"]
    _config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])
    rows = k3s_observe.ps_rows(inventory)

    options = k3s_observe.parse_ps_options(columns=["pod", "SERVICE", "container"])
    rendered = k3s_observe.render_ps(rows, options)
    header = rendered.splitlines()[0].lower()
    assert header.index("pod") < header.index("service") < header.index("container")

    full_rows = k3s_observe.ps_rows(inventory, show_all=False)
    full_options = k3s_observe.parse_ps_options(columns=["Command"], full=True)
    full_rendered = k3s_observe.render_ps(full_rows, full_options)
    assert "python -m some.really.long.module --serve" in full_rendered
    default_rendered = k3s_observe.render_ps(full_rows, k3s_observe.parse_ps_options(columns=["Command"]))
    assert "python -m some.really.long.module --serve" not in default_rendered
    assert full_rows[0]["Image"] == image
    assert image not in k3s_observe.render_ps(rows, k3s_observe.parse_ps_options(columns=["Image"]))
    assert image in k3s_observe.render_ps(rows, k3s_observe.parse_ps_options(columns=["Image"], full=True))

    quiet = k3s_observe.parse_ps_options(quiet=True)
    quiet_output = k3s_observe.render_ps(rows, quiet)
    assert quiet_output.splitlines() == ["api-pod/main", "api-pod/sidecar"]
    assert k3s_observe.render_ps([], quiet) == ""


@pytest.mark.parametrize(
    "kwargs",
    [
        {"columns": ["NotAColumn"]},
        {"columns": ["Service", "service"]},
        {"quiet": True, "columns": ["Service"]},
        {"quiet": True, "full": True},
    ],
)
def test_ps_option_validation_rejects_invalid_flags(kwargs):
    with pytest.raises(k3s_observe.PsOptionError):
        k3s_observe.parse_ps_options(**kwargs)


def test_ps_command_override_includes_both_command_and_args(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs)
    pod["spec"]["containers"][0]["command"] = ["/bin/app"]
    pod["spec"]["containers"][0]["args"] = ["--port", "80"]
    _config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])

    row = next(row for row in k3s_observe.ps_rows(inventory) if row["Container"] == "main")
    assert row["Command"] == "/bin/app --port 80"


def test_log_sources_freeze_deployment_rs_pod_and_every_regular_container(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs, "api-pod")
    _config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])

    sources = k3s_observe.log_sources(inventory)

    assert {
        (
            source.service,
            source.deployment_name,
            source.deployment_uid,
            source.replica_set_name,
            source.replica_set_uid,
            source.pod_name,
            source.pod_uid,
            source.container,
        )
        for source in sources
    } == {
        (
            "api",
            "api-deployment",
            "api-deployment-uid",
            "api-deployment-rs",
            "api-rs-uid",
            "api-pod",
            "api-pod-uid",
            container,
        )
        for container in ("main", "sidecar")
    }


def test_log_sources_reports_all_selected_containers_that_never_started(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs, "api-pod", main_state="waiting", include_main_status=True)
    # A missing containerStatus is distinct from a container that has started.
    pod["status"]["containerStatuses"] = [
        status for status in pod["status"]["containerStatuses"] if status["name"] != "sidecar"
    ]
    _config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])

    with pytest.raises(k3s_observe.ObserveError) as error:
        k3s_observe.log_sources(inventory)
    message = str(error.value)
    assert "api-pod" in message
    assert "main" in message
    assert "sidecar" in message


def test_log_sources_rejects_selected_service_without_any_pod(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    _config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[])

    with pytest.raises(k3s_observe.ObserveError, match=r"api|pod|source"):
        k3s_observe.log_sources(inventory)


def test_revalidate_source_reads_full_scoped_deployment_then_rs_then_pod(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs, "api-pod")
    config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])
    source = next(item for item in k3s_observe.log_sources(inventory) if item.container == "main")
    fresh_client = AsyncMetadataClient(
        pages={
            "deployments": [([_deployment("worker")], "1"), ([deployment], None)],
            "replica_sets": [([], "1"), ([rs], None)],
        },
        pod_reads={(NAMESPACE, "api-pod"): pod},
    )

    assert _run(k3s_observe.revalidate_source(fresh_client, config, source)) is None
    assert [call[0] for call in fresh_client.calls] == [
        "deployments",
        "deployments",
        "replica_sets",
        "replica_sets",
        "read_pod",
    ]
    assert [call[4] for call in fresh_client.calls[:-1]] == [None, "1", None, "1"]
    assert all(call[2] == PROJECT_SELECTOR for call in fresh_client.calls[:-1])
    assert fresh_client.calls[-1] == ("read_pod", NAMESPACE, "api-pod")
    assert all(call[1] == NAMESPACE for call in fresh_client.calls)


@pytest.mark.parametrize(
    "fresh",
    [
        _deployment(uid="replacement-uid"),
        _deployment(deleting=True),
    ],
)
def test_revalidate_rejects_replaced_or_deleting_deployment(tmp_path, fresh):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs)
    config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])
    source = k3s_observe.log_sources(inventory)[0]
    client = AsyncMetadataClient(deployments=[fresh], replica_sets=[rs], pods=[pod])

    with pytest.raises(k3s_observe.ObserveError, match="Deployment"):
        _run(k3s_observe.revalidate_source(client, config, source))
    assert all(call[0] != "read_pod" for call in client.calls)


@pytest.mark.parametrize(
    ("change", "diagnostic"),
    [
        (
            lambda dep: {
                **dep,
                "metadata": {**dep["metadata"], "name": "decoy-deployment"},
            },
            "Deployment",
        ),
        (
            lambda dep: {
                **dep,
                "metadata": {
                    **dep["metadata"],
                    "labels": {**dep["metadata"]["labels"], PROJECT_LABEL: "elsewhere"},
                },
            },
            "Deployment",
        ),
        (
            lambda dep: {
                **dep,
                "metadata": {**dep["metadata"], "namespace": "another-namespace"},
            },
            "Deployment",
        ),
    ],
)
def test_revalidate_checks_deployment_name_namespace_and_project_labels(tmp_path, change, diagnostic):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs)
    config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])
    source = k3s_observe.log_sources(inventory)[0]
    client = AsyncMetadataClient(
        deployments=[change(deployment)],
        replica_sets=[rs],
        pods=[pod],
    )

    with pytest.raises(k3s_observe.ObserveError, match=diagnostic):
        _run(k3s_observe.revalidate_source(client, config, source))
    assert all(call[0] != "read_pod" for call in client.calls)


@pytest.mark.parametrize(
    ("mutate_rs", "diagnostic"),
    [
        (lambda _rs: _replica_set(_deployment(), uid="replacement-rs-uid"), "ReplicaSet"),
        (lambda rs: {**rs, "metadata": {**rs["metadata"], "deletionTimestamp": "now"}}, "ReplicaSet"),
        (
            lambda rs: {
                **rs,
                "metadata": {
                    **rs["metadata"],
                    "ownerReferences": [{**rs["metadata"]["ownerReferences"][0], "uid": "another-owner"}],
                },
            },
            "ReplicaSet",
        ),
    ],
)
def test_revalidate_rejects_replaced_deleting_or_decoy_replica_set(tmp_path, mutate_rs, diagnostic):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs)
    config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])
    source = k3s_observe.log_sources(inventory)[0]
    changed = mutate_rs(rs)
    # Keep the original name when injecting a replacement, so UID—not merely
    # a missing name—must establish the frozen identity.
    changed["metadata"]["name"] = rs["metadata"]["name"]
    client = AsyncMetadataClient(deployments=[deployment], replica_sets=[changed], pods=[pod])

    with pytest.raises(k3s_observe.ObserveError, match=diagnostic):
        _run(k3s_observe.revalidate_source(client, config, source))
    assert all(call[0] != "read_pod" for call in client.calls)


@pytest.mark.parametrize(
    "change",
    [
        lambda rs: {
            **rs,
            "metadata": {**rs["metadata"], "name": "decoy-replica-set"},
        },
        lambda rs: {
            **rs,
            "metadata": {
                **rs["metadata"],
                "namespace": "another-namespace",
            },
        },
        lambda rs: {
            **rs,
            "metadata": {
                **rs["metadata"],
                "labels": {**rs["metadata"]["labels"], SERVICE_LABEL: "worker"},
            },
        },
        lambda rs: {
            **rs,
            "metadata": {
                **rs["metadata"],
                "ownerReferences": [{**rs["metadata"]["ownerReferences"][0], "name": "decoy-deployment"}],
            },
        },
    ],
)
def test_revalidate_replica_set_requires_exact_name_namespace_labels_and_owner_name(tmp_path, change):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs)
    config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])
    source = k3s_observe.log_sources(inventory)[0]
    changed = change(rs)
    client = AsyncMetadataClient(
        deployments=[deployment],
        replica_sets=[changed],
        pods=[pod],
    )

    with pytest.raises(k3s_observe.ObserveError, match=r"ReplicaSet|owner|label|namespace"):
        _run(k3s_observe.revalidate_source(client, config, source))
    assert all(call[0] != "read_pod" for call in client.calls)


@pytest.mark.parametrize(
    ("pod_change", "diagnostic"),
    [
        (lambda pod: {**pod, "metadata": {**pod["metadata"], "uid": "replacement-pod-uid"}}, "Pod"),
        (
            lambda pod: {
                **pod,
                "metadata": {
                    **pod["metadata"],
                    "ownerReferences": [{**pod["metadata"]["ownerReferences"][0], "uid": "wrong-rs-uid"}],
                },
            },
            "Pod",
        ),
        (
            lambda pod: {
                **pod,
                "metadata": {
                    **pod["metadata"],
                    "labels": {**pod["metadata"]["labels"], PROJECT_LABEL: "elsewhere"},
                },
            },
            "Pod",
        ),
        (
            lambda pod: {
                **pod,
                "metadata": {**pod["metadata"], "name": "decoy-pod"},
            },
            "Pod",
        ),
        (
            lambda pod: {
                **pod,
                "metadata": {**pod["metadata"], "namespace": "another-namespace"},
            },
            "Pod",
        ),
        (
            lambda pod: {
                **pod,
                "metadata": {
                    **pod["metadata"],
                    "ownerReferences": [{**pod["metadata"]["ownerReferences"][0], "name": "decoy-rs"}],
                },
            },
            "Pod",
        ),
        (
            lambda pod: {
                **pod,
                "spec": {
                    **pod["spec"],
                    "containers": [{"name": "renamed", "image": "example"}],
                },
            },
            "container",
        ),
    ],
)
def test_revalidate_rejects_replaced_decoy_or_ineligible_fresh_pod(tmp_path, pod_change, diagnostic):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs)
    config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])
    source = k3s_observe.log_sources(inventory)[0]
    changed = pod_change(pod)
    client = AsyncMetadataClient(
        deployments=[deployment],
        replica_sets=[rs],
        pod_reads={(NAMESPACE, "api-pod"): changed},
    )

    with pytest.raises(k3s_observe.ObserveError, match=diagnostic):
        _run(k3s_observe.revalidate_source(client, config, source))


def test_revalidate_does_not_read_log_endpoint_or_retry_failed_metadata_page(tmp_path):
    deployment = _deployment()
    rs = _replica_set(deployment)
    pod = _pod(rs)
    config, _client, inventory = _inventory(tmp_path, deployments=[deployment], replica_sets=[rs], pods=[pod])
    source = k3s_observe.log_sources(inventory)[0]
    client = AsyncMetadataClient(
        deployments=[deployment],
        failures={("replica_sets", None): RuntimeError("forbidden")},
    )

    with pytest.raises(k3s_observe.ObserveError):
        _run(k3s_observe.revalidate_source(client, config, source))
    assert [call[0] for call in client.calls] == ["deployments", "replica_sets"]
