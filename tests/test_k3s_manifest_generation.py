import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from edwh import k3s_manifest_generation as manifest
from edwh.k3s_manifest_generation import (
    KOMPOSE_CHECKSUMS,
    KOMPOSE_VERSION,
    ComposeResolution,
    Conversion,
    GenerationError,
    KomposeAdapter,
    generate_k3s,
)

CHECKSUM = KOMPOSE_CHECKSUMS["linux-amd64"]


def deployment(name, image):
    return yaml.safe_load(
        f"""
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {name}
  labels:
    io.kompose.service: {name}
spec:
  replicas: 1
  selector:
    matchLabels:
      io.kompose.service: {name}
  template:
    metadata:
      labels:
        io.kompose.service: {name}
    spec:
      containers:
        - name: {name}
          image: {image}
      restartPolicy: Always
"""
    )


class FixtureResolver:
    """Resolve the accepted fixture subset and record the staged files the adapter receives."""

    def __init__(self):
        self.calls = []

    def resolve(self, workspace, files):
        self.calls.append(tuple(files))
        services = {}

        def load(path):
            model = yaml.safe_load((workspace / path).read_bytes())
            for name, options in model.get("services", {}).items():
                services.setdefault(name, {}).update(options)
            for include in model.get("include", []):
                load(path.parent / include)

        assert not list(workspace.rglob(".env"))
        for file in files:
            load(file)
        return ComposeResolution("5.8.1", {"name": "edwh-generation", "services": services})


class FixtureConverter:
    def __init__(self):
        self.calls = []

    def convert(self, workspace, images):
        assert list(workspace.iterdir()) == []
        self.calls.append(images.copy())
        resources = [
            deployment(service.replace("_", "-").replace(".", "-").lower(), image)
            for service, image in reversed(list(images.items()))
        ]
        return Conversion(KOMPOSE_VERSION, CHECKSUM, yaml.safe_dump_all(resources))


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    write(root / "compose.yaml", "services:\n  public_api:\n    image: nginx:1.27\n")
    return root


@pytest.fixture
def adapters():
    return FixtureResolver(), FixtureConverter()


def generate(project, adapters, **options):
    resolver, converter = adapters
    return generate_k3s(project, project_id="fixture-project", resolver=resolver, converter=converter, **options)


def test_ordered_inputs_includes_profiles_identity_and_determinism(project, adapters):
    write(project / "compose.yaml", "include: [child/worker.yaml]\nservices:\n  public_api:\n    image: nginx:1.27\n")
    write(project / "child/worker.yaml", "services:\n  worker.one:\n    image: busybox:1\n    profiles: [jobs]\n")
    write(project / "override.yaml", "services:\n  public_api:\n    image: nginx:1.28\n")
    manual = write(project / "k8s/manual.yaml", "# manual\r\napiVersion: v1\nkind: ConfigMap\n")
    original = manual.read_bytes()
    options = {"compose_files": ["compose.yaml", "override.yaml"], "profiles": ["jobs"]}

    first = generate(project, adapters, **options)
    yaml_bytes, report_bytes = first.output.read_bytes(), first.report.read_bytes()
    assert first.changed and first.written
    assert first.services == ("public_api", "worker.one")
    assert first.inactive_services == ()
    assert adapters[0].calls == [(Path("compose.yaml"), Path("override.yaml"))]
    assert adapters[1].calls == [{"public_api": "nginx:1.28", "worker.one": "busybox:1"}]
    manifests = list(yaml.safe_load_all(yaml_bytes))
    for doc, service, name in zip(manifests, first.services, ("public-api", "worker-one"), strict=True):
        assert doc["metadata"]["name"] == name
        labels = doc["metadata"]["labels"]
        assert labels == {
            "app.kubernetes.io/part-of": "fixture-project",
            "app.kubernetes.io/name": service,
            "io.kompose.service": name,
        }
        assert labels == doc["spec"]["template"]["metadata"]["labels"]
        assert doc["spec"]["selector"]["matchLabels"] == {"io.kompose.service": name}
    assert b"child/worker.yaml" in report_bytes
    assert b"nginx:1.28" not in report_bytes
    assert first.payload_sha256.encode() in report_bytes

    stat = first.output.stat()
    second = generate(project, adapters, **options)
    assert not second.changed and not second.written
    assert second.output.stat().st_mtime_ns == stat.st_mtime_ns
    assert second.output.read_bytes() == yaml_bytes
    assert second.report.read_bytes() == report_bytes
    assert manual.read_bytes() == original


def test_check_with_profiles_and_existing_targets(project, adapters):
    write(
        project / "compose.yaml",
        "services:\n  public_api:\n    image: nginx:1.27\n  worker:\n    image: busybox:1\n    profiles: [jobs]\n",
    )
    preview = generate(project, adapters, check=True)
    assert preview.changed and not preview.written
    assert preview.services == ("public_api",)
    assert preview.inactive_services == ("worker",)
    assert not preview.output.parent.exists()
    assert set(project.iterdir()) == {project / "compose.yaml"}

    original = generate(project, adapters)
    assert b"Inactive services: worker" in original.report.read_bytes()
    old_yaml, old_report = original.output.read_bytes(), original.report.read_bytes()
    changed = generate(project, adapters, profiles=["jobs"], check=True)
    assert changed.changed and not changed.written
    assert original.output.read_bytes() == old_yaml
    assert original.report.read_bytes() == old_report
    updated = generate(project, adapters, profiles=["jobs"])
    assert updated.written
    assert updated.output.read_bytes() != old_yaml
    assert updated.report.read_bytes() != old_report


def test_explicit_approved_image_variable(project, adapters, monkeypatch):
    write(project / "compose.yaml", "services:\n  public_api:\n    image: nginx:${IMAGE_TAG}\n")
    write(project / ".env", "IMAGE_TAG=implicit\n")
    write(project / "review.env", "IMAGE_TAG=test-1\nPASSWORD=fixture-secret-sentinel\n")
    monkeypatch.setenv("IMAGE_TAG", "ambient")

    with pytest.raises(GenerationError, match="explicit env file"):
        generate(project, adapters)
    assert adapters[1].calls == []
    result = generate(project, adapters, env_file="review.env", non_secret_variables=["IMAGE_TAG"])
    assert b"nginx:test-1" in result.output.read_bytes()
    assert b"IMAGE_TAG" in result.report.read_bytes()
    assert b"test-1" not in result.report.read_bytes()
    assert b"fixture-secret-sentinel" not in result.output.read_bytes() + result.report.read_bytes()


@pytest.mark.parametrize(
    "entry",
    [
        "    env_file: [../fixture-secret-sentinel]\n",
        "    label_file: [../fixture-secret-sentinel]\n",
        "    environment: {PASSWORD: fixture-secret-sentinel}\n",
        "    labels: {credential: fixture-secret-sentinel}\n",
        "    secrets: [fixture-secret-sentinel]\n",
        "    configs: [fixture-secret-sentinel]\n",
        "    extends: {file: ../fixture-secret-sentinel, service: other}\n",
        "    build: ../fixture-secret-sentinel\n",
        "    depends_on: [fixture-secret-sentinel]\n",
        "    volumes: [../fixture-secret-sentinel:/test]\n",
        "    healthcheck: {test: [CMD, fixture-secret-sentinel]}\n",
        "    restart: fixture-secret-sentinel\n",
        "    ports: ['1234:1234']\n",
        "    networks: [fixture-secret-sentinel]\n",
        "secrets: {app: {file: ../fixture-secret-sentinel}}\n",
        "include: [{path: fixture-secret-sentinel.yaml}]\n",
        "include: [../fixture-secret-sentinel.yaml]\n",
        "include: ['https://fixture-secret-sentinel/compose.yaml']\n",
        "include: [compose.yaml]\n",
        "services: {fixture-secret-sentinel: {image: another}}\n",
    ],
)
def test_unsupported_source_is_blocked_before_resolution(project, adapters, entry, capsys):
    write(project / "compose.yaml", "services:\n  public_api:\n    image: nginx:1.27\n" + entry)
    with pytest.raises(GenerationError) as error:
        generate(project, adapters)
    assert "fixture-secret-sentinel" not in str(error.value)
    assert adapters[0].calls == adapters[1].calls == []
    assert set(project.iterdir()) == {project / "compose.yaml"}
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("key", ["API_TOKEN", "DB_PASS", "REDIS_PWD", "SIGNING_KEY", "SSH_KEY", "PASSPHRASE"])
def test_credential_variable_cannot_be_approved(project, adapters, key):
    write(project / "compose.yaml", "services: {public_api: {image: 'nginx:${" + key + "}'}}\n")
    write(project / "review.env", f"{key}=fixture-secret-sentinel\n")
    with pytest.raises(GenerationError, match="non-secret key") as error:
        generate(project, adapters, env_file="review.env", non_secret_variables=[key])
    assert "fixture-secret-sentinel" not in str(error.value)
    assert adapters[0].calls == adapters[1].calls == []


@pytest.mark.parametrize(
    "options",
    [
        {"compose_files": "compose.yaml"},
        {"compose_files": [123]},
        {"output": "bad\x00path.yaml"},
        {"non_secret_variables": "IMAGE_TAG"},
        {"non_secret_variables": [123]},
    ],
)
def test_invalid_public_arguments_are_rejected_before_resolution(project, adapters, options):
    with pytest.raises(GenerationError):
        generate(project, adapters, **options)
    assert adapters[0].calls == adapters[1].calls == []


@pytest.mark.parametrize("tamper", ["unknown output", "edited output", "edited report", "missing report"])
def test_manual_and_incomplete_outputs_survive(project, adapters, tamper):
    output = project / "k8s/edwh-generated.yaml"
    report = project / "k8s/edwh-generated-report.md"
    if tamper != "unknown output":
        generate(project, adapters)
    if tamper == "missing report":
        report.unlink()
    else:
        path = report if tamper == "edited report" else output
        write(path, "# manual\r\n")
    files = {path: path.read_bytes() for path in output.parent.iterdir()}
    with pytest.raises(GenerationError, match="unknown, edited or incomplete"):
        generate(project, adapters)
    assert {path: path.read_bytes() for path in output.parent.iterdir()} == files


@pytest.mark.parametrize("case", ["missing", "secret", "annotation", "env", "image", "duplicate", "configmap", "parse"])
def test_converter_output_fails_closed(project, adapters, case, monkeypatch, capsys):
    result = generate(project, adapters)
    before = result.output.read_bytes(), result.report.read_bytes()
    dirty = deployment("public-api", "nginx:1.27")
    if case == "secret":
        dirty.update(apiVersion="v1", kind="Secret", data={"credential": "fixture-secret-sentinel"})
    elif case == "annotation":
        dirty["metadata"]["annotations"] = {"credentials": "fixture-secret-sentinel"}
    elif case == "env":
        dirty["spec"]["template"]["spec"]["containers"][0]["env"] = [
            {"name": "PASSWORD", "value": "fixture-secret-sentinel"},
        ]
    elif case == "image":
        dirty["spec"]["template"]["spec"]["containers"][0]["image"] = "fixture-secret-sentinel"
    elif case == "configmap":
        dirty = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "empty"}}
    raw = yaml.safe_dump_all([] if case == "missing" else [dirty, dirty] if case == "duplicate" else [dirty])
    if case == "parse":
        raw = "[fixture-secret-sentinel"
    monkeypatch.setattr(adapters[1], "convert", lambda *_: Conversion(KOMPOSE_VERSION, CHECKSUM, raw))

    with pytest.raises(GenerationError) as error:
        generate(project, adapters)
    assert "fixture-secret-sentinel" not in str(error.value)
    assert before == (result.output.read_bytes(), result.report.read_bytes())
    assert not list(project.glob(".edwh-*"))
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("adapter", [0, 1])
def test_adapter_errors_are_redacted(project, adapters, adapter, monkeypatch):
    def fail(*_args):
        raise ValueError("fixture-secret-sentinel")

    monkeypatch.setattr(adapters[adapter], "resolve" if adapter == 0 else "convert", fail)
    with pytest.raises(GenerationError) as error:
        generate(project, adapters)
    assert "fixture-secret-sentinel" not in str(error.value)
    assert error.value.__context__ is None
    assert not (project / "k8s").exists()
    assert not list(project.glob(".edwh-*"))


@pytest.mark.parametrize("first_generation", [True, False])
@pytest.mark.parametrize("after_install", [True, False])
def test_failed_manifest_install_rolls_back_report(project, adapters, monkeypatch, first_generation, after_install):
    output = project / "k8s/edwh-generated.yaml"
    if not first_generation:
        generate(project, adapters)
    before = {path: path.read_bytes() for path in output.parent.glob("*")}
    write(project / "compose.yaml", "services:\n  public_api:\n    image: nginx:1.28\n")
    install = manifest._install

    def fail_yaml(staged, target, previous):
        if target == output and not after_install:
            raise OSError("fixture disk error")
        install(staged, target, previous)
        if target == output:
            raise OSError("fixture disk error")

    monkeypatch.setattr(manifest, "_install", fail_yaml)
    with pytest.raises(GenerationError, match="published safely"):
        generate(project, adapters)
    assert {path: path.read_bytes() for path in output.parent.glob("*")} == before


def test_publication_lock_releases_after_contention(project, adapters):
    with manifest._publication_lock(project), ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(generate, project, adapters)
        with pytest.raises(GenerationError, match="Another process is publishing"):
            future.result(timeout=5)
    assert generate(project, adapters).written


@pytest.mark.parametrize("first_generation", [True, False])
@pytest.mark.parametrize("stopped_after", ["journal", "report", "manifest"])
def test_interrupted_publication_recovers(project, adapters, monkeypatch, first_generation, stopped_after):
    output = project / "k8s/edwh-generated.yaml"
    report = output.with_name("edwh-generated-report.md")
    if not first_generation:
        generate(project, adapters)
    write(project / "compose.yaml", "services: {public_api: {image: nginx:1.28}}\n")
    install = manifest._install

    def interrupt(staged, target, previous):
        if stopped_after == "journal":
            raise SystemExit(1)
        install(staged, target, previous)
        if target == (report if stopped_after == "report" else output):
            raise SystemExit(1)

    with monkeypatch.context() as patch:
        patch.setattr(manifest, "_install", interrupt)
        with pytest.raises(SystemExit):
            generate(project, adapters)
    journal = output.with_name(".edwh-generated.yaml.edwh-publication.json")
    assert journal.is_file()
    before_check = {path: path.read_bytes() for path in output.parent.iterdir()}
    if stopped_after == "report":
        with pytest.raises(GenerationError, match="needs recovery"):
            generate(project, adapters, check=True)
    else:
        assert not generate(project, adapters, check=True).written
    assert {path: path.read_bytes() for path in output.parent.iterdir()} == before_check

    recovered = generate(project, adapters)
    assert recovered.written is (stopped_after != "manifest")
    assert b"nginx:1.28" in recovered.output.read_bytes()
    assert sorted(output.parent.iterdir()) == sorted((output, report))


def test_interrupted_publication_preserves_manual_report_edit(project, adapters, monkeypatch):
    generated = generate(project, adapters)
    write(project / "compose.yaml", "services: {public_api: {image: nginx:1.28}}\n")
    install = manifest._install

    def interrupt(staged, target, previous):
        install(staged, target, previous)
        raise SystemExit(1)

    with monkeypatch.context() as patch:
        patch.setattr(manifest, "_install", interrupt)
        with pytest.raises(SystemExit):
            generate(project, adapters)
    generated.report.write_bytes(b"# manual review\n")
    before = {path: path.read_bytes() for path in generated.output.parent.iterdir()}
    with pytest.raises(GenerationError, match="Interrupted publication could not be verified"):
        generate(project, adapters)
    assert {path: path.read_bytes() for path in generated.output.parent.iterdir()} == before


def test_manual_edit_during_conversion_is_preserved(project, adapters, monkeypatch):
    first = generate(project, adapters)
    original_report = first.report.read_bytes()
    write(project / "compose.yaml", "services: {public_api: {image: nginx:1.28}}\n")
    convert = adapters[1].convert

    def edit_while_converting(workspace, images):
        first.output.write_bytes(b"# manual edit during conversion\n")
        return convert(workspace, images)

    monkeypatch.setattr(adapters[1], "convert", edit_while_converting)
    with pytest.raises(GenerationError, match="unknown, edited or incomplete"):
        generate(project, adapters)
    assert first.output.read_bytes() == b"# manual edit during conversion\n"
    assert first.report.read_bytes() == original_report
    assert sorted(first.output.parent.iterdir()) == sorted((first.output, first.report))


def test_default_ambiguity_and_service_name_collision(project, adapters):
    second = write(project / "docker-compose.yml", "services: {}\n")
    with pytest.raises(GenerationError, match="entrypoint"):
        generate(project, adapters)
    second.unlink()
    write(project / "compose.yaml", "services: {public_api: {image: nginx}, public-api: {image: nginx}}\n")
    with pytest.raises(GenerationError, match="conflicting Kubernetes resource names"):
        generate(project, adapters)
    assert adapters[1].calls == []


def test_output_paths_and_links_cannot_escape(project, adapters):
    outside = write(project.parent / "outside" / "manual.yaml", "# outside\n")
    (project / "linked").symlink_to(outside.parent, target_is_directory=True)
    for output in (outside, "../outside/manual.yaml", "linked/manual.yaml", ".git/test.yaml"):
        with pytest.raises(GenerationError, match="project-local"):
            generate(project, adapters, output=output)
    assert outside.read_bytes() == b"# outside\n"
    assert adapters[0].calls == []


def test_kompose_pin_and_local_subprocess_arguments(project, adapters, monkeypatch):
    monkeypatch.setattr(manifest.platform, "system", lambda: "Linux")
    monkeypatch.setattr(manifest.platform, "machine", lambda: "x86_64")
    binary = write(project / "fake-kompose", "local binary fixture")
    monkeypatch.setenv("KUBECONFIG", "fixture-secret-sentinel")
    monkeypatch.setenv("DOCKER_HOST", "fixture-secret-sentinel")
    monkeypatch.setenv("UNRELATED_SECRET", "fixture-secret-sentinel")
    calls = []

    def run(args, **options):
        calls.append(args)
        env = options["env"]
        assert not {"KUBECONFIG", "DOCKER_HOST", "UNRELATED_SECRET"} & env.keys()
        assert options["cwd"].parent == project
        assert Path(args[0]).parent == options["cwd"]
        assert Path(args[0]).read_bytes() == b"local binary fixture"
        assert options["capture_output"]
        if args[1:] == ["version"]:
            return subprocess.CompletedProcess(args, 0, KOMPOSE_VERSION.encode(), b"")
        assert args[1:] == [
            "-f",
            "model.yaml",
            "convert",
            "--stdout",
            "--build",
            "none",
            "--with-kompose-annotation=false",
        ]
        assert yaml.safe_load((options["cwd"] / "model.yaml").read_bytes()) == {
            "services": {"public_api": {"image": "nginx:1.27"}},
        }
        stdout = yaml.safe_dump(deployment("public-api", "nginx:1.27")).encode()
        return subprocess.CompletedProcess(args, 0, stdout, b"")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GenerationError, match="SHA-256"):
        generate(project, (adapters[0], KomposeAdapter(binary)))
    assert calls == []
    monkeypatch.setitem(KOMPOSE_CHECKSUMS, "linux-arm64", manifest._sha(binary.read_bytes()))
    with pytest.raises(GenerationError, match="SHA-256"):
        generate(project, (adapters[0], KomposeAdapter(binary)))
    assert calls == []
    monkeypatch.setitem(KOMPOSE_CHECKSUMS, "linux-amd64", manifest._sha(binary.read_bytes()))
    assert generate(project, (adapters[0], KomposeAdapter(binary))).written
    assert len(calls) == 2


@pytest.mark.parametrize("case", ["missing", "wrong-version", "failed-conversion"])
def test_kompose_local_failures_are_redacted(project, adapters, monkeypatch, capsys, case):
    monkeypatch.setattr(manifest.platform, "system", lambda: "Linux")
    monkeypatch.setattr(manifest.platform, "machine", lambda: "x86_64")
    binary = project / "kompose"
    if case != "missing":
        write(binary, "local binary fixture")
        monkeypatch.setitem(KOMPOSE_CHECKSUMS, "linux-amd64", manifest._sha(binary.read_bytes()))

    def run(args, **_options):
        if args[1:] == ["version"]:
            stdout = b"fixture-secret-sentinel" if case == "wrong-version" else KOMPOSE_VERSION.encode()
            return subprocess.CompletedProcess(args, 0, stdout, b"")
        return subprocess.CompletedProcess(args, 1, b"fixture-secret-sentinel", b"fixture-secret-sentinel")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GenerationError, match="Kompose conversion failed") as error:
        generate(project, (adapters[0], KomposeAdapter(binary)))
    assert "fixture-secret-sentinel" not in str(error.value)
    assert not (project / "k8s").exists()
    assert not list(project.glob(".edwh-*"))
    assert capsys.readouterr() == ("", "")


def test_kompose_does_not_execute_oversized_binary(project, monkeypatch):
    binary = write(project / "kompose", "local binary fixture")
    workspace = project / "scratch"
    workspace.mkdir()
    monkeypatch.setattr(manifest, "_MAX_KOMPOSE_BYTES", 8)
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("Oversized binary was executed"))
    with pytest.raises(GenerationError, match="supported release size"):
        KomposeAdapter(binary).convert(workspace, {"public_api": "nginx:1.27"})


@pytest.mark.parametrize(
    "content",
    [
        "services: &fixture {public_api: {image: nginx}}\n",
        "services: {public_api: *missing}\n",
        "services: {public_api: !!map {image: nginx}}\n",
        "services: {public_api: {image: nginx, image: busybox}}\n",
        "services: {true: {image: nginx}}\n",
    ],
)
def test_ambiguous_yaml_is_rejected_before_resolution(project, adapters, content):
    write(project / "compose.yaml", content)
    with pytest.raises(GenerationError, match="invalid or unsupported YAML"):
        generate(project, adapters)
    assert adapters[0].calls == []


def test_compose_adapter_rejects_executable_from_relative_path(project, monkeypatch):
    monkeypatch.setenv("PATH", os.pathsep.join(("relative", str(project))))

    def which(binary, *, path):
        assert path == str(project)
        return str(Path("relative") / binary)

    monkeypatch.setattr(manifest.shutil, "which", which)
    with pytest.raises(GenerationError, match="Docker Compose is required"):
        manifest.DockerComposeResolver().resolve(project, ())


def test_compose_adapter_uses_explicit_local_config(project, adapters, monkeypatch):
    write(project / "override.yml", "services: {public_api: {image: nginx:1.28}}\n")
    monkeypatch.setenv("PATH", str(project))
    monkeypatch.setattr(manifest.shutil, "which", lambda binary, *, path: str(Path(path) / binary))
    monkeypatch.setenv("COMPOSE_FILE", "fixture-secret-sentinel")
    calls = []

    def run(args, **options):
        calls.append(args)
        env = options["env"]
        assert env["COMPOSE_DISABLE_ENV_FILE"] == "1"
        assert "COMPOSE_FILE" not in env
        if args[2:] == ["version", "--short"]:
            return subprocess.CompletedProcess(args, 0, b"5.8.1\n", b"")
        assert args[2:] == [
            "--project-name",
            "edwh-generation",
            "--profile",
            "*",
            "-f",
            "compose.yaml",
            "-f",
            "override.yml",
            "config",
            "--no-interpolate",
            "--no-env-resolution",
            "--format",
            "json",
        ]
        return subprocess.CompletedProcess(
            args,
            0,
            b'{"name":"edwh-generation","services":{"public_api":{"image":"nginx:1.28"}}}',
            b"",
        )

    monkeypatch.setattr(subprocess, "run", run)
    result = generate_k3s(
        project,
        project_id="fixture-project",
        converter=adapters[1],
        compose_files=["compose.yaml", "override.yml"],
        check=True,
    )
    assert result.services == ("public_api",)
    assert len(calls) == 2


@pytest.mark.parametrize("case", ["old version", "invalid json", "timeout"])
def test_compose_adapter_rejects_failures_without_diagnostics(project, adapters, monkeypatch, case):
    binary = write(project / "docker-compose", "fixture")
    resolver = manifest.DockerComposeResolver(standalone=binary)
    calls = []

    def run(args, **options):
        calls.append(args)
        assert not {"KUBECONFIG", "DOCKER_HOST", "COMPOSE_FILE"} & options["env"].keys()
        if args[1:] == ["version", "--short"]:
            value = b"2.23.0" if case == "old version" else b"5.8.1"
            return subprocess.CompletedProcess(args, 0, value, b"")
        if case == "timeout":
            raise subprocess.TimeoutExpired(args, 60, stderr=b"fixture-secret-sentinel")
        return subprocess.CompletedProcess(args, 0, b"fixture-secret-sentinel", b"fixture-secret-sentinel")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(GenerationError, match="Docker Compose resolution failed") as error:
        generate(project, (resolver, adapters[1]))
    assert "fixture-secret-sentinel" not in str(error.value)
    assert len(calls) == (1 if case == "old version" else 2)
    assert not (project / "k8s").exists()
