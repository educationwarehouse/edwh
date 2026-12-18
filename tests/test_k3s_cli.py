import json
from pathlib import Path

import pytest
import yaml

from src.edwh import local_tasks
from src.edwh import tasks as edwh_tasks
from src.edwh.cli import EddieApp
from src.edwh.helpers import RESULT_FILE_ENV
from src.edwh.k3s_manifest_generation import (
    KOMPOSE_CHECKSUMS,
    KOMPOSE_VERSION,
    ComposeResolution,
    Conversion,
)


class FixtureResolver:
    def __init__(self):
        self.calls = []

    def resolve(self, workspace, files):
        self.calls.append(tuple(files))
        services = {}
        for path in files:
            services.update(yaml.safe_load((workspace / path).read_text())["services"])
        return ComposeResolution("5.8.1", {"name": "edwh-generation", "services": services})


class FixtureConverter:
    def convert(self, _workspace, images):
        documents = []
        for service, image in images.items():
            name = service.replace("_", "-").replace(".", "-").lower()
            labels = {"io.kompose.service": name}
            documents.append(
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "metadata": {"name": name, "labels": labels.copy()},
                    "spec": {
                        "replicas": 1,
                        "selector": {"matchLabels": labels.copy()},
                        "template": {
                            "metadata": {"labels": labels.copy()},
                            "spec": {
                                "containers": [{"name": name, "image": image}],
                                "restartPolicy": "Always",
                            },
                        },
                    },
                }
            )
        return Conversion(
            KOMPOSE_VERSION,
            KOMPOSE_CHECKSUMS["linux-amd64"],
            yaml.safe_dump_all(documents),
        )


def create_app() -> EddieApp:
    return EddieApp(
        "edwh",
        version="0",
        core_module=edwh_tasks,
        extra_modules=(local_tasks,),
        plugin_entrypoint=None,
        include_project=False,
        include_local=False,
    )


def run_cli(*args: str):
    return create_app().run(["edwh", "generate-k3s", *args])


def configure_adapters(monkeypatch, resolver):
    standalone_values = []
    kompose_values = []

    def make_kompose(binary):
        kompose_values.append(binary)
        return FixtureConverter()

    monkeypatch.setattr(edwh_tasks, "KomposeAdapter", make_kompose)

    def make_resolver(*, standalone=None):
        assert standalone is None or standalone == "compose-standalone"
        standalone_values.append(standalone)
        return resolver

    monkeypatch.setattr(edwh_tasks, "DockerComposeResolver", make_resolver)
    original_generate = edwh_tasks.generate_k3s_manifest
    arguments = {}

    def generate(*args, **kwargs):
        arguments.update(kwargs)
        return original_generate(*args, **kwargs)

    monkeypatch.setattr(edwh_tasks, "generate_k3s_manifest", generate)
    return arguments, standalone_values, kompose_values


def project_files(root: Path):
    (root / "compose.yaml").write_text(
        "services:\n  public_api:\n    image: nginx:${IMAGE_TAG}\n    profiles: [production, jobs]\n"
    )
    (root / "override.yaml").write_text("services:\n  worker:\n    image: busybox:1\n")
    (root / ".k3s.env").write_text("IMAGE_TAG=1.27\n")


def test_real_cli_parser_preserves_order_and_generates_service_identity(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    project_files(tmp_path)
    resolver = FixtureResolver()
    arguments, standalone_values, kompose_values = configure_adapters(monkeypatch, resolver)

    run_cli(
        "--project-id",
        "project",
        "--kompose",
        "kompose",
        "--compose-file",
        "compose.yaml",
        "--compose-file",
        "override.yaml",
        "--profile",
        "production",
        "--profile",
        "jobs",
        "--env-file",
        ".k3s.env",
        "--non-secret-variable",
        "IMAGE_TAG",
        "--non-secret-variable",
        "BASE_IMAGE",
        "--compose-binary",
        "compose-standalone",
        "--output",
        "k8s/generated.yaml",
    )

    documents = yaml.safe_load_all((tmp_path / "k8s/generated.yaml").read_text())
    names = [doc["metadata"]["name"] for doc in documents]
    assert names == ["public-api", "worker"]
    assert resolver.calls == [(Path("compose.yaml"), Path("override.yaml"))]
    assert arguments["compose_files"] == ["compose.yaml", "override.yaml"]
    assert arguments["profiles"] == ["production", "jobs"]
    assert arguments["non_secret_variables"] == ["IMAGE_TAG", "BASE_IMAGE"]
    assert arguments["env_file"] == ".k3s.env"
    assert arguments["resolver"] is resolver
    assert kompose_values == ["kompose"]
    assert standalone_values == ["compose-standalone"]
    assert capsys.readouterr().out == "K3s manifests written.\n"


def test_check_drift_exits_one_reports_changed_without_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    project_files(tmp_path)
    result_file = tmp_path / "result.json"
    monkeypatch.setenv(RESULT_FILE_ENV, str(result_file))
    configure_adapters(monkeypatch, FixtureResolver())

    with pytest.raises(SystemExit) as exit_info:
        run_cli(
            "--project-id",
            "project",
            "--kompose",
            "kompose",
            "--compose-file",
            "compose.yaml",
            "--profile",
            "production",
            "--env-file",
            ".k3s.env",
            "--non-secret-variable",
            "IMAGE_TAG",
            "--compose-binary",
            "compose-standalone",
            "--check",
        )

    assert exit_info.value.code == 1
    assert not (tmp_path / "k8s/edwh-generated.yaml").exists()
    assert not (tmp_path / "k8s/edwh-generated-report.md").exists()
    envelope = json.loads(result_file.read_text())
    assert envelope["task"] == "generate-k3s"
    assert envelope["ok"] is False
    assert envelope["error"] is None
    assert envelope["result"]["changed"] is True
    assert envelope["result"]["written"] is False
    assert envelope["result"]["services"] == ["public_api"]
    assert Path(envelope["result"]["output"]) == tmp_path / "k8s/edwh-generated.yaml"
    assert Path(envelope["result"]["report"]) == tmp_path / "k8s/edwh-generated-report.md"
    assert capsys.readouterr().out == "K3s manifest drift detected.\n"


def test_current_check_returns_success_without_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    project_files(tmp_path)
    configure_adapters(monkeypatch, FixtureResolver())
    arguments = [
        "--project-id",
        "project",
        "--kompose",
        "kompose",
        "--compose-file",
        "compose.yaml",
        "--profile",
        "production",
        "--env-file",
        ".k3s.env",
        "--non-secret-variable",
        "IMAGE_TAG",
        "--compose-binary",
        "compose-standalone",
    ]

    run_cli(*arguments)
    output = tmp_path / "k8s/edwh-generated.yaml"
    report = tmp_path / "k8s/edwh-generated-report.md"
    previous = output.read_bytes(), report.read_bytes()

    run_cli(*arguments, "--check")

    assert (output.read_bytes(), report.read_bytes()) == previous
    assert capsys.readouterr().out == "K3s manifests written.\nK3s manifests are current.\n"


def test_input_failure_exits_two_with_safe_diagnostic(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    result_file = tmp_path / "result.json"
    monkeypatch.setenv(RESULT_FILE_ENV, str(result_file))

    with pytest.raises(SystemExit) as exit_info:
        run_cli("--project-id", "project")

    assert exit_info.value.code == 2
    envelope = json.loads(result_file.read_text())
    assert envelope["ok"] is False
    assert envelope["error"]["message"] == "Both --project-id and --kompose are required."
    assert envelope["result"] == {"changed": False, "written": False}
    assert capsys.readouterr().err == "Both --project-id and --kompose are required.\n"
    assert not (tmp_path / "k8s").exists()
