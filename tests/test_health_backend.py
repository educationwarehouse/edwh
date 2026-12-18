import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from invoke import Context

from src.edwh import tasks
from src.edwh.backend import ManifestDetectionError, detect_backend

EW = next(
    (
        str(candidate)
        for candidate in (Path(sys.executable).parent / "ew", Path(sys.executable).parent / "ew.exe")
        if candidate.is_file()
    ),
    None,
)


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep Compose-route CLI tests isolated from any host Docker daemon."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "docker-calls.txt"
    docker = bin_dir / "docker"
    docker.write_text(
        '#!/bin/sh\nprintf "called\\n" >> "$FAKE_DOCKER_CALLS"\n'
        'if [ "$1" = "inspect" ]; then printf "[]\\n"; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_DOCKER_CALLS", str(calls))
    return calls


def run_ew(project: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    assert EW is not None, "the edwh development environment must expose the ew launcher"
    environment = {key: value for key, value in os.environ.items() if not key.startswith("EDWH_")}
    environment.update(env or {})
    return subprocess.run(
        [EW, *args],
        cwd=project,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


@pytest.mark.usefixtures("fake_docker")
def test_compose_only_project_and_explicit_docker_route(tmp_path: Path):
    (tmp_path / "compose.yaml").write_text(
        "services:\n  web:\n    image: example/web\n",
        encoding="utf-8",
    )

    automatic = run_ew(tmp_path, "health", "--quiet")
    explicit = run_ew(tmp_path, "health", "-docker", "--quiet")

    assert automatic.returncode == 0
    assert explicit.returncode == 0


@pytest.mark.usefixtures("fake_docker")
def test_detects_kubernetes_resource_and_reports_missing_k3s_config(tmp_path: Path, fake_docker: Path):
    (tmp_path / "workload.yml").write_text(
        "---\n"
        "services:\n  api:\n    image: example/api\n"
        "---\n"
        "apiVersion: apps/v1\n"
        "kind: Deployment\n"
        "metadata:\n  name: api\n",
        encoding="utf-8",
    )

    assert detect_backend(tmp_path) == "k3s"
    result_file = tmp_path / "health-result.json"
    result = run_ew(
        tmp_path,
        "health",
        "--quiet",
        env={"EDWH_RESULT_FILE": str(result_file)},
    )
    assert result.returncode == 3
    assert "Could not read K3s health configuration file" in result.stderr
    assert not fake_docker.exists()
    result_json = json.loads(result_file.read_text(encoding="utf-8"))
    assert result_json["ok"] is False
    assert result_json["result"] == {"exit_code": 3}


def test_detects_nested_kubernetes_list_and_kustomization_is_not_a_resource(tmp_path: Path):
    k8s = tmp_path / "k8s" / "overlays" / "dev"
    k8s.mkdir(parents=True)
    (k8s / "kustomization.yaml").write_text(
        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
        "kind: Kustomization\n"
        "metadata:\n  name: Kustomization\n"
        "resources: []\n",
        encoding="utf-8",
    )
    assert detect_backend(tmp_path) == "docker"

    (k8s / "resources.yaml").write_text(
        "apiVersion: v1\nkind: List\nitems:\n- apiVersion: v1\n  kind: Service\n  metadata:\n    name: api\n",
        encoding="utf-8",
    )
    assert detect_backend(tmp_path) == "k3s"


def test_cyclic_kubernetes_list_alias_does_not_recurse_forever(tmp_path: Path):
    (tmp_path / "cyclic.yaml").write_text(
        "apiVersion: v1\nkind: List\nitems: &items\n- apiVersion: v1\n  kind: List\n  items: *items\n",
        encoding="utf-8",
    )

    assert detect_backend(tmp_path) == "docker"


def test_api_version_grammar_and_malformed_k8s_resource(tmp_path: Path):
    (tmp_path / "compose.yaml").write_text(
        "apiVersion: not-a-version\nkind: Deployment\nmetadata:\n  name: api\n",
        encoding="utf-8",
    )
    assert detect_backend(tmp_path) == "docker"

    for api_version in ("example.com/v2", "example.com/v2alpha1", "example.com/v2beta1"):
        (tmp_path / "grouped.yaml").write_text(
            f"apiVersion: {api_version}\nkind: Widget\nmetadata:\n  name: example\n",
            encoding="utf-8",
        )
        assert detect_backend(tmp_path) == "k3s"
        (tmp_path / "grouped.yaml").unlink()

    manifests = tmp_path / "k8s"
    manifests.mkdir()
    (manifests / "broken.yaml").write_text("apiVersion: apps/v1\nkind: Deployment\n", encoding="utf-8")
    with pytest.raises(ManifestDetectionError, match="invalid Kubernetes resource"):
        detect_backend(tmp_path)


def test_manifest_symlink_outside_project_is_ignored(tmp_path: Path):
    outside = tmp_path.with_name(f"{tmp_path.name}-outside")
    outside.mkdir()
    external_manifest = outside / "external.yaml"
    external_manifest.write_text(
        "apiVersion: v1\nkind: Service\nmetadata:\n  name: external\n",
        encoding="utf-8",
    )
    k8s = tmp_path / "k8s"
    k8s.mkdir()
    try:
        (k8s / "linked.yaml").symlink_to(external_manifest)
    except OSError as error:
        pytest.skip(f"symlink creation is unavailable: {error}")

    assert detect_backend(tmp_path) == "docker"


@pytest.mark.parametrize("link_type", ["directory", "k8s-root"])
def test_k8s_directory_symlinks_cannot_escape_project(tmp_path: Path, link_type: str):
    outside = tmp_path.with_name(f"{tmp_path.name}-outside")
    outside.mkdir()
    (outside / "external.yaml").write_text(
        "apiVersion: v1\nkind: Service\nmetadata:\n  name: external\n",
        encoding="utf-8",
    )
    try:
        if link_type == "directory":
            k8s = tmp_path / "k8s"
            k8s.mkdir()
            (k8s / "linked-dir").symlink_to(outside, target_is_directory=True)
        else:
            (tmp_path / "k8s").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlink creation is unavailable: {error}")

    assert detect_backend(tmp_path) == "docker"


@pytest.mark.usefixtures("fake_docker")
def test_malformed_k8s_yaml_is_reported_but_explicit_docker_bypasses_detection(tmp_path: Path):
    manifests = tmp_path / "k8s"
    manifests.mkdir()
    (manifests / "invalid.yaml").write_text("apiVersion: [broken\n", encoding="utf-8")

    with pytest.raises(ManifestDetectionError, match=r"invalid Kubernetes manifest .*invalid\.yaml:\d+:\d+") as error:
        detect_backend(tmp_path)
    assert "apiVersion: [broken" not in str(error.value)

    automatic = run_ew(tmp_path, "health", "--quiet")
    explicit = run_ew(tmp_path, "health", "-docker", "--quiet")
    explicit_k3s = run_ew(tmp_path, "health", "-k3s", "--quiet")
    assert automatic.returncode == 1
    assert "invalid Kubernetes manifest" in automatic.stderr
    assert explicit.returncode == 0
    assert "invalid Kubernetes manifest" not in explicit.stderr
    assert explicit_k3s.returncode == 3
    assert "Could not read K3s health configuration file" in explicit_k3s.stderr
    assert "invalid Kubernetes manifest" not in explicit_k3s.stderr


def test_exact_backend_flags_conflict_before_runtime(tmp_path: Path, fake_docker: Path):
    result = run_ew(tmp_path, "health", "-docker", "-k3s")

    assert result.returncode == 1
    assert "Choose only one health backend" in result.stderr
    assert "docker" not in result.stdout.lower()
    assert not fake_docker.exists()


def test_chained_health_contexts_keep_backend_choices_separate(tmp_path: Path, fake_docker: Path):
    (tmp_path / "workload.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n",
        encoding="utf-8",
    )

    result = run_ew(tmp_path, "health", "--quiet", "-docker", "health", "--quiet")

    assert result.returncode == 3
    assert "Could not read K3s health configuration file" in result.stderr
    assert fake_docker.exists()


def test_backend_conflict_across_chained_health_contexts_fails_before_runtime(tmp_path: Path, fake_docker: Path):
    result = run_ew(tmp_path, "health", "-docker", "health", "-k3s")

    assert result.returncode == 1
    assert "Choose only one health backend" in result.stderr
    assert not fake_docker.exists()


@pytest.mark.usefixtures("fake_docker")
def test_former_internal_marker_is_preserved_as_a_health_service_value(tmp_path: Path):
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  web:\n    image: example/web\n",
        encoding="utf-8",
    )
    (tmp_path / ".toml").write_text(
        "[services]\n"
        'services = ["web"]\n'
        "minimal = []\n"
        'include_celeries_in_minimal = "false"\n'
        'include_pgq_in_minimal = "false"\n'
        "log = []\n"
        "db = []\n"
        "health = []\n",
        encoding="utf-8",
    )
    result = run_ew(tmp_path, "health", "-docker", "--service", "--edwh-health-docker", "--quiet")

    assert result.returncode != 0
    assert "--edwh-health-docker" in result.stdout + result.stderr


@pytest.mark.usefixtures("fake_docker")
def test_backend_spelling_after_double_dash_remains_an_argument(tmp_path: Path):
    (tmp_path / "workload.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n",
        encoding="utf-8",
    )
    result = run_ew(tmp_path, "health", "--quiet", "--", "-docker")

    assert result.returncode == 1
    assert "NothingToDo" in result.stderr


@pytest.mark.usefixtures("fake_docker")
@pytest.mark.parametrize("value", ["health", "-docker"])
def test_non_health_task_values_are_not_reinterpreted_as_health_options(tmp_path: Path, value: str):
    result = run_ew(tmp_path, "sleep", value)

    assert result.returncode != 0
    assert "No idea what" not in result.stderr
    assert "requires an amount of seconds" in result.stderr


@pytest.mark.parametrize("value", ["--edwh-health-docker", "--edwh-health-k3s"])
@pytest.mark.usefixtures("fake_docker")
def test_former_internal_marker_strings_remain_literal_task_values(tmp_path: Path, value: str):
    result = run_ew(tmp_path, "sleep", value)

    assert result.returncode != 0
    assert "No idea what" not in result.stderr
    assert "requires an amount of seconds" in result.stderr


@pytest.mark.usefixtures("fake_docker")
def test_service_value_equal_to_task_name_is_not_treated_as_a_chain(tmp_path: Path):
    (tmp_path / "workload.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n",
        encoding="utf-8",
    )
    result = run_ew(tmp_path, "health", "--service", "health", "--quiet")

    assert result.returncode == 3
    assert "Could not read K3s health configuration file" in result.stderr
    assert "No idea what" not in result.stderr


def test_python_health_call_defaults_to_compose_with_kubernetes_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "workload.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tasks.TomlConfig, "load", lambda: None)
    monkeypatch.setattr(tasks, "service_names", lambda services: list(services or []))
    waited: list[tuple[tuple[str, ...], bool]] = []
    monkeypatch.setattr(
        tasks,
        "wait_until_healthy",
        lambda _ctx, services, quiet=False: waited.append((tuple(services), quiet)) or 0,
    )

    result = tasks.health(Context(), ["api"], wait=True)

    assert result == 0
    assert waited == [(("api",), False)]


def test_python_health_k3s_route_receives_health_options(monkeypatch: pytest.MonkeyPatch):
    from src.edwh import k3s_health

    calls: dict[str, object] = {}
    monkeypatch.setattr(k3s_health, "run_k3s_health", lambda **kwargs: calls.update(kwargs) or 7)

    result = tasks.health(
        Context(),
        service=["api"],
        wait=True,
        show_all=True,
        quiet=True,
        verbose=True,
        backend="k3s",
    )

    assert result == 7
    assert calls == {
        "service": ["api"],
        "wait": True,
        "show_all": True,
        "quiet": True,
        "verbose": True,
    }


@pytest.mark.parametrize("flag", ["--docker", "--k3s", "-dock", "-k3", "--backend", "-b"])
@pytest.mark.usefixtures("fake_docker")
def test_backend_flags_reject_non_exact_spellings(tmp_path: Path, flag: str):
    result = run_ew(tmp_path, "health", flag)

    assert result.returncode != 0
    assert "Could not read K3s health configuration file" not in result.stderr


@pytest.mark.usefixtures("fake_docker")
def test_backend_flags_are_not_enabled_for_other_tasks(tmp_path: Path):
    flag = "-docker"
    result = run_ew(tmp_path, "version", flag)

    assert result.returncode != 0
    assert "1.26.5" not in result.stdout


@pytest.mark.usefixtures("fake_docker")
def test_help_documents_exact_spellings_and_global_debug_is_unchanged(tmp_path: Path):
    help_result = run_ew(tmp_path, "health", "--help")
    debug_result = run_ew(tmp_path, "-d", "health", "-k3s", "--quiet")

    assert help_result.returncode == 0
    assert "`-docker`" in help_result.stdout
    assert "`-k3s`" in help_result.stdout
    assert "--edwh-health-docker" not in help_result.stdout
    assert "--edwh-health-k3s" not in help_result.stdout
    assert "--backend" not in help_result.stdout
    assert "-b" not in help_result.stdout
    assert debug_result.returncode == 3
    assert "Could not read K3s health configuration file" in debug_result.stderr
