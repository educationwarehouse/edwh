"""
This file contains re-usable helpers.
"""

import abc
import datetime as dt
import functools
import io
import itertools
import json
import os
import re
import shlex
import shutil
import sys
import typing as t
import warnings
from pathlib import Path

import click
import diceware
import invoke
import yaml
from ewok import Context
from more_itertools import flatten as _flatten

from .constants import DOCKER_COMPOSE, AnyDict

SECRET_KEY_PATTERN = re.compile(r"PASSWORD|PASSWD|SECRET|TOKEN|KEY|SALT|CREDENTIAL|PRIVATE", re.IGNORECASE)


def ew_command() -> str:
    """
    How to invoke *this* edwh in a subprocess.

    Resolved next to sys.executable, not via PATH, which may point at a different installation and
    would run another version than the one being run.
    """
    sibling = Path(sys.executable).parent / "edwh"
    if sibling.is_file():
        return shlex.quote(str(sibling))

    return f"{shlex.quote(sys.executable)} -m edwh"


def is_non_interactive() -> bool:
    """Whether edwh must use defaults instead of reading input."""
    return get_input_mode() != "interactive"


InputMode = t.Literal["interactive", "defaults", "required"]


def get_input_mode() -> InputMode:
    """Resolve the input policy, with the old flag as a defaults-mode fallback."""
    mode = os.environ.get("EDWH_INPUT_MODE")
    if mode is not None:
        allowed = t.get_args(InputMode)
        if mode not in allowed:
            raise ValueError(f"EDWH_INPUT_MODE must be one of: {', '.join(allowed)}")
        return t.cast(InputMode, mode)
    if os.environ.get("EDWH_NON_INTERACTIVE", "0") == "1":
        return "defaults"
    return "interactive"


def unattended_input_mode() -> InputMode:
    """The mode for a run without a user: keep reporting missing input if requested, else use defaults."""
    return "required" if get_input_mode() == "required" else "defaults"


def looks_secret(key: str) -> bool:
    """Guess from a setting's name whether its value should be masked."""
    return bool(SECRET_KEY_PATTERN.search(key))


def missing_required_input(key: str, prompt: str, secret: bool = False, env_path: Path | None = None) -> t.NoReturn:
    """Report an input request that a non-interactive caller can fulfill."""
    payload = {"status": "missing_input", "key": key, "secret": secret, "prompt": prompt}
    if env_path is not None:
        payload["env_path"] = str(env_path.resolve())
    print(json.dumps(payload), file=sys.stderr)
    raise SystemExit(78)


RESULT_FILE_ENV = "EDWH_RESULT_FILE"
MAX_RESULT_MESSAGE = 2000


class TaskAborted(SystemExit):
    """
    A task stopped for a reason the caller has to resolve, instead of working around it.

    Subclasses `SystemExit` (code 1), so the CLI behaves as before;
    callers such as the MCP plugin read `error_type`, `message` and `hint` from the result file.
    """

    error_type: t.ClassVar[str] = "failed"

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(1)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        return f"{self.message} {self.hint}" if self.hint else self.message


class SudoRequired(TaskAborted):
    """Sudo is needed but no password is available and nobody can be prompted."""

    error_type = "sudo_required"


class VirtualenvRequired(TaskAborted):
    """The project has a virtualenv, but edwh is not running from it."""

    error_type = "virtualenv_required"


def _json_fallback(value: t.Any) -> t.Any:
    """Serialize invoke's config proxies (task results end up in `ctx.result`) as dicts, anything else as text."""
    if isinstance(value, invoke.config.DataProxy):
        return dict(value)
    return str(value)


def write_task_result(
    task: str | None,
    ok: bool,
    result: t.Any = None,
    error: TaskAborted | BaseException | None = None,
) -> bool:
    """
    Write the outcome of a task to `$EDWH_RESULT_FILE` as one JSON object, for non-human callers.

    Only the first write wins (an existing non-empty file is left alone),
    so a task that reports its own result is not overwritten by the generic fallback in the CLI.
    Returns whether something was written.
    """
    path = os.environ.get(RESULT_FILE_ENV)
    if not path:
        return False

    result_file = Path(path)
    if result_file.is_file() and result_file.stat().st_size:
        return False

    error_payload: dict[str, str | None] | None = None
    if isinstance(error, TaskAborted):
        error_payload = {"type": error.error_type, "message": error.message, "hint": error.hint}
    elif error is not None:
        message = str(error) or type(error).__name__
        if len(message) > MAX_RESULT_MESSAGE:
            message = message[:MAX_RESULT_MESSAGE] + " [truncated]"
        error_payload = {"type": "failed", "message": message, "hint": None}

    payload = {"task": task, "ok": ok, "result": result, "error": error_payload}
    result_file.write_text(json.dumps(payload, default=_json_fallback) + "\n")
    return True


def has_controlling_terminal() -> bool:
    """Whether this process can open its controlling terminal."""
    try:
        terminal = os.open(os.ctermid(), os.O_RDONLY)
    except OSError:
        return False
    else:
        os.close(terminal)
        return True


class NonInteractiveInput(io.TextIOBase):
    """An input stream that supplies an empty answer to every prompt."""

    def isatty(self) -> bool:
        return False

    def read(self, _size: int | None = -1, /) -> str:
        return ""

    def readline(self, _size: int = -1) -> str:
        return "\n"


def use_non_interactive_input() -> None:
    """Make Python input calls receive an empty answer."""
    sys.stdin = NonInteractiveInput()


def plural(count: int, word: str, plural_form: str | None = None) -> str:
    """`plural(1, "file")` -> "1 file", `plural(3, "file")` -> "3 files"."""
    return f"{count} {word if count == 1 else plural_form or word + 's'}"


def confirm(prompt: str, default: bool = False, allowed: set[str] | None = None, strict: bool = False) -> bool:
    """
    Prompt a user to confirm a (dangerous) action.
    By default, entering nothing (only enter) will result in False, unless 'default' is set to True.
    """
    if is_non_interactive():
        if strict:
            if get_input_mode() == "required":
                missing_required_input("CONFIRMATION", prompt)
            raise RuntimeError(f"Prevented strict `confirm({prompt})` in --non-interactive mode")
        else:
            return default

    allowed = allowed or {"y", "t", "1"}
    if default:
        allowed.add(" ")

    print(prompt, end="", flush=True)
    answer = input().lower().strip()
    answer += " "

    confirmed = answer.strip() in allowed or answer[0] in allowed

    if strict and not confirmed:
        raise RuntimeError(f"Stopping now because '{answer.strip()}' did not match {allowed}.")

    return confirmed


def executes_correctly(c: Context, argument: str) -> bool:
    """returns True if the execution was without error level"""
    ran = c.run(argument, warn=True, hide=True)
    return bool(ran and ran.ok)


def execution_fails(c: Context, argument: str) -> bool:
    """Returns true if the execution fails based on error level"""
    return not executes_correctly(c, argument)


def run_pty(ctx: Context, *command_parts: str, sudo: bool = False, **options) -> invoke.Result | None:
    command = " ".join(command_parts)

    if sudo and "required_sudo" not in ctx.config.sudo:
        warnings.warn(
            "Tried to run a sudo command without `pre=[require_sudo]` - this could lead to issues", stacklevel=3
        )

    fn = ctx.sudo if sudo else ctx.run

    try:
        return fn(command, pty=True, **options)
    except invoke.exceptions.Failure:
        # error is already printed due to `pty`
        return None


def run_pty_ok(ctx: Context, *command_parts: str, sudo: bool = False, **options) -> bool:
    result = run_pty(ctx, *command_parts, sudo=sudo, **options)
    return bool(result and result.ok)


def generate_password(silent: bool = True, dice: int = 6) -> str:
    """Generate a diceware password using --dice 6."""
    options = diceware.handle_options(args=[])
    options.num = dice
    password: str = diceware.get_passphrase(options)
    if not silent:
        print("Password:", password)
    return password


def _add_dash(flag: str) -> str:
    if flag.startswith("-"):
        # don't change
        return flag
    if len(flag) == 1:
        # one letter, -x
        return f"-{flag}"
    else:
        # multiple letters --flag
        return f"--{flag}"


def arg_was_passed(flag: str | tuple[str, ...]) -> int | None:
    """
    Returns the index of the flag in sys.argv if passed, else None
    """
    flag = flag if isinstance(flag, tuple) else (flag,)
    flag = tuple(_add_dash(f) for f in flag)
    # flag and sys.argv should now both be in the same format: -x and --flag
    return next((i for i, item in enumerate(sys.argv) if item in flag), None)


def kwargs_to_options(data: AnyDict | None = None, **kw: t.Any) -> str:
    """
    Convert a dictionary of options to the cli variant
    e.g. {'a': 1, 'key': 2} -> -a 1 --key 2
    """
    if data:
        kw |= data

    options = []
    for key, value in kw.items():
        if value in (None, "", False):
            # skip falsey, but keep 0
            continue

        pref = ("-" if len(key) == 1 else "--") + key

        if isinstance(value, bool):
            options.append(f"{pref}")

        elif isinstance(value, list):
            options.extend(f"{pref} {subvalue}" for subvalue in value)
        else:
            options.append(f"{pref} {value}")

    return " " + " ".join(options)


class Logger(abc.ABC):
    def log(self, *a: t.Any) -> None:
        raise NotImplementedError("This is an abstract method")


class VerboseLogger(Logger):
    def __init__(self) -> None:
        self._then = self._now()
        self._previous = self._now()

    @staticmethod
    def _now() -> dt.datetime:
        return dt.datetime.now(dt.timezone.utc)

    def log(self, *a: t.Any) -> None:
        now = self._now()
        delta_start = now - self._then
        delta_prev = now - self._previous
        print(f"[{delta_start}, +{delta_prev}]", *a, file=sys.stderr)
        self._previous = now


# usage:
# logger = VerboseLogger()
# log = logger.log
# ...
# log("some event")


class NoopLogger(Logger):
    def log(self, *_: t.Any) -> None:
        return None


def noop(*_: t.Any, **__: t.Any) -> None:
    return None


@t.overload
def dump_set_as_list[T](data: set[T]) -> list[T]:
    """
    Sets are converted to lists.
    """


@t.overload
def dump_set_as_list[T](data: T) -> T:
    """
    Other datatypes remain untouched.
    """


def dump_set_as_list[T](data: set[T] | T) -> list[T] | T:
    if isinstance(data, set):
        return list(data)
    else:
        return data


KEY_ENTER = "\r"
KEY_ARROWUP = "\033[A"
KEY_ARROWDOWN = "\033[B"
KEY_ESCAPE = "\033"
KEY_BACKSPACE = "\x7f"
KEY_SLASH = "/"

# how many option rows fit alongside the prompt, filter line and hint
CHROME_LINES = 5


def viewport(count: int, cursor: int, height: int) -> tuple[int, int]:
    """
    Which slice of `count` rows to draw so that `cursor` stays visible.

    Returns (start, stop). Everything fits -> the whole range; otherwise a window that only scrolls
    once the cursor reaches an edge, so the list does not jump around while you arrow through it.
    """
    if count <= height:
        return 0, count

    start = min(max(cursor - height // 2, 0), count - height)
    return start, start + height


def print_box(label: str, selected: bool, current: bool, number: int, fmt: str = "[%s]", filler: str = "x") -> None:
    box = fmt % (filler if selected else " ")
    indicator = ">" if current else " "
    click.echo(f"{indicator}{number:2}. {box} {label}")


def interactive_selected_checkbox_values[H: t.Hashable](
    options: list[str] | dict[H, str],
    prompt: str = "Select options (use arrow keys, spacebar, or digit keys, press 'Enter' to finish):",
    selected: t.Collection[H] = (),
    allow_empty: bool = False,
) -> list[str | H] | None:
    """
    This function provides an interactive checkbox selection in the console.

    The user can navigate through the options using the arrow keys,
    select/deselect options using the spacebar or digit keys, and finish the selection by pressing 'Enter'.

    Args:
        options: A list or dict (value: label) of options to be displayed as checkboxes.
        prompt (str, optional): A string that is displayed as a prompt for the user.
        allow_empty (bool, optional): If True, adds an extra option "(none)" to deselect all other options.
        selected: a set (/other iterable) of pre-selected options (set is preferred).

            `H: Hashable` means the values have to be the same type as the keys of options
                          and they should be hashable (via `hash()`).
            Example:
                options = {1: "something", "two": "else"}
                selected = [2, "three"] # valid type (int and str are keys of options)
                selected = [1.5, "two"] # invalid type (none of the keys of options are a float)

    Returns:
        list[str]: A list of selected option values.

    Examples:
        interactive_selected_checkbox_values(["first", "second", "third"])

        interactive_selected_checkbox_values({100: "first", 211: "second", 355: "third"})

        interactive_selected_checkbox_values(["first", "second", "third"], selected=["third"])

        interactive_selected_checkbox_values({1: "first", 2: "second", 3: "third"}, selected=[3])
    """
    checked_indices: dict[int, str | H] = {}  # instead of set to keep ordering

    if isinstance(options, list):
        labels = list(options)  # copy: '(none)' must not leak back into the caller's list
        option_values = t.cast(t.Sequence[str | H], list(options))
    else:
        labels = list(options.values())
        option_values = t.cast(t.Sequence[str | H], list(options))

    for item in selected:
        if item not in option_values:
            # invalid
            continue

        idx = option_values.index(item)
        checked_indices[idx] = option_values[idx]

    input_mode = get_input_mode()
    if input_mode in {"defaults", "required"}:
        if checked_indices:
            return list(checked_indices.values())
        if input_mode == "required" and not allow_empty:
            missing_required_input("SELECTION", prompt)
        return None if allow_empty else []

    if allow_empty:
        labels.append("(none)")
        option_values = [*option_values, t.cast("str | H", "(none)")]

    none_index = len(labels) - 1 if allow_empty else -1
    print_checkbox = functools.partial(print_box, fmt="[%s]", filler="x")

    query = ""
    filtering = False
    cursor = 0  # position within the *visible* rows, not within labels

    while True:
        visible = [i for i, label in enumerate(labels) if not query or query.lower() in label.lower()]
        if allow_empty and none_index not in visible:
            # the escape hatch stays reachable no matter what you type
            visible.append(none_index)

        if not visible:
            visible = [none_index] if allow_empty else []
        cursor = min(cursor, max(len(visible) - 1, 0))

        height = max((shutil.get_terminal_size().lines) - CHROME_LINES, 3)
        start, stop = viewport(len(visible), cursor, height)

        click.clear()
        counter = f"[{len(visible)}/{len(labels)}]" if filtering else f"[{len(labels)}]"
        click.echo(f"{prompt}  {counter}")
        click.echo(f"filter: {query}_" if filtering else "")

        for row, idx in enumerate(visible[start:stop], start=start):
            print_checkbox(labels[idx], idx in checked_indices, row == cursor, idx + 1)

        if start > 0 or stop < len(visible):
            click.echo(f"    ... {len(visible) - (stop - start)} more")
        click.echo("  enter=confirm  space=toggle  /=filter" + ("  esc=clear filter" if filtering else ""))

        key = click.getchar()
        active = visible[cursor] if visible else None

        if key == KEY_ENTER:
            break
        elif key == KEY_ARROWUP:
            cursor = (cursor - 1) % max(len(visible), 1)
        elif key == KEY_ARROWDOWN:
            cursor = (cursor + 1) % max(len(visible), 1)
        elif key == KEY_ESCAPE:
            query, filtering = "", False
        elif key == KEY_BACKSPACE and filtering:
            query = query[:-1]
            filtering = bool(query)
        elif key == KEY_SLASH and not filtering:
            filtering = True
        # space always toggles, so it can never be part of a filter (env keys have none anyway)
        elif filtering and key != " " and key.isprintable():
            query += key
            cursor = 0
        elif not filtering and key.isdigit() and (jump := int(key) - 1) in visible:
            cursor = visible.index(jump)
        elif key == " " and active is not None:
            if active == none_index:
                checked_indices.clear()
                checked_indices[none_index] = "(none)"
            else:
                if len(checked_indices) == 1 and set(checked_indices.values()) == {"(none)"}:
                    checked_indices.clear()
                if active in checked_indices:
                    del checked_indices[active]
                else:
                    checked_indices[active] = option_values[active]

    if allow_empty and len(checked_indices) == 1 and set(checked_indices.values()) == {"(none)"}:
        # None instead of empty list since otherwise it would just ask again
        return None

    return list(checked_indices.values())


def interactive_selected_radio_value[H: t.Hashable](
    options: list[str] | dict[H, str],
    prompt: str = "Select an option (use arrow keys, spacebar, or digit keys, press 'Enter' to finish):",
    selected: H | None = None,
    allow_empty: bool = False,
) -> str | H | None:
    """
    This function provides an interactive radio box selection in the console.

    The user can navigate through the options using the arrow keys,
    select an option using the spacebar or digit keys, and finish the selection by pressing 'Enter'.

    Args:
        options: A list or dict (value: label) of options to be displayed as radio boxes.
        prompt (str, optional): A string that is displayed as a prompt for the user.
        allow_empty (bool, optional): If True, adds an extra option "(none)" to allow deselecting all options.
        selected: a pre-selected option.
            `H: Hashable` means the values have to be the same type as the keys of options
                          and they should be hashable (via `hash()`).
            Example:
                options = {1: "something", "two": "else"}
                selected = 2 # valid type (int is a key of options)
                selected = 1.5 # invalid type (none of the keys of options are a float)

    Returns:
        str: The selected option value, or an empty string if (none) is selected.

    Examples:
        interactive_selected_radio_value(["first", "second", "third"])

        interactive_selected_radio_value({100: "first", 211: "second", 355: "third"})

        interactive_selected_radio_value(["first", "second", "third"], selected="third")

        interactive_selected_radio_value({1: "first", 2: "second", 3: "third"}, selected=3)
    """
    selected_index: int | None = None
    current_index = 0

    if isinstance(options, list):
        labels = options
        option_values = t.cast(t.Sequence[str | H], options)
    else:
        labels = list(options.values())
        option_values = t.cast(t.Sequence[str | H], list(options))

    if selected in option_values:
        selected_index = current_index = option_values.index(selected)

    input_mode = get_input_mode()
    if input_mode in {"defaults", "required"}:
        if selected_index is not None:
            return option_values[selected_index]
        if input_mode == "required" and not allow_empty:
            missing_required_input("SELECTION", prompt)
        return None

    if allow_empty:
        labels.append("(none)")

    print_radio_box = functools.partial(print_box, fmt="(%s)", filler="o")

    while True:
        click.clear()
        click.echo(prompt)

        for i, option in enumerate(labels, start=1):
            print_radio_box(option, i - 1 == selected_index, i - 1 == current_index, i)

        key = click.getchar()

        if key == KEY_ENTER:
            if selected_index is None:
                # no you may not leave.
                continue
            else:
                # done!
                break

        elif key == KEY_ARROWUP:  # Up arrow
            current_index = (current_index - 1) % len(labels)
        elif key == KEY_ARROWDOWN:  # Down arrow
            current_index = (current_index + 1) % len(labels)
        elif key.isdigit() and 1 <= int(key) <= len(labels):
            selected_index = int(key) - 1
        elif key == " ":
            selected_index = current_index

    if allow_empty and selected_index == len(labels) - 1:
        return None

    return option_values[selected_index]


def yaml_loads(text: str) -> AnyDict:
    dct = yaml.load(
        text,
        Loader=yaml.SafeLoader,
    )
    return t.cast(AnyDict, dct)


def dc_config(ctx: Context, compose_files: list[Path] | None = None) -> AnyDict:
    compose_args = " ".join(f"-f {shlex.quote(str(path))}" for path in compose_files or [])
    command = f"{DOCKER_COMPOSE} {compose_args} config" if compose_args else f"{DOCKER_COMPOSE} config"
    if ran := ctx.run(command, warn=True, echo=False, hide=True):
        return (
            yaml_loads(
                ran.stdout.strip(),
            )
            or {}
        )
    else:
        return {}


def active_compose_config_file_sets(ctx: Context) -> list[list[Path]]:
    """Return each running Docker Compose project's ordered config-file paths."""
    result = ctx.run(f"{DOCKER_COMPOSE} ls --format json", echo=False, hide=True, warn=True, in_stream=False)
    if not result or not result.ok:
        return []

    try:
        projects: list[dict[str, str]] = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []

    config_file_sets = []
    for project in projects:
        config_files = project.get("ConfigFiles", "")
        if not isinstance(config_files, str):
            continue

        paths = [
            Path(config_file)
            for config_file in (value.strip() for value in config_files.split(","))
            if config_file and config_file != "N/A"
        ]
        if paths:
            config_file_sets.append(paths)

    return config_file_sets


def active_compose_config_paths(ctx: Context) -> list[Path]:
    """Return config files for running Docker Compose projects."""
    return flatten(active_compose_config_file_sets(ctx))


def print_aligned(plugin_commands: list[str]) -> None:
    """
    Prints a list of plugin commands in an aligned format.

    This function takes a list of plugin commands, each of which is a string containing two parts separated by a tab.
    It splits each command into two parts, calculates the maximum length of the first part across all commands,
    and then prints each command with the first part left-justified to the maximum length. This ensures that the
    second parts of all commands are aligned in the output.

    Args:
        plugin_commands (list[str]): A list of plugin commands. Each command is a string containing two parts
            separated by a tab.

    Example:
        print_aligned(["command1\tdescription1", "command_with_long_name\tdescription2"])
        # Output:
        #     command1                 description1
        #     command_with_long_name   description2
    """
    splitted = [_.split("\t") for _ in plugin_commands]
    max_l = max([len(_[0]) for _ in splitted])

    for before, after in splitted:
        print("\t", before.ljust(max_l, " "), "\t\t", after)


def flatten[T](something: t.Iterable[t.Iterable[T]]) -> list[T]:
    """
    Like itertools.flatten but eager
    """
    return list(_flatten(something))


def uniq[T](things: t.Iterable[T]) -> list[T]:
    """Return values once, in their original order."""
    return list(dict.fromkeys(things))


def shorten(text: str, max_chars: int) -> str:
    """
    textwrap looks at words and stuff, not relevant for commands!
    """
    if len(text) <= max_chars:
        return text
    else:
        return f"{text[:max_chars]}..."


def _fabric_resolve_home(path: str, user: str) -> str:
    if not path.startswith("~"):
        return path

    return path.replace("~", f"/home/{user}", 1)


def _write_bytes_remote(c: Context, path: str, contents: bytes, parents: bool = False) -> None:
    f = io.BytesIO(contents)

    if parents:
        # ensure path to file exists
        parent_path = Path(path).parent
        c.run(f"mkdir -p {parent_path}")

    c.put(f, path)


def _write_bytes_local(_: Context, path: str, contents: bytes, parents: bool = False) -> None:
    p = Path(path)
    if parents:
        p.parent.mkdir(parents=True, exist_ok=True)

    p.write_bytes(contents)


class WriteBytesFn(t.Protocol):
    def __call__(self, c: Context, path: str, contents: bytes, parents: bool = False) -> None: ...


def fabric_write(c: Context, path: str, contents: str | bytes, parents: bool = False) -> None:
    """
    Write some contents to a remote file.
    ~ will be resolved to the remote user's home
    """
    path = _fabric_resolve_home(path, c.user) if c.user else path

    fn = t.cast(WriteBytesFn, _write_bytes_local if isinstance(c, invoke.Context) else _write_bytes_remote)

    return fn(c, path, contents if isinstance(contents, bytes) else contents.encode(), parents=parents)


def _read_bytes_remote(c: Context, path: str) -> bytes:
    buf = io.BytesIO()
    c.get(path, buf)

    buf.seek(0)
    return buf.read()


def _read_bytes_local(_: Context, path: str) -> bytes:
    return Path(path).read_bytes()


type ReadBytesFn = t.Callable[[Context, str], bytes]


def fabric_read_bytes(c: Context, path: str, throw: bool = True) -> bytes:
    """
    Write some bytes from a remote file.
    ~ will be resolved to the remote user's home
    """
    path = _fabric_resolve_home(path, c.user) if c.user else path

    fn: ReadBytesFn = _read_bytes_local if isinstance(c, invoke.Context) else _read_bytes_remote

    try:
        return fn(c, path)
    except FileNotFoundError:
        if throw:
            raise
        else:
            return b""


def fabric_read(c: Context, path: str, throw: bool = True) -> str:
    """
    Write some text from a remote file.
    ~ will be resolved to the remote user's home
    """
    b = fabric_read_bytes(c, path, throw=throw)
    return b.decode()


def _add_alias(sometask: t.Any, alias: str):
    if alias not in sometask.aliases:
        sometask.aliases = (*sometask.aliases, alias)


def add_alias(sometask: t.Any, aliases: str | t.Iterable[str]):
    """
    Add an extra alias to an existing task (usually in ~/.config/edwh/tasks.py).

    Example:
        >>> edwh.add_alias(edwh.tasks.migrate, "migarte")
        >>> edwh.add_alias(edwh.tasks.migrate, ["migarte"])
        >>> edwh.add_alias(edwh.tasks.migrate, ("migarte",))
    """
    if isinstance(aliases, str):
        aliases = [aliases]

    for alias in aliases:
        _add_alias(sometask, alias)


type ColorFn = t.Callable[[str], str]
type FilterFn = t.Callable[[str], bool] | None


class Handler(abc.ABC):
    @abc.abstractmethod
    def process(self, chunk: str):
        pass


class NoopHandler(Handler):
    def process(self, chunk: str):  # noqa: ARG002
        return


class LineBufferHandler(Handler):
    def __init__(self, prefix: str, output_stream: t.TextIO, filter_fn: FilterFn = None):
        self.buffer = ""
        self.prefix = prefix
        self.output_stream = output_stream
        self.filter_fn = filter_fn

    def process(self, chunk: str):
        if not chunk:
            return

        filter_fn = self.filter_fn
        self.buffer += chunk

        if "\n" in self.buffer:
            lines = self.buffer.splitlines(True)

            if not self.buffer.endswith("\n"):
                # last line wasn't finished yet, save it to buffer instead of printing
                self.buffer = lines.pop()
            else:
                # all lines complete, clean buffer
                self.buffer = ""

            for line in lines:
                if filter_fn and not filter_fn(line):
                    continue

                print(f"{self.prefix}{line}", end="", flush=True, file=self.output_stream)


POSSIBLE_FLAGS = {
    # https://docs.python.org/3/library/re.html
    "a": re.ASCII,
    "d": re.DEBUG,
    "i": re.IGNORECASE,
    "l": re.LOCALE,
    "m": None,  # re.MULTILINE but the logger works line-by-line so this isn't really possible
    "s": re.DOTALL,
    "u": re.UNICODE,
    "x": re.VERBOSE,
    # custom: 'v' to invert
}


def parse_regex(raw: str) -> FilterFn:
    """
    Turn `/pattern/flags` into a Regex object.

    Uses the grep style flags (i for case insensitive, v for invert)
    """

    # zero slashes: just a pattern, no flags.
    # one slash: search term with / in it
    # two slashes (+ starts with /): regex with flags
    # more slashes: flags AND / in filter itself

    if raw.startswith("/") and raw.count("/") > 1:
        # flag-mode
        _, *rest, flags_str = raw.split("/")
        flags = set(flags_str.lower())
        pattern = "/".join(rest)
    else:
        # normal search mode, no flags
        flags = set()
        pattern = raw

    flags_bin = 0  # re.NOFLAG doesn't exist in 3.10 yet

    for flag in flags:
        flags_bin |= POSSIBLE_FLAGS.get(flag) or 0  # re.NOFLAG

    re_compiled = re.compile(pattern, flags_bin)

    if "v" in flags:
        # v for inverse like `grep -v`
        return lambda text: not re_compiled.search(text)
    else:
        return lambda text: bool(re_compiled.search(text))


def ansi_color_code(code: str, format_opts: t.Collection[str] = ()) -> str:
    res = "\033["
    for c in format_opts:
        res += f"{c};"
    return f"{res}{code}m"


def make_color_func(code: str) -> ColorFn:
    return lambda s: f"{ansi_color_code(code)}{s}{ansi_color_code('0')}"


def build_rainbow() -> tuple[ColorFn, ...]:
    names = (
        "grey",
        "red",
        "green",
        "yellow",
        "blue",
        "magenta",
        "cyan",
        "white",
    )

    colors = {}
    for i, name in enumerate(names):
        colors[name] = make_color_func(str(30 + i))
        colors[f"intense_{name}"] = make_color_func(f"{30 + i};1")

    return (
        colors["cyan"],
        colors["yellow"],
        colors["green"],
        colors["magenta"],
        colors["blue"],
        colors["intense_cyan"],
        colors["intense_yellow"],
        colors["intense_green"],
        colors["intense_magenta"],
        colors["intense_blue"],
    )


def rainbow() -> t.Generator[ColorFn, None, None]:
    """
    rainbow = []colorFunc{
                colors["cyan"],
                colors["yellow"],
                colors["green"],
                colors["magenta"],
                colors["blue"],
                colors["intense_cyan"],
                colors["intense_yellow"],
                colors["intense_green"],
                colors["intense_magenta"],
                colors["intense_blue"],
        }

    Yield colors from the docker compose rainbow map in a cyclic way.
    """
    yield from itertools.cycle(build_rainbow())
