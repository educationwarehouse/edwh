"""
Parallel dev environments per branch: `edwh worktree <branch>`.

A git worktree lacks the gitignored secrets, the generated .toml and the database that an
environment needs. This module adds those: it copies the config a project declares, deletes the
keys that must be unique, runs `edwh setup` so `local.setup` regenerates them, then seeds the
database.

Deleting a key is enough because `check_env` leaves existing values alone, so the project's own
`next_value` / `next_available_port` defaults do the work.

`edwh.worktree_config` holds the counterpart to this module: functions of their arguments only,
with no I/O at all.
"""

import asyncio
import os
import readline  # noqa F401 - enables libedit-backed navigation for input()
import shlex
import shutil
import sys
import tarfile
import tempfile
import typing as t
from datetime import datetime
from pathlib import Path

import invoke
import yaml
from ewok import Context, task
from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text
from termcolor import colored, cprint

from ..constants import DEFAULT_DOTENV_PATH, DEFAULT_TOML_NAME, DOCKER_COMPOSE, AnyDict
from ..discover import get_hosts_for_service
from ..health import docker_inspect
from ..helpers import (
    confirm,
    interactive_selected_checkbox_values,
    interactive_selected_radio_value,
    plural,
)
from ..pipeline import Run, Step, drive
from ..tasks import (
    adjacent_env_paths,
    get_task,
    invalidate_dotenv_cache,
    load_dockercompose_with_includes,
    read_dotenv,
    read_toml_config,
    set_env_value,
    write_toml_config,
)
from ..tui import renderer_for
from ..worktree_config import (
    CLONE_IMAGE,
    DEFAULT_ENV,
    DEFAULT_RESET,
    EXAMPLE_BRANCH,
    HOSTINGDOMAIN_KEYS,
    PLACEHOLDERS,
    SEEDS,
    TemplateError,
    WorktreeConfig,
    as_toml,
    check_reset_took_effect,
    classify_env_keys,
    collapse_to_globs,
    dest_volume_name,
    env_vars_in_host_labels,
    example_values,
    hostingdomains,
    is_sidecar_junk,
    keys_to_reset,
    matches_reset,
    published_port_keys,
    render_env_templates,
    render_template,
    service_of,
    sidecar_archive_dir,
    sidecar_paths,
    slugify,
    suggest_copy_entries,
    worktree_dirname,
    worktree_root,
)


class WorktreeError(Exception):
    """Something went wrong that the user has to resolve."""


def _prompted_hostname_keys(config: WorktreeConfig) -> list[str]:
    """Hostname keys that reset requires the caller to replace manually."""
    return [key for key in HOSTINGDOMAIN_KEYS if matches_reset(key, config.reset)]


def _resolve_hostname_values(
    config: WorktreeConfig,
    source_env: t.Mapping[str, str],
    assignments: t.Iterable[str] = (),
) -> dict[str, str]:
    """Collect replacement values for reset hostnames before creating a worktree."""
    prompted = _prompted_hostname_keys(config)
    conflicting = sorted(key for key in prompted if key in config.env)
    if conflicting:
        raise WorktreeError(
            f"{', '.join(conflicting)} is both reset and configured in [worktree.env]; remove it from one of them"
        )

    values: dict[str, str] = {}
    for assignment in assignments:
        key, separator, value = assignment.partition("=")
        if not separator or not key:
            raise WorktreeError(f"Invalid --env value {assignment!r}; use KEY=VALUE.")
        if key not in prompted:
            allowed = ", ".join(prompted) or "no keys"
            raise WorktreeError(f"--env {key} is not requested by reset; expected: {allowed}.")
        if key in values:
            raise WorktreeError(f"--env {key} was supplied more than once.")
        if not value:
            raise WorktreeError(f"--env {key} must not be empty.")
        values[key] = value

    for key in prompted:
        if key in values:
            continue
        if not sys.stdin.isatty():
            raise WorktreeError(f"{key} must be supplied as --env {key}=VALUE when stdin is not interactive.")
        source_value = source_env.get(key, "not set")
        value = input(f"{key} (source: {source_value}): ").strip()
        if not value:
            raise WorktreeError(f"{key} must not be empty.")
        values[key] = value

    return values


# -- git ----------------------------------------------------------------------------------


def _git(c: Context, command: str, cwd: Path | None = None, warn: bool = False) -> str:
    prefix = f"git -C {shlex.quote(str(cwd))} " if cwd else "git "
    result = c.run(prefix + command, hide=True, warn=warn)
    return result.stdout.strip() if result else ""


def repo_root(c: Context) -> Path:
    """The main checkout, also when called from inside a linked worktree."""
    common = _git(c, "rev-parse --git-common-dir", warn=True)
    if not common:
        raise WorktreeError("Not inside a git repository.")

    # --git-common-dir gives .../<repo>/.git (or an absolute path to it for a worktree)
    return Path(common).resolve().parent


def worktrees(c: Context) -> list[dict[str, str]]:
    """Every checkout of this repository: the main one first, then linked worktrees."""
    out = _git(c, "worktree list --porcelain", warn=True)

    found: list[dict[str, str]] = []
    for block in out.split("\n\n"):
        entry: dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            entry[key] = value.strip()
        if "worktree" in entry:
            entry["branch"] = entry.get("branch", "").removeprefix("refs/heads/") or "(detached)"
            found.append(entry)

    return found


def find_worktree(c: Context, branch: str) -> dict[str, str] | None:
    """Locate a worktree by branch name, or by its directory name."""
    slug = slugify(branch)
    expected = worktree_dirname(repo_root(c).name, branch)

    for entry in worktrees(c):
        if entry["branch"] == branch or slugify(entry["branch"]) == slug:
            return entry
        # `slug` on its own also matches a directory someone named after the branch by hand
        if Path(entry["worktree"]).name in (expected, slug):
            return entry

    return None


def branch_exists(c: Context, branch: str) -> bool:
    return bool(_git(c, f"rev-parse --verify --quiet {shlex.quote(f'refs/heads/{branch}')}", warn=True))


def remote_names(c: Context) -> list[str]:
    """Configured remotes, in Git's configured order."""
    return _git(c, "remote", warn=True).splitlines()


def upstream_branch(c: Context, branch: str, remotes: list[str]) -> str | None:
    """Find the remote-tracking branch to use for a missing local branch."""
    matches = [
        remote
        for remote in remotes
        if _git(c, f"rev-parse --verify --quiet {shlex.quote(f'refs/remotes/{remote}/{branch}')}", warn=True)
    ]
    if "origin" in matches:
        return f"origin/{branch}"
    if len(matches) == 1:
        return f"{matches[0]}/{branch}"
    if len(matches) > 1:
        candidates = ", ".join(f"{remote}/{branch}" for remote in matches)
        raise WorktreeError(f"Multiple upstream branches match {branch!r}: {candidates}. Add a local branch first.")
    return None


def fetch_origin(c: Context, step: Step, repo: Path) -> None:
    """Refresh origin when possible, retaining cached refs for offline use."""
    result = c.run(f"git -C {shlex.quote(str(repo))} fetch origin --quiet", hide=True, warn=True)
    if result.failed:
        step.report("failed; using cached remote refs")


def has_unpushed_work(c: Context, path: Path) -> str:
    """Empty string when the worktree is safe to discard, else a description of what would be lost."""
    reasons = []
    if _git(c, "status --porcelain", cwd=path, warn=True):
        reasons.append("uncommitted changes")
    if unpushed := _git(c, "log --oneline @{u}..HEAD", cwd=path, warn=True):
        reasons.append(f"{len(unpushed.splitlines())} unpushed commit(s)")
    return ", ".join(reasons)


def _git_paths(c: Context, command: str, cwd: Path) -> list[str]:
    """Run a NUL-delimited git listing. Paths are not stripped: filenames may contain whitespace."""
    result = c.run(f"git -C {shlex.quote(str(cwd))} {command}", hide=True, warn=True)
    return result.stdout.split("\0") if result else []


def sidecar_files(c: Context, path: Path) -> list[str]:
    """
    Paths under `path` that removal would destroy: modified, untracked and ignored.

    Deleted files are left out (nothing to save). Untracked and ignored directories are listed
    once as `dir/` instead of file by file, so a data directory doesn't flood the prompt.
    """
    others = "ls-files --others --exclude-standard --directory --no-empty-directory -z"
    found = _git_paths(c, "diff --name-only --diff-filter=d -z HEAD", path)
    found += _git_paths(c, others, path)
    found += _git_paths(c, f"{others} --ignored", path)
    return sidecar_paths(found)


def _sidecar_sources(path: Path, entries: t.Sequence[str], unreadable: list[str]) -> t.Iterator[tuple[Path, str]]:
    """
    Expand sidecar entries (files and `dir/`) into (absolute path, archive name) pairs, skipping junk.

    Subdirectories that cannot be listed are appended to `unreadable`.
    """
    for entry in entries:
        source = path / entry
        if not source.is_dir() or source.is_symlink():
            yield source, entry.rstrip("/")
            continue

        def report(error: OSError) -> None:
            unreadable.append(Path(str(error.filename)).relative_to(path).as_posix() + "/")

        for root, dirs, names in os.walk(source, onerror=report):
            dirs[:] = [d for d in dirs if not is_sidecar_junk(d)]
            for name in names:
                file = Path(root) / name
                rel = file.relative_to(path).as_posix()
                if not is_sidecar_junk(rel):
                    yield file, rel


def archive_sidecars(path: Path, entries: t.Sequence[str], branch: str) -> tuple[Path | None, list[str], list[str]]:
    """
    Tar the sidecar files of `path` into $EDWH_WORKTREE_ARCHIVE_DIR (default: the system temp dir).

    Returns the archive (None if every file was unreadable), the files it contains and the paths that
    could not be read. Unreadable files, such as a bind-mounted database owned by a container user,
    are skipped rather than blocking removal. Raises WorktreeError when the archive cannot be written,
    or when there was nothing to archive at all.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    prefix = f"ew-worktree-{slugify(branch)}-"
    try:
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=f"-{stamp}.tar.gz", dir=sidecar_archive_dir())
    except OSError as error:
        raise WorktreeError(f"Could not create a sidecar archive: {error}") from error
    os.close(fd)
    archive = Path(name)
    added: list[str] = []
    skipped: list[str] = []
    try:
        with tarfile.open(archive, "w:gz") as tar:
            for source, rel in _sidecar_sources(path, entries, skipped):
                if not (source.exists() or source.is_symlink()):
                    continue
                try:
                    tar.add(source, arcname=rel, recursive=False)
                except PermissionError:
                    skipped.append(rel)
                else:
                    added.append(rel)
    except OSError as error:
        archive.unlink(missing_ok=True)
        raise WorktreeError(f"Could not write sidecar archive {archive}: {error}") from error
    if added:
        return archive, added, skipped
    archive.unlink(missing_ok=True)
    if skipped:
        return None, added, skipped
    raise WorktreeError(f"No sidecar files could be archived from {path}; refusing to remove it.")


def _print_sidecars(files: t.Sequence[str], limit: int = 20) -> None:
    """Print up to `limit` paths and how many more there are."""
    for rel in files[:limit]:
        print(f"    {rel}")
    if len(files) > limit:
        print(f"    ... and {len(files) - limit} more")


# -- config -------------------------------------------------------------------------------


def load_config(toml_path: Path = Path(DEFAULT_TOML_NAME)) -> WorktreeConfig | None:
    """The [worktree] section, or None when the project has not been configured yet."""
    if not toml_path.exists():
        return None

    config = read_toml_config(toml_path)
    if "worktree" not in config:
        return None

    return WorktreeConfig.from_toml(t.cast(dict, config))


def _ask_template(
    key: str,
    current_value: str,
    default: str,
    example: dict[str, str],
    ask: t.Callable[[str], str] = input,
) -> dict[str, str]:
    """
    Ask for one [worktree.env] template, echoing what it would produce.

    Re-asks on a template that cannot expand, so a typo surfaces here and not mid-creation.
    """
    context = example | {"value": current_value}
    print(f"  {key} (now `{current_value}`)")

    while True:
        template = ask(f"   default=`{default}`: ").strip() or default

        if not template:
            return {}

        try:
            rendered = render_template(template, **context)  # type: ignore[arg-type]
        except TemplateError as e:
            cprint(f"   {e}", color="red")
            if template == default:
                # a broken default (from an older .toml) would otherwise be re-offered forever
                default = ""
            continue

        cprint(f"   -> {rendered}", color="green")
        return {key: template}


def _reread_env(path: Path) -> dict[str, str]:
    """
    Read a worktree's .env, ignoring the cache.

    `edwh setup` runs as a subprocess, so the keys it regenerates are invisible to this process's
    read_dotenv cache, which would still show the stripped-but-not-yet-restored state.
    """
    env_path = (path / DEFAULT_DOTENV_PATH).resolve()
    invalidate_dotenv_cache(env_path)
    return read_dotenv(env_path)


def _worktree_env(path: Path, **extra: str) -> dict[str, str]:
    """Environment for a worktree subprocess, shielding its .env from inherited source values."""
    return _reread_env(path) | extra


def compose_config(c: Context, cwd: Path | None = None) -> AnyDict:
    """
    The fully resolved compose config for a directory, or {} when it cannot be read.

    Soft failure on purpose: a caller may look at an environment whose .env is still incomplete
    (during `worktree.setup`, or before `edwh setup` has restored the reset keys), so interpolation
    can legitimately fail. Callers that need real values must run after setup.
    """
    dc_path = (cwd or Path.cwd()) / "docker-compose.yml"
    try:
        return load_dockercompose_with_includes(c, dc_path)
    except (FileNotFoundError, invoke.exceptions.Failure, yaml.YAMLError):
        return {}


def _pick_reset_keys(c: Context, env: dict[str, str], compose: dict[str, t.Any], current: WorktreeConfig) -> list[str]:
    """
    Choose the .env keys a worktree must regenerate, offering a shortlist instead of every key.

    Returns key names, not globs: the caller first drops the keys that get a [worktree.env]
    template, then collapses the rest. Falls back to a plain prompt when there is no .env yet.
    """
    if not env:
        default_reset = ", ".join(current.reset or DEFAULT_RESET)
        answer = input(f"Which .env keys should be reset (comma separated globs)?\n default=`{default_reset}`: ")
        return [part.strip() for part in (answer.strip() or default_reset).split(",") if part.strip()]

    others = [read_dotenv(path) for path in adjacent_env_paths(c)]
    candidates = classify_env_keys(
        env,
        others,
        published_ports=published_port_keys(compose),
        hostname_keys=[*env_vars_in_host_labels(compose), *HOSTINGDOMAIN_KEYS],
        rewritten=current.env,
    )

    # anything the existing config already resets stays ticked, even if nothing else flags it
    preselected = {item.key for item in candidates if item.suggested} | set(keys_to_reset(env, current.reset))

    if not others:
        cprint(
            "  (no other environments found yet, so suggestions are based on docker-compose only. "
            "Re-run this after a second environment exists for better ones.)",
            color="yellow",
        )

    chosen = interactive_selected_checkbox_values(
        {candidate.key: candidate.label for candidate in candidates},
        prompt="Which .env keys must be regenerated per worktree?",
        selected=[key for key in preselected if key in env],
        allow_empty=True,
    )

    return list(chosen or [])


def save_config(config: WorktreeConfig, toml_path: Path = Path(DEFAULT_TOML_NAME)) -> None:
    toml_path.touch(exist_ok=True)
    existing = read_toml_config(toml_path)
    existing["worktree"] = config.to_toml()
    write_toml_config(toml_path, existing)


def compose_hosts(c: Context, cwd: Path) -> set[str]:
    """Every traefik hostname an environment claims. Empty set when compose cannot be read."""
    compose = compose_config(c, cwd)
    hosts: set[str] = set()
    for service in (compose.get("services") or {}).values():
        hosts |= get_hosts_for_service(service)
    return hosts


# -- tasks --------------------------------------------------------------------------------


@task(
    name="setup",
    # never run as a hook of core `edwh setup`: this is an interactive wizard, not project setup
    hookable=False,
    help={"show": "Print the current configuration and exit."},
)
def setup_worktree(c: Context, show: bool = False) -> None:
    """
    Configure how `edwh worktree` should build an environment for this project.

    Writes [worktree] to .toml, like `edwh setup` does. A project can ship team defaults by putting
    the section in default.toml instead.
    """
    root = Path.cwd()
    current = load_config() or WorktreeConfig()

    if show:
        print(as_toml(current))
        return

    cprint("Configuring `edwh worktree` for this project.\n", color="blue")

    # 1. where worktrees live
    default_root = current.root or str(worktree_root())
    answer = input(f"Where should worktrees be created?\n default=`{default_root}`: ").strip()
    current.root = answer or default_root

    # 2. what to copy along
    gitignore = (root / ".gitignore").read_text() if (root / ".gitignore").exists() else ""
    options = suggest_copy_entries(gitignore, root)
    for entry in current.copy:
        if entry not in options:
            options.append(entry)

    if options:
        selected = interactive_selected_checkbox_values(
            options,
            prompt="Which gitignored files/directories should be copied into a new worktree?",
            selected=[entry for entry in current.copy if entry in options]
            or [o for o in options if o in (".env", ".toml")],
        )
        current.copy = list(selected or [])
    else:
        cprint("No gitignored paths found to copy; keeping the defaults.", color="yellow")

    env = read_dotenv(root / DEFAULT_DOTENV_PATH)
    compose = compose_config(c)

    # 3. which keys are environment-specific at all
    picked = _pick_reset_keys(c, env, compose, current)

    # 4. and how each of them gets its value
    #
    # Deleting a key only helps when local.setup's default is environment-aware (next_value, cwd).
    # For a constant default like "localhost" it regenerates the same value, so those keys need a
    # template instead, which is why every picked key is offered one, not just traefik-label ones.
    candidates = list(dict.fromkeys([*picked, *DEFAULT_ENV, *current.env, *env_vars_in_host_labels(compose)]))

    cprint(
        "\nHow should each of these get its value in a worktree? Give a template, or leave empty "
        "to let local.setup regenerate it.",
        color="blue",
    )
    example = example_values(slugify(repo_root(c).name))
    print(f"  placeholders, shown for the example branch `{EXAMPLE_BRANCH}`:")
    for name in PLACEHOLDERS:
        described = "the current value of that key" if name == "value" else f"`{example[name]}`"
        print(f"    {'{' + name + '}':<10} {described}")
    print()

    rewritten: dict[str, str] = {}
    for key in candidates:
        rewritten |= _ask_template(key, env.get(key, ""), current.env.get(key) or DEFAULT_ENV.get(key) or "", example)

    current.env = rewritten
    # a templated key is written directly, so resetting it as well would be noise
    current.reset = collapse_to_globs([key for key in picked if key not in rewritten], env)
    cprint(f"  reset = {current.reset}", color="grey")

    # 5. database seeding
    available = {seed: seed for seed in SEEDS}
    if not get_task(c, "devdb.recover"):
        available["devdb"] = "devdb (edwh-devdb-plugin is not installed)"
    chosen = interactive_selected_radio_value(
        available,
        prompt="How should a new worktree get its database?",
        selected=current.seed,
    )
    current.seed = str(chosen or current.seed)

    save_config(current)
    cprint(f"\nWritten [worktree] to {DEFAULT_TOML_NAME}.", color="green")
    print(as_toml(current))


@task(
    name="add",
    default=True,
    aliases=("new", "create"),
    iterable=["env"],
    flags={
        "no_up": ("no-up",),
        "no_tui": ("no-tui",),
        "no_seed": ("no-seed",),
        "from_ref": ("from",),
        "force": ("force", "f"),
    },
    help={
        "branch": "Branch to work on. An existing upstream branch is checked out with tracking.",
        "from_ref": "Base for a new branch (default: HEAD of the current checkout).",
        "seed": f"Override the configured database seeding strategy ({'|'.join(SEEDS)}).",
        "no_seed": "Do not seed the database, whatever the config says (same as --seed fresh).",
        "env": "Supply a requested reset hostname as KEY=VALUE; can be used multiple times.",
        "no_up": "Set the environment up but do not start it.",
        "yes": "Do not ask for confirmation (e.g. before pausing services to clone volumes).",
        "no_tui": "Plain line output instead of the live board.",
        "force": "Reuse the target directory even if it already exists.",
    },
)
def add(
    c: Context,
    branch: str,
    from_ref: str = "",
    seed: str = "",
    no_seed: bool = False,
    no_up: bool = False,
    no_tui: bool = False,
    force: bool = False,
    yes: bool = False,
    env: t.Collection[str] | None = None,
) -> None:
    """
    Create a worktree for `branch` with its own config, ports, hostnames and database.
    """
    source = Path.cwd()
    config = load_config()
    if config is None:
        cprint(f"No [worktree] section in {DEFAULT_TOML_NAME} yet, let's configure one.", color="yellow")
        setup_worktree(c)
        config = load_config()
        if config is None:
            raise WorktreeError("Configuration was not saved, aborting.")

    config.seed = resolve_seed(config.seed, seed=seed, no_seed=no_seed)

    repo = repo_root(c)
    slug = slugify(branch)
    dst = config.root_path() / worktree_dirname(repo.name, branch)

    if dst.exists() and not force:
        raise WorktreeError(f"{dst} already exists. Use --force to reuse it, or `edwh worktree.rm {branch}` first.")

    hostname_values = _resolve_hostname_values(config, read_dotenv(source / DEFAULT_DOTENV_PATH), env or ())

    collisions: dict[str, set[str]] = {}

    async def pipeline(run: Run) -> None:
        await _step_git_add(c, run, repo=repo, branch=branch, from_ref=from_ref, dst=dst)
        run.check()

        await run.fn("copy config", lambda step: _copy_config(step, source, dst, config.copy))
        await run.fn(
            "rewrite .env",
            lambda step: _rewrite_env(
                step,
                source=source,
                dst=dst,
                config=config,
                repo=slugify(repo.name),
                branch=branch,
                slug=slug,
                values=hostname_values,
            ),
        )
        run.check()

        setup_step = await run.ew(
            "setup",
            "setup",
            "--non-interactive",
            cwd=dst,
            # a pipeline step can't forward required-mode input requests, so always fall back to defaults
            env=_worktree_env(dst, EDWH_INPUT_MODE="defaults"),
        )
        _fail_on_broken_hook(setup_step)
        run.check()

        if hostname_values:
            await run.fn("apply supplied hostnames", lambda step: _apply_env_values(step, dst, hostname_values))
        await run.fn("verify .env", lambda step: _verify_reset(step, source, dst, config))

        # only meaningful once setup has restored the reset keys: before that compose cannot
        # interpolate the host variables, so every Host() rule would look empty and unique
        await run.fn("check hostnames", lambda step: _check_hosts(c, step, dst, collisions))

        if no_up:
            run.skip("up", "--no-up")
            run.skip("seed database", "--no-up")
            return

        await _step_seed_before_up(c, run, config.seed, source, dst)
        run.check()

        if collisions and not force:
            # starting it now would give traefik two routers for the same Host() rule, and it
            # picks one at random, which silently breaks the *existing* environment too.
            run.skip("up", f"hostname collision with {', '.join(collisions)}")
            run.skip("seed database", "already seeded by volume clone" if config.seed == "clone" else "not started")
            return

        await run.ew("up", "up", "--wait", cwd=dst, env=_worktree_env(dst))
        run.check()

        await _step_seed_after_up(c, run, config.seed, dst)
        await _step_project_hook(c, run, dst)

    if config.seed == "clone" and not no_up and not yes and (paused := running_services_for_clone(c, source)):
        cprint(
            f"Cloning volumes needs a consistent copy, so {', '.join(paused)} will be stopped in "
            f"{source} and started again afterwards.",
            color="yellow",
        )
        if not confirm(colored("Continue? [yN] ", "yellow"), default=False):
            return

    with renderer_for(f"edwh worktree {branch}", tui=not no_tui) as render:
        run = asyncio.run(drive(pipeline, render))

    _report(c, run, branch, dst, collisions, force=force)
    if run.failed:
        raise invoke.exceptions.Exit(code=1) from None


def resolve_seed(configured: str, *, seed: str = "", no_seed: bool = False) -> str:
    """
    The seeding strategy for this run: `--seed` / `--no-seed` beat the project's [worktree] seed.

    "No seed" is `fresh`: the database starts empty and `migrate` fills it.
    """
    if no_seed:
        if seed and seed != "fresh":
            raise WorktreeError(f"--no-seed and --seed {seed} contradict each other, pick one.")
        return "fresh"

    if not seed:
        return configured

    if seed not in SEEDS:
        raise WorktreeError(f"Unknown seed strategy {seed!r}, choose from {', '.join(SEEDS)}.")
    return seed


async def _step_git_add(c: Context, run: Run, *, repo: Path, branch: str, from_ref: str, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)

    if find_worktree(c, branch):
        run.skip("git worktree add", "worktree already exists")
        return

    # every argument is quoted: git allows `;` and other shell metacharacters in a refname, and
    # these commands go through a shell
    where = shlex.quote(str(repo))
    target = shlex.quote(str(dst))
    if branch_exists(c, branch):
        cmd = f"git -C {where} worktree add {target} {shlex.quote(branch)}"
    else:
        remotes = remote_names(c)
        if "origin" in remotes:
            await run.fn("fetch origin", lambda step: fetch_origin(c, step, repo))
        else:
            run.skip("fetch origin", "no origin remote")

        if upstream := upstream_branch(c, branch, remotes):
            cmd = f"git -C {where} worktree add --track -b {shlex.quote(branch)} {target} {shlex.quote(upstream)}"
        else:
            base = shlex.quote(from_ref or "HEAD")
            cmd = f"git -C {where} worktree add -b {shlex.quote(branch)} {target} {base}"

    await run.sh("git worktree add", cmd)


def _fail_on_broken_hook(step: Step) -> None:
    """
    Core `setup` turns a failing project hook into a warning and still exits 0.

    That leaves a worktree whose .env was stripped but never regenerated, looking like success.
    """
    if step.state != "done":
        return

    for line in step.out.splitlines():
        if "Failed running subtask" in line:
            step.state = "failed"
            step.status = line.split("Failed running subtask", 1)[1].strip().removeprefix(":").strip()[:120]
            step.lines.append(line.strip())
            return


def _copy_config(step: Step, source: Path, dst: Path, entries: list[str]) -> None:
    copied = 0
    missing: list[str] = []

    for entry in entries:
        src_path = source / entry.rstrip("/")
        dst_path = dst / entry.rstrip("/")

        if not src_path.exists():
            missing.append(entry)
            continue

        step.report(f"copying {entry}")
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if src_path.is_dir():
            shutil.copytree(src_path, dst_path, dirs_exist_ok=True, symlinks=True)
        else:
            shutil.copy2(src_path, dst_path)
        copied += 1

    status = f"{copied} copied"
    if missing:
        status += f", {len(missing)} missing ({', '.join(missing[:3])})"
    step.report(status)


def _rewrite_env(
    step: Step,
    *,
    source: Path,
    dst: Path,
    config: WorktreeConfig,
    repo: str,
    branch: str,
    slug: str,
    values: t.Mapping[str, str] | None = None,
) -> None:
    env_path = (dst / DEFAULT_DOTENV_PATH).resolve()
    if not env_path.exists():
        step.report("no .env to rewrite")
        return

    env = read_dotenv(env_path)

    removed = keys_to_reset(env, config.reset)
    for key in removed:
        set_env_value(env_path, key, None)

    rewritten = render_env_templates(env, config.env, repo=repo, branch=branch, slug=slug)
    for key, value in rewritten.items():
        set_env_value(env_path, key, value)
    for key, value in (values or {}).items():
        set_env_value(env_path, key, value)

    # values pointing back into the source checkout would silently share state
    leaking = [key for key, value in read_dotenv(env_path).items() if str(source.resolve()) in value]
    if leaking:
        step.lines.append(f"warning: {', '.join(leaking)} still point at {source}")

    step.report(
        f"-{len(removed)} keys, ={len(rewritten)} rewritten, ={len(values or {})} supplied"
        + (f", {len(leaking)} suspect" if leaking else "")
    )


def _apply_env_values(step: Step, dst: Path, values: t.Mapping[str, str]) -> None:
    """Make explicitly supplied values win after project setup has generated .env."""
    env_path = (dst / DEFAULT_DOTENV_PATH).resolve()
    for key, value in values.items():
        set_env_value(env_path, key, value)
    step.report(f"{len(values)} supplied hostname(s) applied")


def _verify_reset(step: Step, source: Path, dst: Path, config: WorktreeConfig) -> None:
    source_env = read_dotenv((source / DEFAULT_DOTENV_PATH).resolve())
    new_env = _reread_env(dst)

    unchanged = check_reset_took_effect(source_env, new_env, config.reset)
    if not unchanged:
        step.report(f"{len(keys_to_reset(source_env, config.reset))} key(s) regenerated")
        return

    for key in unchanged:
        step.lines.append(
            f"warning: {key} was reset but came back identical to the source (`{source_env[key]}`); "
            f"its default looks constant; give it a [worktree.env] template instead"
        )
    step.report(f"{len(unchanged)} key(s) unchanged after reset")


def _check_hosts(c: Context, step: Step, dst: Path, collisions: dict[str, set[str]]) -> None:
    ours = compose_hosts(c, dst)
    if not ours:
        step.report("no traefik hosts found")
        return

    clashes: dict[str, set[str]] = {}
    for entry in worktrees(c):
        other = Path(entry["worktree"]).resolve()
        if other == dst.resolve():
            continue
        if overlap := ours & compose_hosts(c, other):
            clashes[entry["branch"] or other.name] = overlap

    if not clashes:
        step.report(f"{len(ours)} unique hostname(s)")
        return

    collisions.update(clashes)
    detail = "; ".join(f"{name}: {', '.join(sorted(hosts))}" for name, hosts in clashes.items())
    step.lines.append(f"hostname collision with {detail}")
    step.report(f"COLLISION with {', '.join(clashes)}")


async def _step_seed_before_up(c: Context, run: Run, seed: str, source: Path, dst: Path) -> None:
    """
    Cloning must happen while the new environment is down, or `up` initialises an empty postgres
    data directory and we replace files under a running server.
    """
    if seed != "clone":
        return

    await run.fn("clone volumes", lambda step: _clone_volumes(c, step, source, dst))


async def _step_seed_after_up(c: Context, run: Run, seed: str, dst: Path) -> None:
    if seed == "fresh":
        run.skip("seed database", "fresh: migrate fills an empty database")
        return

    if seed == "clone":
        return  # already done before `up`

    if not get_task(c, "devdb.recover"):
        run.skip("seed database", "edwh-devdb-plugin is not installed")
        return

    await run.ew("seed database", "devdb.recover", cwd=dst, env=_worktree_env(dst))


def compose_result(c: Context, path: Path, *args: str) -> invoke.Result | None:
    """Run docker compose in another environment's directory, without raising."""
    return c.run(f"cd {shlex.quote(str(path))} && {DOCKER_COMPOSE} {' '.join(args)}", hide=True, warn=True)


def compose(c: Context, path: Path, *args: str) -> str:
    """Stdout of a docker compose command, or "" when it failed."""
    result = compose_result(c, path, *args)
    return result.stdout.strip() if result and result.ok else ""


def containers(c: Context, path: Path, running_only: bool = False) -> list[AnyDict]:
    """Inspected containers of the environment at `path`."""
    ids = compose(c, path, "ps -q --status running" if running_only else "ps -aq").split()
    if not ids:
        return []

    info = docker_inspect(c, " ".join(ids))
    return info if isinstance(info, list) else [info]


def volume_owners(c: Context, path: Path) -> dict[str, list[str]]:
    """Named volume -> the compose services mounting it, for the environment at `path`."""
    owners: dict[str, list[str]] = {}

    for container in containers(c, path):
        service = service_of(container)
        for mount in container.get("Mounts", []):
            if not (name := mount.get("Name")):
                continue
            owners.setdefault(name, [])
            if service and service not in owners[name]:
                owners[name].append(service)

    return owners


def declared_volumes(c: Context, path: Path) -> set[str]:
    """
    The docker volume names an environment actually owns, from its resolved compose config.

    `docker compose config` reports both the real name and `external` for every declared volume, so
    this is the only reliable answer: an `external: true` volume is shared on purpose and may well
    carry the project prefix (`myproj_shared`), which makes any name-based heuristic unsafe. A
    volume declared under a `name:` of its own is included even when the prefix does not match.

    Empty when compose cannot be read, which makes every caller here fail closed.
    """
    return owned_volume_names(compose_config(c, path))


def owned_volume_names(compose: AnyDict) -> set[str]:
    """The non-external volume names in a resolved `docker compose config` payload."""
    volumes = compose.get("volumes") or {}
    return {
        spec.get("name") or key for key, spec in volumes.items() if isinstance(spec, dict) and not spec.get("external")
    }


def running_services_for_clone(c: Context, source: Path) -> list[str]:
    """
    Which services must pause for a consistent copy.

    Copying a live postgres data directory would give a torn snapshot. Pause the full source stack:
    stopping only Postgres makes dependent services fail, and restarting the original service set
    afterwards restores the environment to its previous state.
    """
    live = {service_of(container) for container in containers(c, source, running_only=True)}
    if not live:
        return []

    src_project = source.resolve().name
    owned = declared_volumes(c, source)
    has_cloned_volume = False
    for volume, owners in volume_owners(c, source).items():
        if volume not in owned or not dest_volume_name(volume, src_project, "x"):
            continue
        if any(service in live for service in owners):
            has_cloned_volume = True

    return sorted(live) if has_cloned_volume else []


def _clone_volumes(c: Context, step: Step, source: Path, dst: Path) -> None:
    src_project = source.resolve().name
    dst_project = dst.resolve().name

    # external volumes keep their name in the new project, so there is nothing to copy them into.
    # Use the resolved compose config rather than container mounts: a stopped source database still
    # has valid data in its named volume and is exactly what a clone should be able to restore.
    owned = declared_volumes(c, source)
    pairs = [(volume, target) for volume in owned if (target := dest_volume_name(volume, src_project, dst_project))]

    if not pairs:
        step.report("no named volumes to clone")
        return

    for src_volume, _ in pairs:
        source_volume = c.run(f"docker volume inspect {shlex.quote(src_volume)}", hide=True, warn=True)
        if not source_volume or not source_volume.ok:
            raise WorktreeError(f"source volume {src_volume} does not exist")

    paused = running_services_for_clone(c, source)
    if paused:
        step.report(f"pausing {', '.join(paused)} in the source")
        compose(c, source, "stop", *paused)

    try:
        for index, (src_volume, dst_volume) in enumerate(pairs, start=1):
            step.report(f"{index}/{len(pairs)} {src_volume} -> {dst_volume}")
            created = c.run(f"docker volume create {shlex.quote(dst_volume)}", hide=True, warn=True)
            if not created or not created.ok:
                raise WorktreeError(f"creating destination volume {dst_volume} failed")
            copied = c.run(
                f"docker run --rm -v {shlex.quote(src_volume)}:/from:ro -v {shlex.quote(dst_volume)}:/to {CLONE_IMAGE} "
                f"sh -c 'cd /from && cp -a . /to/'",
                hide=True,
                warn=True,
            )
            if not copied or not copied.ok:
                raise WorktreeError(f"copying {src_volume} failed: {(copied.stderr if copied else '').strip()[:200]}")
    finally:
        if paused:
            compose(c, source, "start", *paused)

    step.report(f"{len(pairs)} volume(s) cloned" + (f", restarted {', '.join(paused)}" if paused else ""))


async def _step_project_hook(c: Context, run: Run, dst: Path) -> None:
    """
    Give the project the last word, via a `worktree` task in its own tasks.py.

    Called explicitly, not via `hookable`: hooks match on the task name (`add` here) and would be
    handed this task's arguments.
    """
    if not get_task(c, "local.worktree"):
        return

    await run.ew("local.worktree", "local.worktree", cwd=dst, env=_worktree_env(dst))


def _report(
    c: Context, run: Run, branch: str, dst: Path, collisions: t.Mapping[str, set[str]], force: bool = False
) -> None:
    print()
    if collisions:
        heading = (
            "Hostname collision overridden with --force:"
            if force
            else "Not started because these hostnames are already in use:"
        )
        cprint(heading, color="yellow")
        for other, hosts in sorted(collisions.items()):
            print(f"  {other}: {', '.join(sorted(hosts))}")

    if failures := run.failed:
        for step in failures:
            cprint(f"{step.name} failed: {step.status}", color="red")
            for line in step.lines[-10:]:
                print(f"    {line}")
        cprint(f"\nWorktree left at {dst} so you can inspect it.", color="yellow")
        cprint(f"Remove it with: edwh worktree.rm {branch}", color="yellow")
        return

    for step in run.steps:
        for line in step.lines:
            if line.startswith("warning:"):
                cprint(f"! {line}", color="yellow")

    env = _reread_env(dst)
    blocked = bool(collisions) and not force
    state = "prepared but not started" if blocked else "ready"
    cprint(f"Worktree {state} at {dst}", color="yellow" if blocked else "green")
    print(f"  PROJECT   {env.get('PROJECT', '?')}")
    if ports := {key: value for key, value in env.items() if key.endswith("_PORT")}:
        print("  ports     " + ", ".join(f"{key}={value}" for key, value in sorted(ports.items())))
    for host in sorted(compose_hosts(c, dst) or hostingdomains(env)):
        print(f"  {colored('https://' + host, 'blue')}")
    print(f"\n  cd {dst}")


@task(name="list", aliases=("ls",))
def show_list(c: Context) -> None:
    """Show linked worktrees and the state of their environments."""
    rows = []
    main = repo_root(c).resolve()
    for entry in worktrees(c):
        path = Path(entry["worktree"])
        if path.resolve() == main:
            continue
        env = read_dotenv((path / DEFAULT_DOTENV_PATH).resolve())

        # NB: $PROJECT is the project's own naming variable (traefik, container prefixes); compose
        # names the stack after the directory, so ask compose itself instead of guessing either.
        rows.append(
            (
                entry["branch"],
                _running_containers(c, path),
                " · ".join(
                    f"{key.removesuffix('_PORT').lower()} {value}"
                    for key, value in sorted(env.items())
                    if key.endswith("_PORT")
                )
                or "-",
            )
        )

    if not rows:
        cprint("No worktrees found.", color="yellow")
        return

    table = Table(box=box.SIMPLE_HEAVY, show_edge=False, pad_edge=False)
    table.add_column("Branch", style="bold cyan")
    table.add_column("Running", justify="right")
    table.add_column("Ports", style="dim")
    for branch, running, ports in rows:
        table.add_row(Text(branch), str(running) if running else "-", Text(ports))
    Console().print(table)


def _running_containers(c: Context, path: Path) -> int:
    return len(compose(c, path, "ps -q --status running").split())


@task(name="path")
def show_path(c: Context, branch: str) -> None:
    """Print the path of a worktree, for `cd $(edwh worktree.path my-branch)`."""
    entry = find_worktree(c, branch)
    if not entry:
        raise WorktreeError(f"No worktree for {branch!r}.")
    print(entry["worktree"])


@task(
    name="rm",
    aliases=("remove", "delete"),
    flags={"keep_branch": ("keep-branch",), "ignore_sidecar": ("ignore-sidecar",)},
    help={
        "branch": "Branch whose worktree should be removed.",
        "yes": "Do not ask for confirmation; sidecar files are still archived.",
        "keep_branch": "Keep the git branch, only remove the worktree and its containers.",
        "ignore_sidecar": "Skip sidecar detection and archiving; the check for uncommitted work remains.",
    },
)
def rm(
    c: Context,
    branch: str,
    yes: bool = False,
    keep_branch: bool = False,
    ignore_sidecar: bool = False,
) -> None:
    """
    Tear a worktree down: containers, volumes, directory and (unless --keep-branch) the branch.

    Modified, untracked and ignored files are listed and archived to a .tar.gz before removal.
    """
    repo = repo_root(c)
    entry = find_worktree(c, branch)
    orphaned = False
    if not entry:
        config = load_config()
        path = config.root_path() / worktree_dirname(repo.name, branch) if config else None
        if path is None or not path.exists():
            raise WorktreeError(f"No worktree for {branch!r}. See `edwh worktree.list`.")
        cprint(f"Found unregistered worktree directory at {path}; cleaning it up.", color="yellow")
        entry = {"worktree": str(path), "branch": branch}
        orphaned = True

    path = Path(entry["worktree"])
    if path.resolve() == repo.resolve():
        raise WorktreeError("Refusing to remove the main checkout.")

    sidecars = [] if ignore_sidecar else sidecar_files(c, path)
    risk = has_unpushed_work(c, path)
    if not yes and (risk or sidecars):
        if risk:
            cprint(f"{path} has {risk}.", color="red")
        if sidecars:
            cprint(f"{path} has {plural(len(sidecars), 'sidecar path')} that would be deleted:", color="red")
            _print_sidecars(sidecars)
        try:
            agreed = confirm(colored(f"Really remove {branch}? [yN] ", "red"), default=False)
        except EOFError:
            # no one to ask (piped/CI): never discard work on a guess
            agreed = False
        if not agreed:
            hint = "" if ignore_sidecar else " (sidecars are then archived)"
            cprint(f"Aborted. Use --yes to remove it anyway{hint}.", color="yellow")
            return

    note = ""
    if sidecars:
        # archive before teardown: `compose down -v` may take data with it
        archive, added, skipped = archive_sidecars(path, sidecars, branch)
        if added:
            cprint(f"Archived {plural(len(added), 'sidecar file')} to {archive}:", color="green")
            _print_sidecars(added)
            note = f" Sidecar archive: {archive}."
        if skipped:
            cprint(f"Could not read {plural(len(skipped), 'file')}, not archived:", color="yellow")
            _print_sidecars(skipped)

    volumes = _volumes_of(c, path)

    cprint(f"Stopping {branch}...", color="blue")
    teardown = compose_result(c, path, "down -v --remove-orphans")
    # NB: a failed invoke Result is falsy, so this must not be a plain truthiness test
    if teardown is None or not teardown.ok:
        # Everything here runs through the worktree's compose file, so if that cannot be read the
        # containers and volumes stay behind. Leave the directory in place too: deleting it would
        # take away the compose file needed to clean up.
        cprint(f"docker compose could not tear {branch} down:", color="red")
        detail = (teardown.stderr or teardown.stdout) if teardown is not None else ""
        for line in detail.strip().splitlines()[-5:]:
            print(f"    {line}")
        cprint(
            f"\nIts containers and volumes are still running, and the worktree has been left at\n"
            f"  {path}\n"
            f"so you can fix the compose file and run `edwh worktree.rm {branch}` again.",
            color="yellow",
        )
        return

    if volumes:
        cprint(f"Removing {len(volumes)} volume(s)...", color="blue")
        c.run("docker volume rm " + " ".join(shlex.quote(volume) for volume in volumes), warn=True, hide=True)

    _git(c, f"worktree remove --force {shlex.quote(str(path))}", cwd=repo, warn=True)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        cprint(f"Removing Docker-owned files from {path}...", color="blue")
        removed = c.sudo(f"rm -rf -- {shlex.quote(str(path))}", warn=True, hide=True)
        if (removed is not None and not removed.ok) or path.exists():
            raise WorktreeError(f"Could not remove {path}; it is still registered as a worktree.")
    _git(c, "worktree prune", cwd=repo, warn=True)

    if orphaned:
        cprint(f"Removed unregistered worktree directory; branch {branch} was left untouched.{note}", color="green")
        return

    # the argument may have been a slug or a directory name, so delete the branch git reported
    branch = entry["branch"]

    if keep_branch:
        cprint(f"Removed worktree, kept branch {branch}.{note}", color="green")
        return

    if branch == "(detached)":
        cprint(f"Removed worktree; it had no branch.{note}", color="green")
        return

    deleted = c.run(f"git -C {shlex.quote(str(repo))} branch -d {shlex.quote(branch)}", hide=True, warn=True)
    if deleted and deleted.ok:
        cprint(f"Removed worktree and branch {branch}.{note}", color="green")
    else:
        cprint(f"Removed worktree; branch {branch} kept (it has unmerged work).{note}", color="yellow")


def _volumes_of(c: Context, path: Path) -> list[str]:
    """
    This environment's *own* named volumes, before it is torn down.

    Intersected with what the compose config declares as non-external: `compose down -v` deliberately
    leaves external volumes alone, so anything left over for `docker volume rm` is exactly the set
    that may belong to someone else, and removing it would silently destroy their data.
    """
    owned = declared_volumes(c, path)
    return [volume for volume in volume_owners(c, path) if volume in owned]
