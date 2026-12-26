"""Orchestrator and DB lifecycle for the ovx command."""

import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path

import typer
from odoo_addons_path import get_addons_path, get_odoo_version_from_release

from odoo_venv.exceptions import (
    ConflictingOdooSeriesError,
    FreshVenvRequiresVenvDirError,
    NonInteractiveVenvCreationError,
    OdooDirNotFoundError,
    OdooSeriesUndeterminedError,
    OdooVersionUndeterminedError,
    ResolvedVenvPathMissingError,
    VenvCreationRequiresOdooDirError,
)
from odoo_venv.main import create_and_register_venv, resolve_common_preset
from odoo_venv.ovx_resolver import (
    clone_venv,
    collect_ext_deps,
    get_addon_series,
    install_python_deps,
    missing_python_deps,
    read_venv_meta,
    resolve_base_venv,
)
from odoo_venv.utils import VENV_CONFIG_FILENAME, read_venv_config, split_escaped


def user_supplied_db(extra_args: list[str]) -> bool:
    """Return True if the user passed -d / --database in extra_args."""
    for arg in extra_args:
        if arg in ("-d", "--database"):
            return True
        if arg.startswith("--database="):
            return True
    return False


def demo_data_arg(series: str) -> str:
    """Return the Odoo flag that loads demo data on new databases for the given series.

    Up to 18.0, ``--without-demo`` takes free text and any non-empty value (even ``False``)
    disables demo data; an empty value turns it back on, overriding the config file.
    19.0 replaced it with ``--with-demo``. Non-numeric series (e.g. ``master``) are the newest.

    >>> demo_data_arg("18.0")
    '--without-demo='
    >>> demo_data_arg("19.0")
    '--with-demo'
    >>> demo_data_arg("master")
    '--with-demo'
    """
    major = series.split(".")[0]
    if major.isdigit() and int(major) <= 18:
        return "--without-demo="
    return "--with-demo"


def _core_source_override(venv: Path | None, odoo_dir: Path | None) -> Path | None:
    """The Odoo source dir to force onto ``PYTHONPATH``, or None to leave env alone.

    The venv's ``odoo`` is an *editable* install bound to the odoo-dir it was
    created from, so Odoo's core imports from there. When the caller passes a
    *different* ``--odoo-dir`` (e.g. one shared venv reused across several
    checkouts), ovx resolves the addons-path and series from that dir but the
    core would still load from the venv's — a silent mismatch. Returning the
    caller's dir lets it be prepended to ``PYTHONPATH`` so core, addons and
    series all agree.

    Returns None — leaving the environment untouched — when no ``--odoo-dir`` was
    given, or it matches the venv's own recorded dir (the normal
    one-venv-per-checkout case).
    """
    if odoo_dir is None:
        return None
    resolved = odoo_dir.expanduser().resolve()
    if venv is not None:
        with contextlib.suppress(FileNotFoundError):
            args, _, _, _ = read_venv_config(venv)
            stored = args.get("odoo_dir", "")
            if isinstance(stored, str) and stored and Path(stored).expanduser().resolve() == resolved:
                return None
    return resolved


def _odoo_launcher(venv: Path) -> list[str]:
    """Return the argv prefix that launches Odoo from *venv*.

    ``python -m odoo`` needs ``odoo/__main__.py``, which Odoo only ships from
    17.0 on; on 16.0 and earlier it fails with "No module named odoo.__main__".
    The ``odoo`` console script the editable install always provides runs
    ``odoo.cli.main()`` on every series, so prefer it and fall back to
    ``-m odoo`` only when it is missing.

    The script is passed to the venv's own ``python`` instead of being executed
    directly: its shebang is an absolute path to the base venv's interpreter and
    ``clone_venv`` does not rewrite it, so a direct run from a clone would ignore
    the packages installed into the clone.

    >>> import tempfile, pathlib
    >>> d = pathlib.Path(tempfile.mkdtemp())
    >>> _odoo_launcher(d) == [str(d / "bin" / "python"), "-m", "odoo"]
    True
    >>> (d / "bin").mkdir(); _ = (d / "bin" / "odoo").write_text("")
    >>> _odoo_launcher(d) == [str(d / "bin" / "python"), str(d / "bin" / "odoo")]
    True
    """
    odoo_script = venv / "bin" / "odoo"
    if odoo_script.is_file():
        return [str(venv / "bin" / "python"), str(odoo_script)]
    return [str(venv / "bin" / "python"), "-m", "odoo"]


def build_odoo_argv(
    venv: Path,
    addon_paths: list[Path],
    addons_path: list[str],
    db_name: str,
    extra_args: list[str],
    *,
    series: str,
) -> list[str]:
    """Build the Odoo subprocess argv list."""
    modules = ",".join(p.name for p in addon_paths)
    joined = ",".join(addons_path) if addons_path else str(addon_paths[0].parent)
    return [
        *_odoo_launcher(venv),
        "-i",
        modules,
        "--addons-path",
        joined,
        "-d",
        db_name,
        # Crons would race the module install, a throwaway instance should not be reachable
        # from the network, and demo data is what you want to try an addon against;
        # extra_args come last so the user can override.
        "--max-cron-threads=0",
        "--http-interface=127.0.0.1",
        demo_data_arg(series),
        *extra_args,
    ]


def make_ephemeral_db_name(names: list[str]) -> str:
    """Generate a unique ephemeral DB name from addon directory names."""
    sanitized_parts = [re.sub(r"[^a-z0-9_]", "_", n.lower()) for n in names]
    joined = "_".join(sanitized_parts)[:50]
    suffix = uuid.uuid4().hex[:8]
    return f"ovx_{joined}_{suffix}"


def _drop_db(name: str) -> None:
    """Drop a Postgres database by name, silently ignoring failures."""
    result = subprocess.run(  # noqa: S603
        ["dropdb", "--if-exists", name],  # noqa: S607
        capture_output=True,
    )
    if result.returncode != 0:
        subprocess.run(  # noqa: S603
            ["psql", "-c", f'DROP DATABASE IF EXISTS "{name}";', "postgres"],  # noqa: S607
            capture_output=True,
        )


def run_with_db_lifecycle(odoo_cmd: list[str], db_name: str | None, env: dict[str, str] | None = None) -> int:
    """Spawn Odoo and manage ephemeral DB cleanup.

    If *db_name* is not None, the DB is dropped after Odoo exits (success or failure).
    If *db_name* is None, the caller manages the DB lifecycle (user-supplied -d).
    *env* overrides the child environment; None inherits the current one unchanged.
    """
    managed = db_name is not None
    proc = subprocess.Popen(odoo_cmd, env=env)  # noqa: S603

    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)

    def _forward(sig, _frame):
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(sig)

    signal.signal(signal.SIGINT, _forward)
    signal.signal(signal.SIGTERM, _forward)

    try:
        rc = proc.wait()
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        if managed and db_name is not None:
            _drop_db(db_name)

    return rc


def _confirm_venv_creation(venv_dir: Path, series: str, odoo_dir: Path) -> bool:
    """Ask the user whether to create a base venv at *venv_dir*.

    Refuses outright when there is no interactive terminal: building an Odoo venv is a
    multi-minute, multi-gigabyte operation that must never happen unattended by accident.
    """
    if not sys.stdin.isatty():
        raise NonInteractiveVenvCreationError(venv_dir, odoo_dir)
    return typer.confirm(f"No venv at {venv_dir}. Create an Odoo {series} venv there?", default=True)


def _create_base_venv(
    venv_dir: Path,
    addon_paths: list[Path],
    series: str,
    odoo_dir: Path,
    extra_addons_paths: list[str] | None = None,
) -> Path:
    """Create a permanent base venv at *venv_dir*, equivalent to `odoo-venv create`.

    Addon manifest dependencies are deliberately NOT installed: the base venv stays a clean
    Odoo-only environment, and each run's extra packages land in a throwaway clone instead.
    """
    typer.secho(f"Creating venv at {venv_dir}...", fg=typer.colors.CYAN)
    all_parents = list(dict.fromkeys([*(extra_addons_paths or []), *[str(p.parent) for p in addon_paths]]))

    preset = resolve_common_preset()
    install_odoo = preset.install_odoo if preset and preset.install_odoo is not None else True
    install_odoo_requirements = (
        preset.install_odoo_requirements if preset and preset.install_odoo_requirements is not None else True
    )
    ignore_from_odoo_requirements = preset.ignore_from_odoo_requirements if preset else None
    install_addons_dirs_requirements = bool(preset and preset.install_addons_dirs_requirements)
    ignore_from_addons_dirs_requirements = preset.ignore_from_addons_dirs_requirements if preset else None
    ignore_from_addons_manifests_requirements = preset.ignore_from_addons_manifests_requirements if preset else None
    extra_requirements_file = preset.extra_requirements_file if preset else None
    extra_requirement = preset.extra_requirement if preset else None
    extra_commands = preset.extra_commands if preset else None
    extra_requirements_list = split_escaped(extra_requirement) if extra_requirement else None

    config_args: dict[str, str | bool] = {
        "preset": "common" if preset else "",
        "python_version": "",
        "odoo_dir": str(odoo_dir),
        "venv_dir": str(venv_dir),
        "addons_path": ",".join(all_parents),
        "install_odoo": install_odoo,
        "install_odoo_requirements": install_odoo_requirements,
        "ignore_from_odoo_requirements": ignore_from_odoo_requirements or "",
        "install_addons_dirs_requirements": install_addons_dirs_requirements,
        "ignore_from_addons_dirs_requirements": ignore_from_addons_dirs_requirements or "",
        "install_addons_manifests_requirements": False,
        "ignore_from_addons_manifests_requirements": ignore_from_addons_manifests_requirements or "",
        "extra_requirements_file": extra_requirements_file or "",
        "extra_requirement": extra_requirement or "",
        "skip_on_failure": False,
        "create_launcher": False,
        "project_dir": "",
    }

    create_and_register_venv(
        odoo_version=series,
        odoo_dir=str(odoo_dir),
        venv_dir=str(venv_dir),
        config_args=config_args,
        python_version=None,
        install_odoo=install_odoo,
        install_odoo_requirements=install_odoo_requirements,
        ignore_from_odoo_requirements=ignore_from_odoo_requirements,
        addons_paths=all_parents,
        install_addons_dirs_requirements=install_addons_dirs_requirements,
        ignore_from_addons_dirs_requirements=ignore_from_addons_dirs_requirements,
        install_addons_manifests_requirements=False,
        ignore_from_addons_manifests_requirements=ignore_from_addons_manifests_requirements,
        extra_requirements_file=extra_requirements_file,
        extra_requirements=extra_requirements_list,
        extra_commands=extra_commands,
        create_launcher_flag=False,
    )
    return venv_dir


def _create_base_venv_atomically(
    venv_dir: Path,
    addon_paths: list[Path],
    series: str,
    odoo_dir: Path,
    extra_addons_paths: list[str] | None = None,
) -> Path:
    """Create the base venv, removing a partial build if creation fails.

    Without this, an interrupted or failed build leaves a venv directory with no
    `.odoo-venv.toml`, and every later run dies on `VenvConfigNotFoundError` instead of
    simply offering to create the venv again.
    """
    try:
        return _create_base_venv(venv_dir, addon_paths, series, odoo_dir, extra_addons_paths)
    except BaseException:
        if venv_dir.exists() and not (venv_dir / VENV_CONFIG_FILENAME).is_file():
            typer.secho(f"Creation failed; removing partial venv at {venv_dir}", fg=typer.colors.YELLOW)
            shutil.rmtree(venv_dir, ignore_errors=True)
        raise


def _prepare_target(base: Path, keep_clone: bool, *, needs_clone: bool) -> tuple[Path, "Callable[[], None] | None"]:
    """Return the venv to run Odoo from: the base itself, or a clone when deps are missing."""
    if not needs_clone:
        return base, None

    if keep_clone:
        clone_dir = Path(tempfile.mkdtemp(prefix="ovx_clone_"))
        target = clone_dir / base.name
        shutil.copytree(base, target, symlinks=True)
        return target, None

    return clone_venv(base)


def _resolve_series(
    addon_paths: list[Path],
    *,
    odoo_dir: Path | None,
    venv_dir: Path | None,
    venv_meta: dict[str, str] | None,
) -> str:
    """Collect every known Odoo series (flags + addon manifests) and fail on any disagreement."""
    participants: list[tuple[str, str | None]] = []

    if odoo_dir is not None:
        if not odoo_dir.is_dir():
            raise OdooDirNotFoundError(odoo_dir)
        version = get_odoo_version_from_release(odoo_dir)
        if version is None:
            raise OdooVersionUndeterminedError(odoo_dir)
        participants.append((f"--odoo-dir {odoo_dir}", version))

    if venv_dir is not None:
        if venv_meta is None:
            if odoo_dir is None:
                raise VenvCreationRequiresOdooDirError(venv_dir)
        else:
            version = venv_meta.get("odoo_version") or None
            participants.append((f"--venv-dir {venv_dir}", version))

    for addon in addon_paths:
        participants.append((str(addon), get_addon_series(addon)))

    known = {s for _, s in participants if s is not None}

    if len(known) > 1:
        raise ConflictingOdooSeriesError(participants)

    if not known:
        raise OdooSeriesUndeterminedError

    return known.pop()


def run_ovx(
    addon_paths: list[Path],
    *,
    venv_dir: Path | None,
    odoo_dir: Path | None,
    database: str | None,
    keep_clone: bool,
    extra_args: list[str],
    addons_path: list[str] | None = None,
) -> int:
    """Main ovx orchestrator. Returns Odoo's exit code."""
    addon_paths = [p.expanduser().resolve() for p in addon_paths]
    extra_addons = addons_path or []

    venv_meta = read_venv_meta(venv_dir) if venv_dir is not None and venv_dir.exists() else None
    series = _resolve_series(addon_paths, odoo_dir=odoo_dir, venv_dir=venv_dir, venv_meta=venv_meta)

    resolved = resolve_base_venv(venv_dir=venv_dir, odoo_dir=odoo_dir)

    if resolved.fresh:
        if venv_dir is None:
            raise FreshVenvRequiresVenvDirError
        # _resolve_series already raised VenvCreationRequiresOdooDirError above if odoo_dir
        # were None here, so this holds by construction.
        assert odoo_dir is not None  # noqa: S101
        if not _confirm_venv_creation(venv_dir, series, odoo_dir):
            typer.secho("Aborted: no venv created.", fg=typer.colors.YELLOW)
            return 1
        base = _create_base_venv_atomically(venv_dir, addon_paths, series, odoo_dir, extra_addons)
    else:
        if resolved.path is None:
            raise ResolvedVenvPathMissingError
        base = resolved.path

    addons_path_parts = _resolve_addons_path(base, addon_paths, extra_addons, odoo_dir=odoo_dir)
    missing = missing_python_deps(base, collect_ext_deps(addon_paths, [Path(p) for p in addons_path_parts]))
    target, cleanup = _prepare_target(base, keep_clone, needs_clone=bool(missing))
    try:
        if missing:
            install_python_deps(target, missing)
            typer.secho(f"Installed missing deps: {', '.join(missing)}", fg=typer.colors.CYAN)

        db_name_managed, argv = _build_db_and_argv(
            target, addon_paths, addons_path_parts, database, extra_args, series=series
        )

        if keep_clone and target != base:
            typer.secho(f"Clone kept at: {target}", fg=typer.colors.YELLOW)

        # Make Odoo's core load from the given --odoo-dir, not the venv's editable
        # target, when they differ (so it matches the addons-path/series above).
        run_env: dict[str, str] | None = None
        core_source = _core_source_override(base, odoo_dir)
        if core_source is not None:
            run_env = dict(os.environ)
            existing = run_env.get("PYTHONPATH", "")
            run_env["PYTHONPATH"] = str(core_source) + (os.pathsep + existing if existing else "")
            typer.secho(f"Loading Odoo core from {core_source} (via PYTHONPATH)", fg=typer.colors.CYAN)

        return run_with_db_lifecycle(argv, db_name_managed, env=run_env)

    finally:
        if cleanup and not keep_clone:
            cleanup()


def _resolve_addons_path(
    base: Path | None,
    addon_paths: list[Path],
    extra: list[str] | None = None,
    *,
    odoo_dir: Path | None = None,
) -> list[str]:
    """Build the --addons-path list by delegating to odoo_addons_path.get_addons_path.

    Merges the base venv's recorded `addons_path`, `--addons-path` entries, and each addon's
    parent directory, then resolves them with `codebase=None` so the process CWD can never
    leak into the result. An explicit `--odoo-dir` overrides the venv's recorded `odoo_dir`.
    """
    stored: list[str] = []
    config_odoo_dir: Path | None = None
    if base is not None:
        with contextlib.suppress(FileNotFoundError):
            args, _, _, _ = read_venv_config(base)
            stored_val = args.get("addons_path", "")
            if stored_val:
                stored = [p for p in str(stored_val).split(",") if p]
            odoo_dir_str = args.get("odoo_dir", "")
            if odoo_dir_str and isinstance(odoo_dir_str, str):
                config_odoo_dir = Path(odoo_dir_str)

    effective_odoo_dir = odoo_dir or config_odoo_dir
    addons_dirs = [Path(p) for p in stored] + [Path(p) for p in (extra or [])] + [p.parent for p in addon_paths]

    result = get_addons_path(codebase=None, addons_dir=addons_dirs, odoo_dir=effective_odoo_dir)
    return [p for p in result.split(",") if p]


def _build_db_and_argv(
    target: Path,
    addon_paths: list[Path],
    addons_path_parts: list[str],
    database: str | None,
    extra_args: list[str],
    *,
    series: str,
) -> tuple["str | None", list[str]]:
    """Determine DB name and build the Odoo argv. Returns (managed_db_name, argv)."""
    if user_supplied_db(extra_args):
        db_for_argv = _extract_db_from_args(extra_args) or "odoo"
        return None, build_odoo_argv(target, addon_paths, addons_path_parts, db_for_argv, extra_args, series=series)

    if database:
        return None, build_odoo_argv(target, addon_paths, addons_path_parts, database, extra_args, series=series)

    db_name = make_ephemeral_db_name([p.name for p in addon_paths])
    return db_name, build_odoo_argv(target, addon_paths, addons_path_parts, db_name, extra_args, series=series)


def _extract_db_from_args(extra_args: list[str]) -> str | None:
    """Extract the -d / --database value from extra_args if present."""
    for i, arg in enumerate(extra_args):
        if arg in ("-d", "--database") and i + 1 < len(extra_args):
            return extra_args[i + 1]
        if arg.startswith("--database="):
            return arg.split("=", 1)[1]
    return None
