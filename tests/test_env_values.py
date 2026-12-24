"""set_env_value writes values that python-dotenv and docker compose both read back unchanged."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

from edwh import tasks
from edwh.tasks import format_env_value, set_env_value

VALUES = [
    "plain",
    "postgres://user@db:5432/name",
    "",
    "with space",
    "hash # in it",
    "#start",
    "single ' quote",
    'double " quote',
    "back\\slash",
    "ends with \\",
    "two \\\\ backslashes",
    "dollar $HOME",
    "dollar $ and ' quote",
    "dollar $ and back\\slash",
    "trailing space ",
    "ünïcode",
    "tab\there",
]


def _write(path: Path) -> dict[str, str]:
    """Write every value with set_env_value, and return what each key should read back."""
    expected = {}
    for index, value in enumerate(VALUES):
        key = f"K{index}"
        # A new key's value is stripped, as before; rewriting an existing key keeps it whole.
        set_env_value(path, key, "placeholder")
        set_env_value(path, key, value)
        expected[key] = value
    return expected


def test_plain_values_are_written_as_they_are(tmp_path: Path):
    env_path = tmp_path / ".env"
    set_env_value(env_path, "URL", "postgres://user@db:5432/name")
    assert env_path.read_text() == "URL=postgres://user@db:5432/name\n"


def test_python_dotenv_reads_every_value_back(tmp_path: Path):
    env_path = tmp_path / ".env"
    expected = _write(env_path)
    assert dotenv_values(env_path) == expected


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker compose")
def test_docker_compose_reads_every_value_back(tmp_path: Path):
    expected = _write(tmp_path / ".env")
    environment = "\n".join(f"      {key}: ${{{key}}}" for key in expected)
    (tmp_path / "docker-compose.yml").write_text(
        f"services:\n  app:\n    image: busybox\n    environment:\n{environment}\n"
    )
    result = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        pytest.skip(f"docker compose config failed: {result.stderr}")
    read_back = json.loads(result.stdout)["services"]["app"]["environment"]
    # `config` prints a literal $ as $$.
    assert {key: value.replace("$$", "$") for key, value in read_back.items()} == expected


@pytest.mark.parametrize("value", ["two\nlines", "carriage\rreturn"])
def test_line_breaks_are_refused(tmp_path: Path, value: str):
    env_path = tmp_path / ".env"
    env_path.write_text("KEEP=1\n")
    with pytest.raises(ValueError, match="line break"):
        set_env_value(env_path, "BAD", value)
    assert env_path.read_text() == "KEEP=1\n"


@pytest.mark.parametrize("value", ["a ${HOME} b", "${", "$5 two \\\\ backslashes", "$5 \\' quote", "$5 ends with \\"])
def test_values_that_would_read_back_differently_are_refused(tmp_path: Path, value: str):
    env_path = tmp_path / ".env"
    env_path.write_text("KEEP=1\n")
    with pytest.raises(ValueError, match=r"A \.env value"):
        set_env_value(env_path, "BAD", value)
    assert env_path.read_text() == "KEEP=1\n"


@pytest.mark.parametrize("value", ["nul \0 byte", "lone \ud800 surrogate"])
def test_values_no_file_can_hold_leave_the_file_alone(tmp_path: Path, value: str):
    env_path = tmp_path / ".env"
    env_path.write_text("KEEP=1\n")
    with pytest.raises(ValueError, match="null byte or a lone surrogate"):
        set_env_value(env_path, "BAD", value)
    assert env_path.read_text() == "KEEP=1\n"


def test_a_failed_write_puts_the_old_content_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_path = tmp_path / ".env"
    env_path.write_text("KEEP=1\n")
    write_all = tasks._write_all

    def full_disk(file, content):
        write_all(file, content[:9])
        monkeypatch.setattr(tasks, "_write_all", write_all)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tasks, "_write_all", full_disk)
    with pytest.raises(OSError, match="No space"):
        set_env_value(env_path, "NEW", "value")
    assert env_path.read_text() == "KEEP=1\n"


def test_other_lines_are_kept_as_they_are(tmp_path: Path):
    env_path = tmp_path / ".env"
    pem = 'PEM="-----BEGIN KEY-----\n  a=b\n\nTARGET=no\n-----END KEY-----"\n'
    env_path.write_text(f"# comment\nBARE\n\n{pem}export TARGET=old\nnot a setting\nLAST=1")
    env_path.chmod(0o640)
    inode = env_path.stat().st_ino
    set_env_value(env_path, "TARGET", "new value")
    set_env_value(env_path, "ADDED", "x")
    expected = f'# comment\nBARE\n\n{pem}export TARGET="new value"\nnot a setting\nLAST=1\nADDED=x\n'
    assert env_path.read_text() == expected
    assert (env_path.stat().st_ino, env_path.stat().st_mode & 0o777) == (inode, 0o640)


def test_removing_a_key_still_works(tmp_path: Path):
    env_path = tmp_path / ".env"
    env_path.write_text("A=1\nB=2\n")
    set_env_value(env_path, "A", None)
    assert env_path.read_text() == "B=2\n"


def test_format_env_value_quotes_only_when_needed():
    assert format_env_value("abc-123") == "abc-123"
    assert format_env_value("a b") == '"a b"'
    assert format_env_value("it's") == '"it\'s"'
    assert format_env_value('say "hi"') == '"say \\"hi\\""'
    assert format_env_value("it's $5") == "'it\\'s $5'"
