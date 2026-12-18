import json
from pathlib import Path

import invoke
import pytest

from edwh import k3s_health


def _config_file(tmp_path: Path, *, timeout: float = 0.02, health: str = "api") -> Path:
    path = tmp_path / "edwh.toml"
    path.write_text(
        f"""
[k3s]
context = "test-context"
namespace = "test-namespace"
selector = "app.kubernetes.io/part-of=demo"
wait_timeout = {timeout}

[services]
health = ["{health}"]
""",
        encoding="utf-8",
    )
    return path


def _deployment(name: str = "api", *, uid: str = "deployment-uid", desired: int = 1, terminal: str | None = None):
    labels = {"app.kubernetes.io/part-of": "demo", "app.kubernetes.io/name": name}
    condition = {
        "type": "Progressing",
        "status": "False" if terminal else "True",
        "reason": terminal or "NewReplicaSetAvailable",
    }
    return {
        "metadata": {"name": f"{name}-deployment", "uid": uid, "labels": labels, "generation": 2},
        "spec": {
            "replicas": desired,
            "template": {
                "metadata": {"labels": labels},
                "spec": {"containers": [{"name": "app", "image": "example:1"}]},
            },
        },
        "status": {
            "observed_generation": 2,
            "updated_replicas": desired,
            "ready_replicas": desired,
            "conditions": [condition],
        },
    }


def _replica_set(deployment: dict, *, uid: str = "rs-uid", current: bool = True):
    deployment_uid = deployment["metadata"]["uid"]
    labels = deployment["metadata"]["labels"]
    template = {
        "metadata": {"labels": {**labels, "pod-template-hash": "current-hash"}},
        "spec": {"containers": [{"name": "app", "image": "example:1" if current else "example:old"}]},
    }
    return {
        "metadata": {
            "name": f"{deployment['metadata']['name']}-rs",
            "uid": uid,
            "labels": labels,
            "owner_references": [{"kind": "Deployment", "uid": deployment_uid, "controller": True}],
        },
        "spec": {"template": template},
    }


def _pod(
    replica_set: dict,
    name: str = "api-pod",
    *,
    ready: bool = True,
    deleting: bool = False,
    owner_kind: str = "ReplicaSet",
):
    labels = replica_set["metadata"]["labels"]
    return {
        "metadata": {
            "name": name,
            "labels": labels,
            "deletion_timestamp": "now" if deleting else None,
            "owner_references": [{"kind": owner_kind, "uid": replica_set["metadata"]["uid"], "controller": True}],
        },
        "spec": {
            "containers": [
                {
                    "name": "app",
                    "readiness_probe": {"http_get": {"path": "/ready"}} if ready else None,
                }
            ]
        },
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "container_statuses": [
                {
                    "name": "app",
                    "ready": ready,
                    "state": {"running": {"started_at": "now"}}
                    if ready
                    else {"waiting": {"reason": "PodInitializing"}},
                }
            ],
        },
    }


class FakeAppsApi:
    def __init__(self, deployments, replica_sets):
        self.deployments = deployments
        self.replica_sets = replica_sets
        self.calls = []

    def list_namespaced_deployment(self, namespace, **kwargs):
        self.calls.append(("deployments", namespace, kwargs))
        return {"items": self.deployments}

    def list_namespaced_replica_set(self, namespace, **kwargs):
        self.calls.append(("replica_sets", namespace, kwargs))
        return {"items": self.replica_sets}


class FakeCoreApi:
    def __init__(self, pods):
        self.pods = pods
        self.calls = []

    def list_namespaced_pod(self, namespace, **kwargs):
        self.calls.append(("pods", namespace, kwargs))
        return {"items": self.pods}


class FakeApiClient:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _install_apis(monkeypatch, apps, core, client=None):
    api_client = client or FakeApiClient()
    monkeypatch.setattr(k3s_health, "_create_kubernetes_apis", lambda _context: (api_client, apps, core))
    return api_client


def test_load_config_requires_valid_k3s_scope(tmp_path):
    path = _config_file(tmp_path)
    config = k3s_health.load_k3s_health_config(path)
    assert config.context == "test-context"
    assert config.namespace == "test-namespace"
    assert config.selector_key == "app.kubernetes.io/part-of"
    assert config.wait_timeout == 0.02
    assert config.health_services == ("api",)

    path.write_text('[k3s]\ncontext="ctx"\nnamespace="Bad"\nselector="app=demo"\n', encoding="utf-8")
    with pytest.raises(k3s_health.K3sHealthConfigError, match="namespace"):
        k3s_health.load_k3s_health_config(path)


@pytest.mark.parametrize(
    "selector",
    ["app=demo,other=value", "bad key=value", "app=", "app=has space", "app/name=value/extra"],
)
def test_load_config_rejects_bad_label_selectors(tmp_path, selector):
    path = tmp_path / "edwh.toml"
    path.write_text(
        f'[k3s]\ncontext="ctx"\nnamespace="demo"\nselector="{selector}"\n',
        encoding="utf-8",
    )
    with pytest.raises(k3s_health.K3sHealthConfigError, match="selector"):
        k3s_health.load_k3s_health_config(path)


def test_load_config_rejects_nonfinite_timeout(tmp_path):
    path = tmp_path / "edwh.toml"
    path.write_text(
        '[k3s]\ncontext="ctx"\nnamespace="demo"\nselector="app=demo"\nwait_timeout=inf\n',
        encoding="utf-8",
    )
    with pytest.raises(k3s_health.K3sHealthConfigError, match="wait_timeout"):
        k3s_health.load_k3s_health_config(path)


def test_selection_supports_repeated_comma_and_glob_and_ignores_decoys(tmp_path):
    config = k3s_health.load_k3s_health_config(_config_file(tmp_path))
    deployments = [_deployment("api"), _deployment("worker"), _deployment("other")]
    deployments[-1]["metadata"]["labels"]["app.kubernetes.io/part-of"] = "elsewhere"
    selected = k3s_health.select_deployments(
        deployments,
        config,
        service=["a*,worker"],
    )
    assert [target.service for target in selected] == ["api", "worker"]
    assert [target.service for target in k3s_health.select_deployments(deployments, config)] == ["api"]
    assert [
        target.service for target in k3s_health.select_deployments(deployments, config, ["worker"], show_all=True)
    ] == [
        "api",
        "worker",
    ]


def test_selection_rejects_unmatched_and_ambiguous_names(tmp_path):
    config = k3s_health.load_k3s_health_config(_config_file(tmp_path))
    with pytest.raises(k3s_health.K3sHealthConfigError, match="matched no"):
        k3s_health.select_deployments([_deployment()], config, ["missing"])
    with pytest.raises(k3s_health.K3sHealthConfigError, match="ambiguous"):
        k3s_health.select_deployments(
            [_deployment(uid="one"), _deployment(uid="two")],
            config,
            ["api"],
        )


def test_evaluation_joins_only_current_deployment_replica_set_and_owned_pods(tmp_path):
    config = k3s_health.load_k3s_health_config(_config_file(tmp_path))
    deployment = _deployment(desired=2)
    current = _replica_set(deployment, uid="current-rs")
    stale = _replica_set(deployment, uid="stale-rs", current=False)
    pods = [
        _pod(current, "api-1"),
        _pod(current, "api-2"),
        _pod(stale, "stale-ready"),
        _pod(current, "job-owned", owner_kind="Job"),
        _pod(current, "terminating", deleting=True),
    ]
    target = k3s_health.select_deployments([deployment], config)[0]
    status = k3s_health.evaluate_services([target], [deployment], [current, stale], pods, config)[0]
    assert status.ready
    assert status.ready_replicas == 2
    assert {detail.pod for detail in status.containers} == {"api-1", "api-2"}


def test_running_without_readiness_probe_is_reported_as_ready_when_pod_is_ready(tmp_path):
    config = k3s_health.load_k3s_health_config(_config_file(tmp_path))
    deployment = _deployment()
    replica_set = _replica_set(deployment)
    pod = _pod(replica_set)
    pod["spec"]["containers"][0]["readiness_probe"] = None
    target = k3s_health.select_deployments([deployment], config)[0]
    status = k3s_health.evaluate_services([target], [deployment], [replica_set], [pod], config)[0]
    assert status.ready
    assert status.containers[0].probe == "no readiness probe"


def test_unready_pod_and_unobserved_terminal_condition_are_not_misclassified(tmp_path):
    config = k3s_health.load_k3s_health_config(_config_file(tmp_path))
    deployment = _deployment(terminal="ProgressDeadlineExceeded")
    deployment["status"]["observed_generation"] = 1
    replica_set = _replica_set(deployment)
    target = k3s_health.select_deployments([deployment], config)[0]
    status = k3s_health.evaluate_services(
        [target], [deployment], [replica_set], [_pod(replica_set, ready=False)], config
    )[0]
    assert not status.ready
    assert status.terminal_reason is None

    deployment["status"]["observed_generation"] = 2
    status = k3s_health.evaluate_services(
        [target], [deployment], [replica_set], [_pod(replica_set, ready=False)], config
    )[0]
    assert status.terminal_reason == "ProgressDeadlineExceeded"


def test_run_uses_explicit_selection_and_scoped_finite_api_requests(tmp_path, monkeypatch, capsys):
    config_path = _config_file(tmp_path, health="worker")
    api_deployment = _deployment("api")
    worker = _deployment("worker", uid="worker-uid")
    apps = FakeAppsApi([api_deployment, worker], [_replica_set(api_deployment), _replica_set(worker, uid="worker-rs")])
    core = FakeCoreApi([_pod(_replica_set(api_deployment), "api-pod")])
    api_client = _install_apis(monkeypatch, apps, core)

    assert (
        k3s_health.run_k3s_health(
            service=["a*"],
            wait=False,
            show_all=False,
            quiet=False,
            verbose=True,
            config_path=config_path,
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "api: READY" in output
    assert "worker: READY" not in output
    assert api_client.closed
    calls = apps.calls + core.calls
    assert len(calls) == 3
    for _, namespace, kwargs in calls:
        assert namespace == "test-namespace"
        assert kwargs["label_selector"] == "app.kubernetes.io/part-of=demo"
        assert 0 < kwargs["_request_timeout"] <= k3s_health.API_REQUEST_TIMEOUT


def test_snapshot_failure_writes_health_result_without_exposing_api_body(tmp_path, monkeypatch):
    result_path = tmp_path / "result.json"
    result_path.write_text('{"existing":true}\n', encoding="utf-8")
    monkeypatch.setenv("EDWH_RESULT_FILE", str(result_path))

    class ForbiddenError(Exception):
        status = 403
        body = "token=do-not-leak"

    class ForbiddenApps(FakeAppsApi):
        def list_namespaced_deployment(self, _namespace, **_kwargs):
            raise ForbiddenError("Authorization: Bearer do-not-leak")

    apps = ForbiddenApps([], [])
    core = FakeCoreApi([])
    _install_apis(monkeypatch, apps, core)
    with pytest.raises(invoke.Exit) as error:
        k3s_health.run_k3s_health(
            service=None,
            wait=False,
            show_all=False,
            quiet=True,
            verbose=False,
            config_path=_config_file(tmp_path),
        )
    assert error.value.code == 3
    diagnostic = error.value.message
    assert "HTTP 403" in diagnostic
    assert "do-not-leak" not in diagnostic
    assert json.loads(result_path.read_text(encoding="utf-8")) == {"existing": True}


def test_not_ready_snapshot_writes_expected_result(tmp_path, monkeypatch):
    result_path = tmp_path / "result.json"
    monkeypatch.setenv("EDWH_RESULT_FILE", str(result_path))
    deployment = _deployment()
    replica_set = _replica_set(deployment)
    apps = FakeAppsApi([deployment], [replica_set])
    core = FakeCoreApi([_pod(replica_set, ready=False)])
    _install_apis(monkeypatch, apps, core)

    with pytest.raises(invoke.Exit) as error:
        k3s_health.run_k3s_health(
            service=None,
            wait=False,
            show_all=False,
            quiet=True,
            verbose=False,
            config_path=_config_file(tmp_path),
        )
    assert error.value.code == 1
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    assert payload["task"] == "health"
    assert payload["ok"] is False
    assert payload["result"] == {"exit_code": 1}
    assert "api" in payload["error"]["message"]


def test_wait_deadline_and_deployment_replacement_have_distinct_codes(tmp_path, monkeypatch):
    monkeypatch.setattr(k3s_health, "POLL_INTERVAL", 0.001)
    deployment = _deployment()
    replica_set = _replica_set(deployment)
    apps = FakeAppsApi([deployment], [replica_set])
    core = FakeCoreApi([_pod(replica_set, ready=False)])
    _install_apis(monkeypatch, apps, core)
    with pytest.raises(invoke.Exit) as deadline:
        k3s_health.run_k3s_health(
            service=None,
            wait=True,
            show_all=False,
            quiet=True,
            verbose=False,
            config_path=_config_file(tmp_path, timeout=0.01),
        )
    assert deadline.value.code == 2

    class ReplacedApps(FakeAppsApi):
        def __init__(self):
            super().__init__([deployment], [replica_set])
            self.list_count = 0

        def list_namespaced_deployment(self, _namespace, **_kwargs):
            self.list_count += 1
            current = deployment if self.list_count == 1 else _deployment(uid="replacement")
            return {"items": [current]}

    replacement_apps = ReplacedApps()
    _install_apis(monkeypatch, replacement_apps, core)
    with pytest.raises(invoke.Exit) as replaced:
        k3s_health.run_k3s_health(
            service=None,
            wait=True,
            show_all=False,
            quiet=True,
            verbose=False,
            config_path=_config_file(tmp_path, timeout=0.2),
        )
    assert replaced.value.code == 3


def test_observed_terminal_rollout_exits_one(tmp_path, monkeypatch):
    deployment = _deployment(terminal="ReplicaSetCreateError")
    replica_set = _replica_set(deployment)
    _install_apis(monkeypatch, FakeAppsApi([deployment], [replica_set]), FakeCoreApi([]))
    with pytest.raises(invoke.Exit) as error:
        k3s_health.run_k3s_health(
            service=None,
            wait=True,
            show_all=False,
            quiet=True,
            verbose=False,
            config_path=_config_file(tmp_path),
        )
    assert error.value.code == 1
    assert "ReplicaSetCreateError" in error.value.message


def test_api_builder_uses_explicit_context_private_tls_configuration(monkeypatch, tmp_path):
    kubernetes = pytest.importorskip("kubernetes")
    calls = {}

    def load_kube_config(*, config_file, context, client_configuration, persist_config):
        calls.update(
            config_file=config_file,
            context=context,
            client_configuration=client_configuration,
            persist_config=persist_config,
        )
        client_configuration.host = "https://kubernetes.example.invalid"
        client_configuration.verify_ssl = True

    monkeypatch.setattr(kubernetes.config, "load_kube_config", load_kube_config)
    kubeconfig = str(tmp_path / "scoped-kubeconfig")
    monkeypatch.setenv("KUBECONFIG", kubeconfig)
    api_client, apps_api, core_api = k3s_health._create_kubernetes_apis("explicit-context")
    try:
        assert calls["config_file"] == kubeconfig
        assert calls["context"] == "explicit-context"
        assert calls["persist_config"] is False
        assert calls["client_configuration"] is api_client.configuration
        assert api_client.configuration.retries == 0
        assert apps_api.api_client is api_client
        assert core_api.api_client is api_client
    finally:
        api_client.close()


def test_api_builder_rejects_unverified_or_non_https_context(monkeypatch):
    kubernetes = pytest.importorskip("kubernetes")

    def load_kube_config(*, client_configuration, **_kwargs):
        client_configuration.host = "http://kubernetes.example.invalid"
        client_configuration.verify_ssl = False

    monkeypatch.setattr(kubernetes.config, "load_kube_config", load_kube_config)
    with pytest.raises(k3s_health.K3sHealthError, match="HTTPS"):
        k3s_health._create_kubernetes_apis("explicit-context")
