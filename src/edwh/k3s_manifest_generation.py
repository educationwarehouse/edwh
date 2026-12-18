"""Generate reviewable Kubernetes Deployments from a deliberately limited Compose model."""

import base64
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Protocol

import yaml

DEFAULT_OUTPUT = Path("k8s/edwh-generated.yaml")
KOMPOSE_VERSION = "1.39.0 (f90c0f540)"
KOMPOSE_CHECKSUMS = {
    "linux-amd64": "9a233e1e654f9cfb9ab179acc7d8b3082d509f3a3d3f587e46b095c1d183e538",
    "linux-arm64": "388895871db14da25c9a4e790db94c398a31410bd8162d04acff185be144bd79",
    "darwin-amd64": "598c64dad4cb4aed04e530064daac3379bf44d7979e8d84ff591abcc04879d36",
    "darwin-arm64": "bdbb2e97ef23e4cf835dfe7278f5c61e5201b4bcfbfba51620e765cd23edb4d7",
    "windows-amd64": "663ae6648256b0f58120ed5a2b810c6739a2b068e68d813b2a7fbc82341a7730",
}
_COMPOSE_NAME = "edwh-generation"
_ENTRIES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_VARIABLE = r"[A-Za-z_][A-Za-z0-9_]*"
_REFERENCE = re.compile(r"\$\{(" + _VARIABLE + r")\}")
_CREDENTIAL = re.compile(
    r"password|passwd|passphrase|secret|token|credential|api_?key|private_?key|auth"
    r"|(?:^|_)(?:pass|pwd|key|private|cert|cookie|session|jwt|bearer|dsn|webhook)(?:_|$)",
    re.I,
)
_MAX_KOMPOSE_BYTES = 100 * 1024 * 1024
_COMPOSE_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-(?:desktop|rc)\.\d+)?")
_WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\..*)?", re.I)
_IMAGE = re.compile(
    r"(?:(?:[a-z0-9.-]+)(?::[0-9]+)?/)?"
    r"(?:[a-z0-9]+(?:[._-]+[a-z0-9]+)*/)*[a-z0-9]+(?:[._-]+[a-z0-9]+)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[a-f0-9]{64})?"
)
_KNOWN_UNSUPPORTED = {
    "build",
    "command",
    "configs",
    "depends_on",
    "deploy",
    "entrypoint",
    "env_file",
    "environment",
    "expose",
    "extends",
    "healthcheck",
    "label_file",
    "labels",
    "network_mode",
    "networks",
    "ports",
    "privileged",
    "restart",
    "secrets",
    "volumes",
}
_HEADER = re.compile(rb"# edwh-generated v1 payload=([a-f0-9]{64}) report=([a-f0-9]{64})\n")


class GenerationError(Exception):
    """A redacted, user-facing generation error."""


@dataclass(frozen=True)
class GenerationResult:
    output: Path
    report: Path
    payload_sha256: str
    services: tuple[str, ...]
    inactive_services: tuple[str, ...]
    changed: bool
    written: bool


@dataclass(frozen=True)
class ComposeResolution:
    version: str
    model: Mapping


@dataclass(frozen=True)
class Conversion:
    version: str
    sha256: str
    manifests: str


class ComposeResolver(Protocol):
    def resolve(self, workspace: Path, files: Sequence[Path]) -> ComposeResolution: ...


class ManifestConverter(Protocol):
    def convert(self, workspace: Path, images: Mapping[str, str]) -> Conversion: ...


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dump(data) -> str:
    return yaml.safe_dump(data, sort_keys=True)


def _tool_directories() -> list[Path]:
    return [
        Path(path) for path in os.get_exec_path() if Path(path).is_absolute() and Path(path).resolve() != Path.cwd()
    ]


def _supported_compose(value: str) -> bool:
    match = _COMPOSE_VERSION.fullmatch(value)
    return match is not None and tuple(map(int, match.groups())) >= (2, 24, 0)


def _run(tool: str, args: list[str], cwd: Path, *, compose: bool = False) -> str:
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    env["PATH"] = os.pathsep.join(map(str, _tool_directories()))
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
    env.update(HOME=str(cwd), USERPROFILE=str(cwd), DOCKER_CONFIG=str(cwd / ".docker"))
    if compose:
        env["COMPOSE_DISABLE_ENV_FILE"] = "1"
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )
        if result.returncode == 0:
            return result.stdout.decode("utf-8")
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass
    raise GenerationError(f"{tool} command failed. Verify the local installation and project inputs.")


@dataclass(frozen=True)
class DockerComposeResolver:
    """Resolve the vetted, isolated file set with local Compose configuration commands."""

    standalone: Path | str | None = None

    def resolve(self, workspace: Path, files: Sequence[Path]) -> ComposeResolution:
        if self.standalone is not None:
            command = [str(Path(self.standalone).resolve(strict=True))]
        else:
            directories = _tool_directories()
            search_path = os.pathsep.join(map(str, directories))
            docker = shutil.which("docker", path=search_path)
            if not docker or Path(docker).parent not in directories:
                raise GenerationError("Docker Compose is required for local configuration resolution.")
            command = [docker, "compose"]
        compose_version = _run("Docker Compose", [*command, "version", "--short"], workspace, compose=True).strip()
        if not _supported_compose(compose_version):
            raise GenerationError("Docker Compose 2.24 or newer is required for local configuration resolution.")
        command += ["--project-name", _COMPOSE_NAME, "--profile", "*"]
        for path in files:
            command.extend(["-f", str(path)])
        command += ["config", "--no-interpolate", "--no-env-resolution", "--format", "json"]
        return ComposeResolution(compose_version, json.loads(_run("Docker Compose", command, workspace, compose=True)))


@dataclass(frozen=True)
class KomposeAdapter:
    """Use a locally installed official Kompose binary. The generator never installs tools."""

    binary: Path | str

    def convert(self, workspace: Path, images: Mapping[str, str]) -> Conversion:
        installed = Path(self.binary).resolve(strict=True)
        if not installed.is_file():
            raise GenerationError("Select an official Kompose 1.39.0 binary.")
        machine = platform.machine().lower()
        architecture = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine)
        expected = KOMPOSE_CHECKSUMS.get(f"{platform.system().lower()}-{architecture}")
        # Execute the verified bytes even if the installed file is replaced during generation.
        binary = workspace / ("kompose.exe" if os.name == "nt" else "kompose")
        digest = hashlib.sha256()
        size = 0
        with installed.open("rb") as source, binary.open("xb") as target:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                size += len(block)
                if size > _MAX_KOMPOSE_BYTES:
                    raise GenerationError("The Kompose binary exceeds the supported release size.")
                digest.update(block)
                target.write(block)
        checksum = digest.hexdigest()
        if checksum != expected:
            raise GenerationError("Kompose SHA-256 mismatch. Select a verified release binary for 1.39.0.")
        binary.chmod(0o700)
        converter_version = _run("Kompose", [str(binary), "version"], workspace).strip()
        if converter_version != KOMPOSE_VERSION:
            raise GenerationError("Kompose version mismatch. Select a verified release binary for 1.39.0.")

        model = workspace / "model.yaml"
        model.write_text(
            _dump({"services": {name: {"image": image} for name, image in images.items()}}), encoding="utf-8"
        )
        args = ["-f", model.name, "convert", "--stdout", "--build", "none", "--with-kompose-annotation=false"]
        return Conversion(converter_version, checksum, _run("Kompose", [str(binary), *args], workspace))


class _StrictYamlLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None or getattr(event, "tag", None) is not None:
            raise ValueError
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        if any(not isinstance(key, str) for key in keys) or len(keys) != len(set(keys)):
            raise ValueError
        return super().construct_mapping(node, deep=deep)


def _documents(raw: str | bytes, role: str) -> list:
    try:
        return list(yaml.load_all(raw, Loader=_StrictYamlLoader))
    except (yaml.YAMLError, ValueError, RecursionError):
        pass
    raise GenerationError(f"{role} contains invalid or unsupported YAML.")


def _project_path(root: Path, value: str | Path, role: str) -> Path:
    path = Path(value)
    if ".." in path.parts or (path.anchor and not path.is_absolute()):
        raise GenerationError(f"{role} must be a regular project-local path.")
    path = root / path
    if not path.is_relative_to(root) or path == root or path.resolve() != path:
        raise GenerationError(f"{role} must be a regular project-local path without links.")
    if any(
        part.casefold() == ".git"
        or part.endswith((" ", "."))
        or re.search(r'[<>:"|?*\\\x00-\x1f]', part)
        or _WINDOWS_DEVICE.fullmatch(part)
        for part in path.relative_to(root).parts
    ):
        raise GenerationError(f"{role} must use portable, project-local path components.")
    if path.exists() and not path.is_file():
        raise GenerationError(f"{role} must be a regular project-local file.")
    return path


def _compose_path(root: Path, value: str | Path) -> Path:
    path = _project_path(root, value, "Compose input")
    if path.suffix not in {".yml", ".yaml"} or any(
        re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) is None for part in path.relative_to(root).parts
    ):
        raise GenerationError("Compose input requires a local YAML filename with portable path components.")
    return path


def _entrypoints(root: Path, files: Sequence[str | Path]) -> tuple[Path, ...]:
    if not files:
        files = [name for name in _ENTRIES if (root / name).exists() or (root / name).is_symlink()]
        if len(files) != 1:
            raise GenerationError("Select exactly one default Compose entrypoint or pass ordered Compose files.")
    paths = tuple(_compose_path(root, file).relative_to(root) for file in files)
    if len(set(paths)) != len(paths):
        raise GenerationError("A Compose entrypoint was selected more than once.")
    return paths


def _fields(model, allowed: set[str], location: str) -> dict:
    if not isinstance(model, dict):
        raise GenerationError(f"{location} requires a mapping.")
    extra = set(model) - allowed
    if extra:
        options = ", ".join(sorted(extra & _KNOWN_UNSUPPORTED)) or "unrecognized fields"
        raise GenerationError(f"{location} uses unsupported options ({options}). Review the manual Kubernetes mapping.")
    return model


def _profiles(value, location: str) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)) or any(
        not isinstance(profile, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,62}", profile) is None
        for profile in value
    ):
        raise GenerationError(f"{location} requires explicit Compose profile names.")
    return tuple(value)


class _ComposeInputs:
    def __init__(self, root: Path):
        self.root = root
        self.hashes: dict[Path, str] = {}
        self.models: dict[Path, dict] = {}
        self.images: dict[str, set[str]] = {}
        self.profiles: dict[str, set[str]] = {}

    def read(self, relative: Path, ancestors: tuple[Path, ...] = ()) -> None:
        if relative in ancestors or len(ancestors) >= 32:
            raise GenerationError("Compose includes must form a bounded, acyclic file set.")
        if relative in self.models:
            return
        source = self.root / relative
        if not source.is_file():
            raise GenerationError("A selected Compose entrypoint or include is missing.")
        raw = source.read_bytes()
        documents = _documents(raw, "Compose input")
        if len(documents) != 1:
            raise GenerationError("Compose input requires one YAML document per file.")
        model = _fields(documents[0], {"include", "services"}, "Compose input")
        services = model.get("services", {})
        if not isinstance(services, dict):
            raise GenerationError("Compose services requires a mapping.")
        for name, service in services.items():
            if not _LABEL.fullmatch(name):
                raise GenerationError("Compose service names must be valid Kubernetes label values.")
            location = f"Compose service {name}"
            options = _fields(service, {"image", "profiles"}, location)
            if "image" in options:
                image = options["image"]
                if not isinstance(image, str) or not _IMAGE.fullmatch(_REFERENCE.sub("placeholder", image)):
                    raise GenerationError(f"{location} requires a literal image or simple approved image variables.")
                if any(_CREDENTIAL.search(key) for key in _REFERENCE.findall(image)):
                    raise GenerationError(
                        "Image interpolation requires an explicit env file and approval for each non-secret key."
                    )
                self.images.setdefault(name, set()).add(image)
            profiles = _profiles(options.get("profiles", []), location)
            self.profiles.setdefault(name, set()).update(profiles)

        includes = model.get("include", [])
        if not isinstance(includes, list):
            raise GenerationError("Compose include requires a list of short, project-local YAML paths.")
        for include in includes:
            if not isinstance(include, str) or Path(include).anchor:
                raise GenerationError("Compose include requires a list of short, project-local YAML paths.")
            target = _compose_path(self.root, relative.parent / include).relative_to(self.root)
            self.read(target, (*ancestors, relative))
        self.hashes[relative] = _sha(raw)
        self.models[relative] = model

    def stage(self, workspace: Path) -> None:
        for path, model in self.models.items():
            snapshot = workspace / path
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            snapshot.write_text(_dump(model), encoding="utf-8")

    def services(self, resolved: Mapping) -> dict[str, tuple[str, tuple[str, ...]]]:
        invalid = "Docker Compose returned a model outside the verified service and default-network contract."
        default = {"default": {"name": f"{_COMPOSE_NAME}_default"}}
        if (
            set(resolved) - {"name", "services", "networks"}
            or resolved.get("name") != _COMPOSE_NAME
            or resolved.get("networks", {}) not in ({}, default)
            or not isinstance(services := resolved.get("services"), dict)
            or set(services) != set(self.profiles)
        ):
            raise GenerationError(invalid)
        verified = {}
        for name, data in services.items():
            if (
                not isinstance(data, dict)
                or set(data) - {"image", "profiles", "networks"}
                or data.get("networks", {}) not in ({}, {"default": None})
                or not isinstance(image := data.get("image"), str)
                or image not in self.images.get(name, set())
            ):
                raise GenerationError(invalid)
            profiles = _profiles(data.get("profiles", []), f"Compose service {name}")
            if not set(profiles) <= self.profiles[name]:
                raise GenerationError(invalid)
            verified[name] = image, profiles
        return verified


def _image_variables(path: Path | None, allowed: set[str], used: set[str]) -> dict[str, str]:
    if not used:
        return {}
    if path is None or not used <= allowed or any(_CREDENTIAL.search(key) for key in used):
        raise GenerationError("Image interpolation requires an explicit env file and approval for each non-secret key.")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() not in used:
            continue
        if key != key.strip() or key in values or not re.fullmatch(r"[A-Za-z0-9._:/@-]+", value):
            raise GenerationError("Approved image variables require unique, literal KEY=value assignments.")
        values[key] = value
    if set(values) != used:
        raise GenerationError("An approved image variable is missing from the explicit env file.")
    return values


def _selected_images(services, profiles: tuple[str, ...], env_path: Path | None, allowed: set[str]):
    known_profiles = {profile for _, service_profiles in services.values() for profile in service_profiles}
    if not set(profiles) <= known_profiles:
        raise GenerationError("A selected Compose profile is absent from the resolved model.")
    selected = {
        name: image
        for name, (image, service_profiles) in sorted(services.items())
        if not service_profiles or set(profiles).intersection(service_profiles)
    }
    if not selected:
        raise GenerationError("No Compose services are active for the selected profiles.")
    used = {key for image in selected.values() for key in _REFERENCE.findall(image)}
    values = _image_variables(env_path, allowed, used)
    images = {name: _REFERENCE.sub(lambda match: values[match[1]], image) for name, image in selected.items()}
    if any(not _IMAGE.fullmatch(image) for image in images.values()):
        raise GenerationError("An approved interpolation did not form a supported image reference.")
    inactive = tuple(sorted(set(services) - images.keys()))
    return images, inactive, tuple(sorted(used))


def _resource_names(images: Mapping[str, str]) -> dict[str, str]:
    names = {}
    for service in images:
        name = re.sub(r"[_.]", "-", service.lower())
        if not _DNS_LABEL.fullmatch(name) or name in names:
            raise GenerationError("Active Compose services have invalid or conflicting Kubernetes resource names.")
        names[name] = service
    return names


def _deployment(name: str, image: str) -> dict:
    labels = {"io.kompose.service": name}
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "labels": labels.copy()},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": labels.copy()},
            "template": {
                "metadata": {"labels": labels.copy()},
                "spec": {"containers": [{"name": name, "image": image}], "restartPolicy": "Always"},
            },
        },
    }


def _manifest_payload(
    conversion: Conversion, names: dict[str, str], images: Mapping[str, str], project_id: str
) -> bytes:
    expected = {name: _deployment(name, images[service]) for name, service in names.items()}
    observed = {}
    for doc in _documents(conversion.manifests, "Kompose output"):
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap":
            raise GenerationError("Kompose produced a ConfigMap. Review its source and map configuration manually.")
        # Compare canonical serializations so that booleans and numeric types cannot match equal integers.
        if not isinstance(doc, dict) or not isinstance(metadata := doc.get("metadata"), dict):
            raise GenerationError("Kompose returned an unexpected resource shape.")
        name = metadata.get("name")
        if not isinstance(name, str) or name not in expected or name in observed or _dump(doc) != _dump(expected[name]):
            raise GenerationError("Kompose returned an unexpected or duplicate resource. Review the manual mapping.")
        observed[name] = doc
    if observed.keys() != expected.keys():
        raise GenerationError("Kompose omitted an active Compose service.")

    for name, doc in observed.items():
        identity = {"app.kubernetes.io/part-of": project_id, "app.kubernetes.io/name": names[name]}
        doc["metadata"]["labels"].update(identity)
        doc["spec"]["template"]["metadata"]["labels"].update(identity)
    return yaml.safe_dump_all(
        (observed[name] for name in sorted(observed)),
        explicit_start=True,
        sort_keys=True,
    ).encode()


def _report(inputs: _ComposeInputs, entries, profiles, used, inactive, names, project_id, compose, conversion, digest):
    edwh_version = version("edwh")
    lines = [
        "# EDWH K3s generation report",
        "",
        f"- Project ID: `{project_id}`",
        f"- EDWH: `{edwh_version}`",
        f"- Docker Compose: `{compose.version}`",
        f"- Kompose: `{conversion.version}`",
        f"- Kompose SHA-256: `{conversion.sha256}`",
        f"- Payload SHA-256: `{digest}`",
        f"- Selected profiles: {', '.join(profiles) or 'none'}",
        f"- Inactive services: {', '.join(inactive) or 'none'}",
        f"- Approved image interpolation keys: {', '.join(used) or 'none'}",
        f"- Deployments: {len(names)}",
        "",
        "## Compose entrypoints (in order)",
        "",
        *(f"- `{path.as_posix()}`" for path in entries),
        "",
        "## Compose sources",
        "",
        *(f"- `{path.as_posix()}` — `{sha}`" for path, sha in sorted(inputs.hashes.items())),
        "",
        "## Service identities",
        "",
        *(f"- `{names[name]}` → Deployment/`{name}`" for name in sorted(names)),
        "",
        "## Review before deployment",
        "",
        "- Project and original Compose service labels were added to each Deployment and Pod template.",
        "- Kompose annotations were disabled. Manifest documents and mapping keys were sorted.",
        "- Compose's implicit default network has no generated equivalent. Review cluster networking and routing.",
        "- These image-only services have no generated Kubernetes Service. Map discovery and exposure manually.",
        "- Deployments use the Kubernetes Always restart policy and one replica. Review restart and scaling behavior.",
        "- Choose the target namespace in the deployment workflow.",
        "",
    ]
    return "\n".join(lines).encode()


def _file_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _verified_pair(yaml_bytes: bytes | None, report_bytes: bytes | None) -> tuple[bytes | None, bytes | None]:
    if yaml_bytes is None and report_bytes is None:
        return None, None
    if yaml_bytes is not None and report_bytes is not None and (header := _HEADER.match(yaml_bytes)):
        payload_digest, report_digest = header.groups()
        if (
            payload_digest.decode() == _sha(yaml_bytes[header.end() :])
            and report_digest.decode() == _sha(report_bytes)
            and b"- Payload SHA-256: `" + payload_digest + b"`\n" in report_bytes
        ):
            return yaml_bytes, report_bytes
    raise GenerationError(
        "Output or report has unknown, edited or incomplete generation metadata. Preserve both files."
    )


def _existing(output: Path, report: Path) -> tuple[bytes | None, bytes | None]:
    return _verified_pair(_file_bytes(output), _file_bytes(report))


@contextmanager
def _publication_lock(root: Path):
    # OS-owned locks disappear when the publishing process exits, including after a crash.
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        mutex = kernel.CreateMutexW(None, False, "Local\\EDWH-K3s-" + _sha(os.fsencode(str(root).casefold())))
        if not mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if kernel.WaitForSingleObject(mutex, 0) not in (0, 0x80):
                raise GenerationError("Another process is publishing generation output for this project.")
            try:
                yield
            finally:
                kernel.ReleaseMutex(mutex)
        finally:
            kernel.CloseHandle(mutex)
        return

    import fcntl

    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise GenerationError("Another process is publishing generation output for this project.") from None
        yield
    finally:
        os.close(directory)


def _sync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            os.fsync(descriptor)
        except OSError as error:
            if error.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
    finally:
        os.close(descriptor)


def _stage_bytes(directory: Path, data: bytes, stack: list[Path]) -> Path:
    with NamedTemporaryFile(dir=directory, prefix=".edwh-generated-", delete=False) as handle:
        path = Path(handle.name)
        stack.append(path)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def _install(staged: Path, target: Path, previous: bytes | None) -> None:
    if previous is None:
        os.link(staged, target)
    else:
        staged.replace(target)


def _journal(root: Path, output: Path) -> Path:
    return _project_path(root, output.with_name(f".{output.name}.edwh-publication.json"), "Publication journal")


def _digests(pair: tuple[bytes | None, bytes | None]) -> list[str | None]:
    return [_sha(data) if data is not None else None for data in pair]


def _clear_journal(journal: Path) -> None:
    journal.unlink()
    _sync_directory(journal.parent)


def _recover(output: Path, report: Path, journal: Path, *, check: bool = False) -> None:
    raw = _file_bytes(journal)
    if raw is None:
        return
    conflict = "Interrupted publication could not be verified. Preserve the manifest, report and publication journal."
    try:
        record = json.loads(raw)
        old, new, backup = record["before"], record["after"], record["prior_report"]
        if (
            record["format"] != 1
            or not all(isinstance(pair, list) and len(pair) == 2 for pair in (old, new))
            or any(not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in new)
            or (
                old != [None, None]
                and any(not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in old)
            )
        ):
            raise ValueError
        old_report = base64.b64decode(backup, validate=True) if backup is not None else None
        if _digests((None, old_report))[1] != old[1]:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise GenerationError(conflict) from None

    current_pair = _file_bytes(output), _file_bytes(report)
    current = _digests(current_pair)
    if current in (old, new):
        _verified_pair(*current_pair)
    elif current == [old[0], new[1]]:
        _verified_pair(current_pair[0], old_report)
        if check:
            raise GenerationError("An interrupted publication needs recovery. Run generation without --check.")
        if old_report is None:
            report.unlink()
        else:
            staged = []
            try:
                _stage_bytes(report.parent, old_report, staged).replace(report)
            finally:
                for path in staged:
                    with suppress(OSError):
                        path.unlink(missing_ok=True)
        _sync_directory(report.parent)
    else:
        raise GenerationError(conflict)
    if not check:
        _clear_journal(journal)


def _publication_state(root: Path, output: Path, report: Path, *, check: bool):
    with _publication_lock(root):
        _recover(output, report, _journal(root, output), check=check)
        return _existing(output, report)


def _publish(root: Path, output: Path, report: Path, candidate: tuple[bytes, bytes], prior) -> None:
    staged = []
    try:
        with _publication_lock(root):
            _project_path(root, output, "Manifest output")
            _project_path(root, report, "Manifest report")
            journal = _journal(root, output)
            _recover(output, report, journal)
            if _existing(output, report) != prior:
                raise GenerationError("Generation output changed during conversion. Preserve both files.")
            output.parent.mkdir(parents=True, exist_ok=True)
            _sync_directory(output.parent.parent)
            old_yaml, old_report = prior
            new_yaml = _stage_bytes(output.parent, candidate[0], staged)
            new_report = _stage_bytes(output.parent, candidate[1], staged)
            backup_yaml = _stage_bytes(output.parent, old_yaml, staged) if old_yaml is not None else None
            record = {
                "format": 1,
                "before": _digests(prior),
                "after": _digests(candidate),
                "prior_report": base64.b64encode(old_report).decode() if old_report is not None else None,
            }
            os.link(_stage_bytes(output.parent, json.dumps(record).encode(), staged), journal)
            try:
                _sync_directory(output.parent)
                _install(new_report, report, old_report)
                _sync_directory(output.parent)
                _install(new_yaml, output, old_yaml)
                _sync_directory(output.parent)
            except OSError:
                with suppress(OSError, GenerationError):
                    if (_file_bytes(output), _file_bytes(report)) == candidate:
                        if backup_yaml is None:
                            output.unlink()
                        else:
                            backup_yaml.replace(output)
                    _recover(output, report, journal)
                raise
            _clear_journal(journal)
    finally:
        for path in staged:
            with suppress(OSError):
                path.unlink(missing_ok=True)


def _resolve(resolver: ComposeResolver, workspace: Path, files: tuple[Path, ...]) -> ComposeResolution:
    try:
        result = resolver.resolve(workspace, files)
        if (
            isinstance(result, ComposeResolution)
            and isinstance(result.model, dict)
            and _supported_compose(result.version)
        ):
            return result
    except Exception:
        pass
    raise GenerationError("Docker Compose resolution failed. Verify the local installation and project inputs.")


def _convert(converter: ManifestConverter, workspace: Path, images: dict[str, str]) -> Conversion:
    try:
        result = converter.convert(workspace, images.copy())
        if (
            isinstance(result, Conversion)
            and isinstance(result.manifests, str)
            and result.version == KOMPOSE_VERSION
            and result.sha256 in KOMPOSE_CHECKSUMS.values()
        ):
            return result
    except Exception:
        pass
    raise GenerationError("Kompose conversion failed. Verify the local official 1.39.0 binary and SHA-256.")


def generate_k3s(
    project_root: Path | str,
    *,
    project_id: str,
    converter: ManifestConverter,
    compose_files: Sequence[Path | str] = (),
    profiles: Sequence[str] = (),
    env_file: Path | str | None = None,
    non_secret_variables: Sequence[str] = (),
    output: Path | str = DEFAULT_OUTPUT,
    check: bool = False,
    resolver: ComposeResolver | None = None,
) -> GenerationResult:
    """Validate, compare and optionally publish one project-local manifest/report pair.

    The caller supplies the health project label explicitly and can inject a local
    resolver and converter. An unchanged or check-only run leaves both targets untouched.
    """
    paths = (project_root, output, *(() if env_file is None else (env_file,)))
    if not isinstance(compose_files, Sequence) or isinstance(compose_files, (str, bytes)):
        raise GenerationError("Supply Compose files as an ordered sequence of project-local paths.")
    if any(not isinstance(path, (str, Path)) or "\x00" in str(path) for path in (*paths, *compose_files)):
        raise GenerationError("Supply valid local paths for the project, Compose files, env file and output.")
    if (
        not isinstance(non_secret_variables, Sequence)
        or isinstance(non_secret_variables, (str, bytes))
        or any(not isinstance(key, str) or not re.fullmatch(_VARIABLE, key) for key in non_secret_variables)
    ):
        raise GenerationError("Supply approved image variable names as a sequence of environment keys.")
    if not isinstance(check, bool):
        raise GenerationError("Check mode requires a boolean value.")
    try:
        return _generate(
            project_root,
            project_id,
            converter,
            compose_files,
            profiles,
            env_file,
            non_secret_variables,
            output,
            check,
            resolver if resolver is not None else DockerComposeResolver(),
        )
    except (OSError, UnicodeError, RuntimeError):
        pass
    raise GenerationError("A local generation file could not be read or published safely.")


def _generate(root, project_id, converter, compose_files, profiles, env_file, allowed, output, check, resolver):
    root = Path(root).resolve(strict=True)
    if not root.is_dir() or not isinstance(project_id, str) or not _LABEL.fullmatch(project_id):
        raise GenerationError("Supply a project directory and an explicit, valid health project label value.")
    output = _project_path(root, output, "Manifest output")
    if output.suffix not in {".yaml", ".yml"}:
        raise GenerationError("Manifest output requires a .yaml or .yml suffix.")
    report = _project_path(root, output.with_name(f"{output.stem}-report.md"), "Manifest report")
    prior = _publication_state(root, output, report, check=check)
    paths = _entrypoints(root, compose_files)
    profiles = tuple(sorted(set(_profiles(profiles, "Profile selection"))))
    env_path = _project_path(root, env_file, "Explicit env file") if env_file is not None else None
    if env_path is not None and not env_path.is_file():
        raise GenerationError("The explicit env file is missing.")
    inputs = _ComposeInputs(root)
    for path in paths:
        inputs.read(path)
    references = {
        key
        for service_images in inputs.images.values()
        for image in service_images
        for key in _REFERENCE.findall(image)
    }
    if references and (env_path is None or not references <= set(allowed)):
        raise GenerationError("Image interpolation requires an explicit env file and approval for each non-secret key.")

    with TemporaryDirectory(prefix=".edwh-compose-", dir=root) as directory:
        workspace = Path(directory)
        inputs.stage(workspace)
        compose = _resolve(resolver, workspace, paths)
    services = inputs.services(compose.model)
    images, inactive, used = _selected_images(services, profiles, env_path, set(allowed))
    names = _resource_names(images)

    with TemporaryDirectory(prefix=".edwh-kompose-", dir=root) as directory:
        conversion = _convert(converter, Path(directory), images)
    payload = _manifest_payload(conversion, names, images, project_id)
    digest = _sha(payload)
    report_bytes = _report(inputs, paths, profiles, used, inactive, names, project_id, compose, conversion, digest)
    header = f"# edwh-generated v1 payload={digest} report={_sha(report_bytes)}\n".encode()
    candidate = (header + payload, report_bytes)
    changed = candidate != prior
    written = changed and not check
    if written:
        _publish(root, output, report, candidate, prior)
    return GenerationResult(output, report, digest, tuple(images), inactive, changed, written)
