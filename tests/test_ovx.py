"""Unit tests for ovx: addon series detection, venv resolution, clone, dep check, argv, DB naming."""

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from odoo_venv.cli.ovx_cmd import app
from odoo_venv.exceptions import (
    ConflictingOdooSeriesError,
    FreshVenvRequiresVenvDirError,
    NonInteractiveVenvCreationError,
    OdooDirNotFoundError,
    OdooSeriesUndeterminedError,
    VenvCreationRequiresOdooDirError,
)
from odoo_venv.ovx import (
    _core_source_override,
    _resolve_addons_path,
    _resolve_series,
    build_odoo_argv,
    make_ephemeral_db_name,
    run_ovx,
    run_with_db_lifecycle,
    user_supplied_db,
)
from odoo_venv.ovx_resolver import (
    ResolvedVenv,
    clone_venv,
    collect_ext_deps,
    install_python_deps,
    missing_python_deps,
    resolve_base_venv,
)
from odoo_venv.utils import write_venv_config


class TestGetAddonSeries:
    def test_missing_manifest(self, tmp_path):
        from odoo_venv.exceptions import OdooVenvError
        from odoo_venv.ovx_resolver import get_addon_series

        addon = tmp_path / "my_addon"
        addon.mkdir()
        with pytest.raises(OdooVenvError, match=r"__manifest__\.py"):
            get_addon_series(addon)

    def test_not_a_directory(self, tmp_path):
        from odoo_venv.exceptions import OdooVenvError
        from odoo_venv.ovx_resolver import get_addon_series

        fake_file = tmp_path / "not_a_dir"
        fake_file.write_text("x")
        with pytest.raises(OdooVenvError, match="not a directory"):
            get_addon_series(fake_file)


# ---------------------------------------------------------------------------
# resolve_base_venv
# ---------------------------------------------------------------------------


def _make_venv(path: Path, odoo_version: str) -> Path:
    """Create a minimal fake odoo-venv directory."""
    path.mkdir(parents=True, exist_ok=True)
    write_venv_config(path, {"python_version": "3.10"}, odoo_version=odoo_version)
    return path


class TestResolveBaseVenv:
    def test_explicit_venv_exists(self, tmp_path):
        venv = _make_venv(tmp_path / ".venv", "19.0")
        resolved = resolve_base_venv(venv_dir=venv, odoo_dir=None)
        assert resolved.path == venv
        assert resolved.fresh is False
        assert resolved.source == "explicit"

    def test_venv_dir_missing_is_fresh(self, tmp_path):
        missing = tmp_path / ".venv"
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        resolved = resolve_base_venv(venv_dir=missing, odoo_dir=odoo_dir)
        assert resolved.path is None
        assert resolved.fresh is True
        assert resolved.source == "fresh"

    def test_no_venv_dir_is_fresh(self, tmp_path):
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        resolved = resolve_base_venv(venv_dir=None, odoo_dir=odoo_dir)
        assert resolved.path is None
        assert resolved.fresh is True
        assert resolved.source == "fresh"

    def test_resolution_independent_of_cwd(self, tmp_path, monkeypatch):
        venv = _make_venv(tmp_path / ".venv", "19.0")
        monkeypatch.chdir(tmp_path.parent)
        resolved = resolve_base_venv(venv_dir=venv, odoo_dir=None)
        assert resolved.path == venv
        assert resolved.source == "explicit"


class TestResolveSeries:
    """_resolve_series must fail fast the moment any two sources disagree."""

    def _make_addon(self, tmp_path, name="my_addon", version="17.0.1.0.0"):
        addon = tmp_path / name
        addon.mkdir()
        manifest: dict[str, object] = {"name": name}
        if version is not None:
            manifest["version"] = version
        (addon / "__manifest__.py").write_text(repr(manifest))
        return addon

    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="18.0")
    def test_odoo_dir_conflicts_with_addon_manifest(self, mock_release, tmp_path):
        addon = self._make_addon(tmp_path, version="17.0.1.0.0")
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()

        with pytest.raises(ConflictingOdooSeriesError) as exc:
            _resolve_series([addon], odoo_dir=odoo_dir, venv_dir=None, venv_meta=None)
        assert "18.0" in str(exc.value)
        assert "17.0" in str(exc.value)

    def test_missing_odoo_dir_reported_as_not_found(self, tmp_path):
        addon = self._make_addon(tmp_path)

        with pytest.raises(OdooDirNotFoundError):
            _resolve_series([addon], odoo_dir=tmp_path / "nope", venv_dir=None, venv_meta=None)

    def test_venv_meta_conflicts_with_odoo_dir(self, tmp_path):
        addon = self._make_addon(tmp_path, version="17.0.1.0.0")
        venv_dir = tmp_path / ".venv"

        with pytest.raises(ConflictingOdooSeriesError) as exc:
            _resolve_series(
                [addon],
                odoo_dir=None,
                venv_dir=venv_dir,
                venv_meta={"odoo_version": "18.0"},
            )
        assert "18.0" in str(exc.value)
        assert "17.0" in str(exc.value)

    def test_two_addons_with_different_series_conflict(self, tmp_path):
        addon_a = self._make_addon(tmp_path, name="addon_a", version="17.0.1.0.0")
        addon_b = self._make_addon(tmp_path, name="addon_b", version="18.0.1.0.0")

        with pytest.raises(ConflictingOdooSeriesError) as exc:
            _resolve_series([addon_a, addon_b], odoo_dir=None, venv_dir=None, venv_meta=None)
        assert str(addon_a) in str(exc.value)
        assert str(addon_b) in str(exc.value)

    def test_no_source_declares_a_series(self, tmp_path):
        addon = self._make_addon(tmp_path, version=None)

        with pytest.raises(OdooSeriesUndeterminedError):
            _resolve_series([addon], odoo_dir=None, venv_dir=None, venv_meta=None)

    def test_fresh_venv_dir_without_odoo_dir_requires_odoo_dir(self, tmp_path):
        addon = self._make_addon(tmp_path, version="17.0.1.0.0")
        venv_dir = tmp_path / ".venv"  # does not exist -> venv_meta is None upstream

        with pytest.raises(VenvCreationRequiresOdooDirError):
            _resolve_series([addon], odoo_dir=None, venv_dir=venv_dir, venv_meta=None)

    def test_agreeing_sources_resolve_to_shared_series(self, tmp_path):
        addon = self._make_addon(tmp_path, version="17.0.1.0.0")
        venv_dir = _make_venv(tmp_path / ".venv", "17.0")

        series = _resolve_series(
            [addon],
            odoo_dir=None,
            venv_dir=venv_dir,
            venv_meta={"odoo_version": "17.0"},
        )
        assert series == "17.0"


class TestRunOvxSeriesConflict:
    """End-to-end: run_ovx must fail fast on series disagreement before touching any venv."""

    @patch("odoo_venv.ovx.create_and_register_venv")
    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="18.0")
    def test_conflicting_series_aborts_before_venv_creation(self, mock_release, mock_create_venv, tmp_path):
        addon = tmp_path / "my_addon"
        addon.mkdir()
        (addon / "__manifest__.py").write_text(repr({"name": "T", "version": "17.0.1.0.0"}))
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        venv_dir = tmp_path / "new_venv"

        with pytest.raises(ConflictingOdooSeriesError):
            run_ovx(
                [addon],
                venv_dir=venv_dir,
                odoo_dir=odoo_dir,
                database="testdb",
                keep_clone=False,
                extra_args=[],
            )
        mock_create_venv.assert_not_called()
        assert not venv_dir.exists()


# ---------------------------------------------------------------------------
# clone_venv (filesystem-level; no real Python venv needed)
# ---------------------------------------------------------------------------


class TestCloneVenv:
    def test_clone_produces_copy(self, tmp_path):
        base = tmp_path / "base_venv"
        base.mkdir()
        (base / "pyvenv.cfg").write_text("home = /usr/bin\nprompt = base\n")
        (base / "bin").mkdir()
        (base / "bin" / "python").write_text("#!/bin/python\n")

        clone_dir, cleanup = clone_venv(base)
        try:
            assert (clone_dir / "pyvenv.cfg").exists()
            assert (clone_dir / "bin" / "python").exists()
        finally:
            cleanup()

    def test_clone_does_not_mutate_base(self, tmp_path):
        base = tmp_path / "base_venv"
        base.mkdir()
        (base / "pyvenv.cfg").write_text("home = /usr/bin\n")
        original_content = (base / "pyvenv.cfg").read_text()

        clone_dir, cleanup = clone_venv(base)
        try:
            # Mutate the clone
            (clone_dir / "pyvenv.cfg").write_text("home = /mutated\n")
            # Base must be unchanged
            assert (base / "pyvenv.cfg").read_text() == original_content
        finally:
            cleanup()

    def test_clone_patches_pyvenv_cfg(self, tmp_path):
        base = tmp_path / "base_venv"
        base.mkdir()
        (base / "pyvenv.cfg").write_text("home = /usr/bin\nprompt = base_venv\n")

        clone_dir, cleanup = clone_venv(base)
        try:
            cfg = (clone_dir / "pyvenv.cfg").read_text()
            # prompt should be updated to clone dir name, not base name
            assert "base_venv" not in cfg or str(clone_dir.name) in cfg
        finally:
            cleanup()


# ---------------------------------------------------------------------------
# missing_python_deps / install_python_deps
# ---------------------------------------------------------------------------


class TestMissingPythonDeps:
    @patch("odoo_venv.ovx_resolver._freeze_venv", return_value={"requests": "2.31.0"})
    def test_reports_absent_package(self, mock_freeze, tmp_path):
        missing = missing_python_deps(tmp_path, ["requests", "fakepkg"])

        assert missing == ["fakepkg"]

    @patch("odoo_venv.ovx_resolver._freeze_venv", return_value={"requests": "2.31.0", "fakepkg": "1.0"})
    def test_reports_nothing_when_all_present(self, mock_freeze, tmp_path):
        missing = missing_python_deps(tmp_path, ["requests", "fakepkg"])

        assert missing == []

    @patch("odoo_venv.ovx_resolver._freeze_venv")
    def test_empty_deps_skips_freeze(self, mock_freeze, tmp_path):
        missing = missing_python_deps(tmp_path, [])

        assert missing == []
        mock_freeze.assert_not_called()


def _write_module(addons_dir: Path, name: str, **manifest) -> Path:
    module = addons_dir / name
    module.mkdir(parents=True)
    (module / "__manifest__.py").write_text(repr({"name": name, **manifest}), encoding="utf-8")
    return module


def _python(*deps: str) -> dict:
    return {"python": list(deps)}


class TestCollectExtDeps:
    def test_reads_requested_addon_and_translates_import_names(self, tmp_path):
        addon = _write_module(tmp_path, "my_mod", external_dependencies=_python("ldap", "paramiko<4"))

        assert collect_ext_deps([addon], [tmp_path]) == ["python-ldap", "paramiko<4"]

    def test_follows_depends(self, tmp_path):
        core = tmp_path / "core"
        _write_module(core, "account_peppol", external_dependencies=_python("phonenumbers"))
        _write_module(core, "l10n_fr", depends=["account_peppol"])
        _write_module(core, "unrelated", external_dependencies=_python("unrelated"))
        addon = _write_module(tmp_path / "custom", "l10n_fr_pdp", depends=["l10n_fr", "not_there"])

        assert collect_ext_deps([addon], [core, tmp_path / "custom"]) == ["phonenumbers"]

    def test_follows_auto_install(self, tmp_path):
        """A list names the triggers; True means all of depends. Both can chain."""
        core = tmp_path / "core"
        _write_module(core, "ubl")
        _write_module(core, "proxy", external_dependencies=_python("cryptography"))
        _write_module(
            core,
            "peppol",
            depends=["ubl", "proxy"],
            auto_install=["ubl"],
            external_dependencies=_python("phonenumbers"),
        )
        _write_module(core, "chained", depends=["peppol"], auto_install=True, external_dependencies=_python("chained"))
        _write_module(core, "no", depends=["ubl", "absent"], auto_install=True, external_dependencies=_python("no"))
        addon = _write_module(tmp_path / "custom", "my_mod", depends=["ubl"])

        assert collect_ext_deps([addon], [core]) == ["phonenumbers", "cryptography", "chained"]

    def test_follows_auto_install_when_last_dependency_is_unknown(self, tmp_path):
        _write_module(tmp_path, "auto", depends=["my_mod"], auto_install=True, external_dependencies=_python("pkg"))
        addon = _write_module(tmp_path, "my_mod", depends=["not_there"])

        assert collect_ext_deps([addon], [tmp_path]) == ["pkg"]

    def test_depends_cycle_terminates(self, tmp_path):
        a = _write_module(tmp_path, "a", depends=["b"])
        _write_module(tmp_path, "b", depends=["a"], external_dependencies=_python("pkg"))

        assert collect_ext_deps([a], [tmp_path]) == ["pkg"]

    def test_requested_addon_wins_over_same_name_in_addons_dirs(self, tmp_path):
        _write_module(tmp_path / "core", "my_mod", external_dependencies=_python("old"))
        addon = _write_module(tmp_path / "custom", "my_mod", external_dependencies=_python("new"))

        assert collect_ext_deps([addon], [tmp_path / "core", tmp_path / "custom"]) == ["new"]

    def test_unreadable_manifest_fails_only_for_requested_addon(self, tmp_path):
        addon = _write_module(tmp_path, "my_mod", external_dependencies=_python("pkg"))
        broken = _write_module(tmp_path, "broken")
        (broken / "__manifest__.py").write_text("{", encoding="utf-8")

        assert collect_ext_deps([addon], [tmp_path]) == ["pkg"]
        with pytest.raises(SyntaxError):
            collect_ext_deps([broken], [tmp_path])


class TestInstallPythonDeps:
    @pytest.mark.parametrize(
        ("packages", "expected"),
        [
            (["google-auth"], {"cryptography==3.4.8", "python-dateutil==2.5.3", "lxml==4.9.3"}),
            # requested with a specifier: free to change
            (["lxml>=5"], {"cryptography==3.4.8", "python-dateutil==2.5.3"}),
            # known transitive conflict, as in `odoo-venv create`
            (["pandas"], {"cryptography==3.4.8", "lxml==4.9.3"}),
        ],
    )
    def test_installed_packages_are_constrained(self, tmp_path, packages, expected):
        freeze = {"cryptography": "3.4.8", "python-dateutil": "2.5.3", "lxml": "4.9.3"}
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["constraints"] = Path(cmd[cmd.index("--constraint") + 1]).read_text(encoding="utf-8")

        with (
            patch("odoo_venv.ovx_resolver._freeze_venv", return_value=freeze),
            patch("odoo_venv.ovx_resolver.subprocess.run", side_effect=fake_run),
        ):
            install_python_deps(tmp_path, packages)

        assert set(captured["constraints"].splitlines()) == expected
        assert captured["cmd"][-len(packages) :] == packages

    @patch("odoo_venv.ovx_resolver.subprocess.run")
    def test_no_packages_skips_subprocess(self, mock_run, tmp_path):
        install_python_deps(tmp_path, [])

        mock_run.assert_not_called()


# ---------------------------------------------------------------------------
# _core_source_override
# ---------------------------------------------------------------------------


class TestCoreSourceOverride:
    def test_none_when_no_odoo_dir(self, tmp_path):
        assert _core_source_override(tmp_path / "venv", None) is None

    def test_none_when_matches_venv_recorded_dir(self, tmp_path):
        venv = tmp_path / "venv"
        venv.mkdir()
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        write_venv_config(venv, {"odoo_dir": str(odoo_dir)}, odoo_version="16.0")
        assert _core_source_override(venv, odoo_dir) is None

    def test_returns_dir_when_differs_from_venv(self, tmp_path):
        venv = tmp_path / "venv"
        venv.mkdir()
        shared = tmp_path / "shared"
        shared.mkdir()
        case = tmp_path / "case"
        case.mkdir()
        write_venv_config(venv, {"odoo_dir": str(shared)}, odoo_version="16.0")
        assert _core_source_override(venv, case) == case.resolve()

    def test_returns_dir_when_venv_has_no_config(self, tmp_path):
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        assert _core_source_override(tmp_path / "venv", odoo_dir) == odoo_dir.resolve()


# ---------------------------------------------------------------------------
# build_odoo_argv
# ---------------------------------------------------------------------------


class TestBuildOdooArgv:
    def test_basic_argv(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        addons_path = [str(addon.parent)]
        db = "testdb"

        argv = build_odoo_argv(venv, [addon], addons_path, db, extra_args=[], series="17.0")
        assert str(venv / "bin" / "python") == argv[0]
        assert "-m" in argv
        assert "odoo" in argv
        assert "-i" in argv
        idx = argv.index("-i")
        assert argv[idx + 1] == "my_addon"
        assert "--addons-path" in argv
        assert "-d" in argv
        idx_d = argv.index("-d")
        assert argv[idx_d + 1] == db

    def test_console_script_runs_under_venv_python(self, tmp_path):
        # The `odoo` console script (editable install provides it on every series)
        # is preferred: `python -m odoo` needs odoo/__main__.py, only on 17.0+.
        # Its shebang is an absolute path to the *base* venv's python, and
        # clone_venv does not rewrite it, so exec'ing the script directly from a
        # clone would ignore the clone's site-packages. argv[0] must be the
        # venv's own python, with the script passed as its argument.
        venv = tmp_path / "venv"
        (venv / "bin").mkdir(parents=True)
        odoo_script = venv / "bin" / "odoo"
        odoo_script.write_text("#!/some/other/base/bin/python\n")
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=[], series="16.0")
        assert argv[:2] == [str(venv / "bin" / "python"), str(odoo_script)]
        assert "-m" not in argv

    def test_falls_back_to_dash_m_without_console_script(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=[], series="16.0")
        assert argv[:3] == [str(venv / "bin" / "python"), "-m", "odoo"]

    def test_extra_args_appended(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=["--log-level=debug"], series="17.0")
        assert "--log-level=debug" in argv

    def test_crons_disabled_by_default(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=[], series="17.0")
        assert "--max-cron-threads=0" in argv

    def test_user_max_cron_threads_comes_after_default(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=["--max-cron-threads=2"], series="17.0")
        assert argv.index("--max-cron-threads=2") > argv.index("--max-cron-threads=0")

    def test_binds_localhost_by_default(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=[], series="17.0")
        assert "--http-interface=127.0.0.1" in argv

    def test_user_http_interface_comes_after_default(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=["--http-interface=0.0.0.0"], series="17.0")
        assert argv.index("--http-interface=0.0.0.0") > argv.index("--http-interface=127.0.0.1")

    def test_loads_demo_data_up_to_18(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=[], series="18.0")
        assert "--without-demo=" in argv
        assert "--with-demo" not in argv

    def test_loads_demo_data_from_19(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=[], series="19.0")
        assert "--with-demo" in argv
        assert not any(a.startswith("--without-demo") for a in argv)

    def test_user_without_demo_comes_after_default(self, tmp_path):
        venv = tmp_path / "venv"
        addon = tmp_path / "my_addon"
        argv = build_odoo_argv(venv, [addon], [], "testdb", extra_args=["--without-demo"], series="19.0")
        assert argv.index("--without-demo") > argv.index("--with-demo")

    def test_two_module_argv(self, tmp_path):
        venv = tmp_path / "venv"
        parent_a = tmp_path / "src_a"
        parent_b = tmp_path / "src_b"
        addon_a = parent_a / "mod_a"
        addon_b = parent_b / "mod_b"
        addons_path = [str(parent_a), str(parent_b)]

        argv = build_odoo_argv(venv, [addon_a, addon_b], addons_path, "testdb", extra_args=[], series="17.0")
        idx_i = argv.index("-i")
        assert argv[idx_i + 1] == "mod_a,mod_b"
        idx_ap = argv.index("--addons-path")
        assert str(parent_a) in argv[idx_ap + 1]
        assert str(parent_b) in argv[idx_ap + 1]

    def test_user_dash_d_in_extras_detected(self, tmp_path):
        extra_args = ["-d", "mydb"]
        assert user_supplied_db(extra_args) is True

    def test_user_database_in_extras_detected(self, tmp_path):
        assert user_supplied_db(["--database", "mydb"]) is True
        assert user_supplied_db(["--log-level=debug"]) is False


# ---------------------------------------------------------------------------
# make_ephemeral_db_name
# ---------------------------------------------------------------------------


class TestMakeEphemeralDbName:
    def test_max_length(self):
        name = make_ephemeral_db_name(["a" * 100])
        assert len(name) <= 63

    def test_uniqueness(self):
        names = {make_ephemeral_db_name(["addon"]) for _ in range(10)}
        assert len(names) == 10

    def test_multi_module_joined(self):
        name = make_ephemeral_db_name(["mod_a", "mod_b"])
        assert re.match(r"^ovx_mod_a_mod_b_[0-9a-f]{8}$", name), name

    def test_length_cap_multi_module(self):
        long_names = ["a" * 30, "b" * 30]
        name = make_ephemeral_db_name(long_names)
        assert len(name) <= 63
        assert re.match(r"^ovx_[a-z0-9_]+_[0-9a-f]{8}$", name), name

    def test_single_module(self):
        name = make_ephemeral_db_name(["my_addon"])
        assert re.match(r"^ovx_my_addon_[0-9a-f]{8}$", name), name


# ---------------------------------------------------------------------------
# run_with_db_lifecycle
# ---------------------------------------------------------------------------


class FakePopen:
    def __init__(self, returncode=0):
        self._rc = returncode

    def wait(self):
        return self._rc

    def send_signal(self, sig):
        pass


class TestRunWithDbLifecycle:
    @patch("odoo_venv.ovx.subprocess.run")
    @patch("odoo_venv.ovx.subprocess.Popen")
    def test_ephemeral_db_dropped_on_clean_exit(self, mock_popen, mock_run):
        mock_popen.return_value = FakePopen(0)
        mock_run.return_value = MagicMock(returncode=0)

        rc = run_with_db_lifecycle(["fake_odoo", "-d", "ovx_test_abc12345"], db_name="ovx_test_abc12345")

        assert rc == 0
        drop_calls = [c for c in mock_run.call_args_list if "dropdb" in str(c) or "DROP" in str(c)]
        assert len(drop_calls) >= 1

    @patch("odoo_venv.ovx.subprocess.run")
    @patch("odoo_venv.ovx.subprocess.Popen")
    def test_user_supplied_db_not_dropped(self, mock_popen, mock_run):
        mock_popen.return_value = FakePopen(0)
        mock_run.return_value = MagicMock(returncode=0)

        rc = run_with_db_lifecycle(["fake_odoo", "-d", "mydb"], db_name=None)

        assert rc == 0
        drop_calls = [c for c in mock_run.call_args_list if "dropdb" in str(c) or "DROP" in str(c)]
        assert len(drop_calls) == 0

    @patch("odoo_venv.ovx.subprocess.run")
    @patch("odoo_venv.ovx.subprocess.Popen")
    def test_nonzero_exit_still_drops(self, mock_popen, mock_run):
        mock_popen.return_value = FakePopen(1)
        mock_run.return_value = MagicMock(returncode=0)

        rc = run_with_db_lifecycle(["fake_odoo", "-d", "ovx_test_abc12345"], db_name="ovx_test_abc12345")

        assert rc == 1
        drop_calls = [c for c in mock_run.call_args_list if "dropdb" in str(c) or "DROP" in str(c)]
        assert len(drop_calls) >= 1


# ---------------------------------------------------------------------------
# _resolve_addons_path with extra paths
# ---------------------------------------------------------------------------


class TestResolveAddonsPath:
    def test_merges_stored_extra_and_addon_parents(self, tmp_path):
        venv = tmp_path / "venv"
        venv.mkdir()
        stored_repo = tmp_path / "stored_repo"
        (stored_repo / "mod_stored").mkdir(parents=True)
        (stored_repo / "mod_stored" / "__manifest__.py").write_text("{}")
        write_venv_config(venv, {"addons_path": str(stored_repo)}, odoo_version="17.0")

        extra_repo = tmp_path / "extra_repo"
        (extra_repo / "mod_extra").mkdir(parents=True)
        (extra_repo / "mod_extra" / "__manifest__.py").write_text("{}")

        addon_parent = tmp_path / "addons_parent"
        addon = addon_parent / "my_addon"
        addon.mkdir(parents=True)
        (addon / "__manifest__.py").write_text("{}")

        result = _resolve_addons_path(venv, [addon], extra=[str(extra_repo)])

        assert str(stored_repo.resolve()) in result
        assert str(extra_repo.resolve()) in result
        assert str(addon_parent.resolve()) in result

    def test_dedups_shared_parent(self, tmp_path):
        venv = tmp_path / "venv"
        venv.mkdir()
        write_venv_config(venv, {}, odoo_version="17.0")

        shared = tmp_path / "addons"
        addon_a = shared / "mod_a"
        addon_b = shared / "mod_b"
        addon_a.mkdir(parents=True)
        addon_b.mkdir(parents=True)
        (addon_a / "__manifest__.py").write_text("{}")
        (addon_b / "__manifest__.py").write_text("{}")

        result = _resolve_addons_path(venv, [addon_a, addon_b], extra=[str(shared)])
        assert result.count(str(shared.resolve())) == 1

    def test_missing_venv_config_degrades_gracefully(self, tmp_path):
        missing_venv = tmp_path / "no_such_venv"
        addon_parent = tmp_path / "addons_parent"
        addon = addon_parent / "my_addon"
        addon.mkdir(parents=True)
        (addon / "__manifest__.py").write_text("{}")

        result = _resolve_addons_path(missing_venv, [addon])
        assert str(addon_parent.resolve()) in result

    def test_odoo_dir_core_addons_present_and_first(self, tmp_path):
        venv = tmp_path / "venv"
        venv.mkdir()
        write_venv_config(venv, {}, odoo_version="17.0")

        odoo_dir = tmp_path / "odoo"
        (odoo_dir / "addons").mkdir(parents=True)

        addon_parent = tmp_path / "addons_parent"
        addon = addon_parent / "my_addon"
        addon.mkdir(parents=True)
        (addon / "__manifest__.py").write_text("{}")

        result = _resolve_addons_path(venv, [addon], odoo_dir=odoo_dir)
        core = str((odoo_dir / "addons").resolve())
        assert core in result
        assert result.index(core) < result.index(str(addon_parent.resolve()))

    def test_explicit_odoo_dir_overrides_stored_config(self, tmp_path):
        stored_odoo = tmp_path / "stored_odoo"
        (stored_odoo / "addons").mkdir(parents=True)
        explicit_odoo = tmp_path / "explicit_odoo"
        (explicit_odoo / "addons").mkdir(parents=True)

        venv = tmp_path / "venv"
        venv.mkdir()
        write_venv_config(venv, {"odoo_dir": str(stored_odoo)}, odoo_version="17.0")

        addon = tmp_path / "my_addon"
        addon.mkdir()
        (addon / "__manifest__.py").write_text("{}")

        result = _resolve_addons_path(venv, [addon], odoo_dir=explicit_odoo)
        assert str((explicit_odoo / "addons").resolve()) in result
        assert str((stored_odoo / "addons").resolve()) not in result

    def test_result_independent_of_cwd(self, tmp_path, monkeypatch):
        venv = tmp_path / "venv"
        venv.mkdir()
        write_venv_config(venv, {}, odoo_version="17.0")

        addon_parent = tmp_path / "addons_parent"
        addon = addon_parent / "my_addon"
        addon.mkdir(parents=True)
        (addon / "__manifest__.py").write_text("{}")

        monkeypatch.chdir(tmp_path)
        result_a = _resolve_addons_path(venv, [addon])
        monkeypatch.chdir(tmp_path.parent)
        result_b = _resolve_addons_path(venv, [addon])
        assert result_a == result_b


# ---------------------------------------------------------------------------
# run_ovx with addons_path forwarding
# ---------------------------------------------------------------------------


class TestRunOvxAddonsPath:
    @patch("odoo_venv.ovx._resolve_addons_path")
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.missing_python_deps", return_value=[])
    @patch("odoo_venv.ovx.clone_venv")
    @patch("odoo_venv.ovx.resolve_base_venv")
    @patch("odoo_venv.ovx.get_addon_series", return_value="17.0")
    def test_extra_addons_appear_in_argv(
        self,
        mock_series,
        mock_resolve,
        mock_clone,
        mock_missing,
        mock_run,
        mock_addons_path,
        tmp_path,
    ):
        venv = tmp_path / "venv"
        venv.mkdir()
        (venv / "bin").mkdir()
        (venv / "bin" / "python").write_text("#!/bin/python")
        write_venv_config(venv, {}, odoo_version="17.0")

        addon = tmp_path / "my_addon"
        addon.mkdir()
        (addon / "__manifest__.py").write_text('{"name": "T", "version": "17.0.1.0.0"}')

        mock_resolve.return_value = ResolvedVenv(path=venv, fresh=False, source="explicit")
        mock_clone.return_value = (venv, lambda: None)
        mock_addons_path.return_value = ["/extra/path"]

        run_ovx(
            [addon],
            venv_dir=venv,
            odoo_dir=None,
            database="testdb",
            keep_clone=False,
            extra_args=[],
            addons_path=["/extra/path"],
        )

        mock_addons_path.assert_called_once_with(venv, [addon], ["/extra/path"], odoo_dir=None)
        called_argv = mock_run.call_args[0][0]
        addons_path_val = called_argv[called_argv.index("--addons-path") + 1]
        assert "/extra/path" in addons_path_val

    @patch("odoo_venv.ovx._confirm_venv_creation", return_value=True)
    @patch("odoo_venv.ovx.create_and_register_venv")
    @patch("odoo_venv.ovx.resolve_common_preset", return_value=None)
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.resolve_base_venv")
    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="17.0")
    @patch("odoo_venv.ovx.get_addon_series", return_value="17.0")
    def test_fresh_venv_receives_all_addons_paths(
        self,
        mock_series,
        mock_release_version,
        mock_resolve,
        mock_run,
        mock_preset,
        mock_create_venv,
        mock_confirm,
        tmp_path,
    ):
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        addon = tmp_path / "my_addon"
        addon.mkdir()
        (addon / "__manifest__.py").write_text('{"name": "T", "version": "17.0.1.0.0"}')

        fresh_venv = tmp_path / "fresh_venv"

        def fake_create_venv(**kwargs):
            (fresh_venv / "bin").mkdir(parents=True, exist_ok=True)
            (fresh_venv / "bin" / "python").write_text("#!/bin/python")
            return fresh_venv

        mock_create_venv.side_effect = fake_create_venv
        mock_resolve.return_value = ResolvedVenv(path=None, fresh=True, source="fresh")
        mock_run.return_value = 0

        run_ovx(
            [addon],
            venv_dir=fresh_venv,
            odoo_dir=odoo_dir,
            database="testdb",
            keep_clone=True,
            extra_args=[],
            addons_path=["/oca/path"],
        )

        call_kwargs = mock_create_venv.call_args[1]
        assert str(addon.parent) in call_kwargs["addons_paths"]
        assert "/oca/path" in call_kwargs["addons_paths"]

    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.missing_python_deps", return_value=[])
    @patch("odoo_venv.ovx.clone_venv")
    @patch("odoo_venv.ovx.resolve_base_venv")
    @patch("odoo_venv.ovx.get_addon_series", return_value="17.0")
    def test_deps_union_called_once(
        self,
        mock_series,
        mock_resolve,
        mock_clone,
        mock_missing,
        mock_run,
        tmp_path,
    ):
        venv = tmp_path / "venv"
        venv.mkdir()
        (venv / "bin").mkdir()
        (venv / "bin" / "python").write_text("#!/bin/python")
        write_venv_config(venv, {}, odoo_version="17.0")

        addon_a = tmp_path / "mod_a"
        addon_a.mkdir()
        (addon_a / "__manifest__.py").write_text(
            '{"name": "A", "version": "17.0.1.0.0", "external_dependencies": {"python": ["requests", "lxml"]}}'
        )
        addon_b = tmp_path / "mod_b"
        addon_b.mkdir()
        (addon_b / "__manifest__.py").write_text(
            '{"name": "B", "version": "17.0.1.0.0", "external_dependencies": {"python": ["lxml", "Pillow"]}}'
        )

        mock_resolve.return_value = ResolvedVenv(path=venv, fresh=False, source="explicit")
        mock_clone.return_value = (venv, lambda: None)

        run_ovx(
            [addon_a, addon_b],
            venv_dir=venv,
            odoo_dir=None,
            database="testdb",
            keep_clone=False,
            extra_args=[],
        )

        mock_missing.assert_called_once()
        assert mock_missing.call_args[0][1] == ["requests", "lxml", "Pillow"]


class TestRunOvxFastPath:
    def _make_venv(self, tmp_path, name="venv"):
        venv = tmp_path / name
        venv.mkdir()
        (venv / "bin").mkdir()
        (venv / "bin" / "python").write_text("#!/bin/python")
        write_venv_config(venv, {}, odoo_version="17.0")
        return venv

    def _make_addon(self, tmp_path, deps=None):
        addon = tmp_path / "my_addon"
        addon.mkdir()
        manifest: dict[str, object] = {"name": "T", "version": "17.0.1.0.0"}
        if deps:
            manifest["external_dependencies"] = {"python": deps}
        (addon / "__manifest__.py").write_text(repr(manifest))
        return addon

    @patch("odoo_venv.ovx._resolve_addons_path", return_value=[])
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.missing_python_deps", return_value=[])
    @patch("odoo_venv.ovx.install_python_deps")
    @patch("odoo_venv.ovx.clone_venv")
    @patch("odoo_venv.ovx.resolve_base_venv")
    @patch("odoo_venv.ovx.get_addon_series", return_value="17.0")
    def test_no_clone_when_nothing_missing(
        self,
        mock_series,
        mock_resolve,
        mock_clone,
        mock_install,
        mock_missing,
        mock_run,
        mock_addons_path,
        tmp_path,
    ):
        venv = self._make_venv(tmp_path)
        addon = self._make_addon(tmp_path)
        mock_resolve.return_value = ResolvedVenv(path=venv, fresh=False, source="explicit")

        run_ovx(
            [addon],
            venv_dir=venv,
            odoo_dir=None,
            database="testdb",
            keep_clone=False,
            extra_args=[],
        )

        mock_clone.assert_not_called()
        mock_install.assert_not_called()
        called_argv = mock_run.call_args[0][0]
        assert called_argv[0] == str(venv / "bin" / "python")

    @patch("odoo_venv.ovx._resolve_addons_path", return_value=[])
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.missing_python_deps", return_value=["fakepkg"])
    @patch("odoo_venv.ovx.install_python_deps")
    @patch("odoo_venv.ovx.clone_venv")
    @patch("odoo_venv.ovx.resolve_base_venv")
    @patch("odoo_venv.ovx.get_addon_series", return_value="17.0")
    def test_clones_when_dep_missing(
        self,
        mock_series,
        mock_resolve,
        mock_clone,
        mock_install,
        mock_missing,
        mock_run,
        mock_addons_path,
        tmp_path,
    ):
        venv = self._make_venv(tmp_path)
        clone_dir = self._make_venv(tmp_path, name="clone")
        addon = self._make_addon(tmp_path, deps=["fakepkg"])
        mock_resolve.return_value = ResolvedVenv(path=venv, fresh=False, source="explicit")
        mock_clone.return_value = (clone_dir, lambda: None)

        run_ovx(
            [addon],
            venv_dir=venv,
            odoo_dir=None,
            database="testdb",
            keep_clone=False,
            extra_args=[],
        )

        mock_clone.assert_called_once_with(venv)
        mock_install.assert_called_once_with(clone_dir, ["fakepkg"])
        called_argv = mock_run.call_args[0][0]
        assert called_argv[0] == str(clone_dir / "bin" / "python")

    @patch("odoo_venv.ovx._resolve_addons_path", return_value=[])
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx_resolver._freeze_venv")
    @patch("odoo_venv.ovx.clone_venv")
    @patch("odoo_venv.ovx.resolve_base_venv")
    @patch("odoo_venv.ovx.get_addon_series", return_value="17.0")
    def test_no_declared_deps_never_freezes(
        self,
        mock_series,
        mock_resolve,
        mock_clone,
        mock_freeze,
        mock_run,
        mock_addons_path,
        tmp_path,
    ):
        venv = self._make_venv(tmp_path)
        addon = self._make_addon(tmp_path)
        mock_resolve.return_value = ResolvedVenv(path=venv, fresh=False, source="explicit")

        run_ovx(
            [addon],
            venv_dir=venv,
            odoo_dir=None,
            database="testdb",
            keep_clone=False,
            extra_args=[],
        )

        mock_freeze.assert_not_called()
        mock_clone.assert_not_called()

    @patch("odoo_venv.ovx._resolve_addons_path", return_value=[])
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.missing_python_deps", return_value=[])
    @patch("odoo_venv.ovx.clone_venv")
    @patch("odoo_venv.ovx.resolve_base_venv")
    @patch("odoo_venv.ovx.get_addon_series", return_value="17.0")
    def test_keep_clone_prints_nothing_on_fast_path(
        self,
        mock_series,
        mock_resolve,
        mock_clone,
        mock_missing,
        mock_run,
        mock_addons_path,
        tmp_path,
        capsys,
    ):
        venv = self._make_venv(tmp_path)
        addon = self._make_addon(tmp_path)
        mock_resolve.return_value = ResolvedVenv(path=venv, fresh=False, source="explicit")

        run_ovx(
            [addon],
            venv_dir=venv,
            odoo_dir=None,
            database="testdb",
            keep_clone=True,
            extra_args=[],
        )

        captured = capsys.readouterr()
        assert "Clone kept at:" not in captured.out


class TestRunOvxFreshVenv:
    """No venv yet: ovx must ask, create a permanent venv, and keep addon deps out of it."""

    def _make_addon(self, tmp_path, deps=None):
        addon = tmp_path / "my_addon"
        addon.mkdir()
        manifest: dict[str, object] = {"name": "T", "version": "17.0.1.0.0"}
        if deps:
            manifest["external_dependencies"] = {"python": deps}
        (addon / "__manifest__.py").write_text(repr(manifest))
        return addon

    def _fake_creator(self, venv_dir):
        def fake_create_venv(**kwargs):
            (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            (venv_dir / "bin" / "python").write_text("#!/bin/python")
            return venv_dir

        return fake_create_venv

    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="17.0")
    def test_requires_venv_dir(self, mock_release, tmp_path):
        addon = self._make_addon(tmp_path)
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()

        with pytest.raises(FreshVenvRequiresVenvDirError):
            run_ovx(
                [addon],
                venv_dir=None,
                odoo_dir=odoo_dir,
                database="testdb",
                keep_clone=False,
                extra_args=[],
            )

    @patch("sys.stdin.isatty", return_value=False)
    @patch("odoo_venv.ovx.create_and_register_venv")
    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="17.0")
    def test_refuses_without_tty(self, mock_release, mock_create_venv, mock_isatty, tmp_path):
        addon = self._make_addon(tmp_path)
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()

        with pytest.raises(NonInteractiveVenvCreationError) as exc:
            run_ovx(
                [addon],
                venv_dir=tmp_path / "new_venv",
                odoo_dir=odoo_dir,
                database="testdb",
                keep_clone=False,
                extra_args=[],
            )
        assert f"--odoo-dir {odoo_dir}" in str(exc.value)
        mock_create_venv.assert_not_called()

    @patch("odoo_venv.ovx.typer.confirm", return_value=False)
    @patch("sys.stdin.isatty", return_value=True)
    @patch("odoo_venv.ovx.create_and_register_venv")
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="17.0")
    def test_decline_creates_nothing(
        self, mock_release, mock_run, mock_create_venv, mock_isatty, mock_confirm, tmp_path
    ):
        addon = self._make_addon(tmp_path)
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        venv_dir = tmp_path / "new_venv"

        rc = run_ovx(
            [addon],
            venv_dir=venv_dir,
            odoo_dir=odoo_dir,
            database="testdb",
            keep_clone=False,
            extra_args=[],
        )

        assert rc == 1
        mock_create_venv.assert_not_called()
        mock_run.assert_not_called()
        assert not venv_dir.exists()

    @patch("odoo_venv.ovx.tempfile.TemporaryDirectory")
    @patch("odoo_venv.ovx._resolve_addons_path", return_value=[])
    @patch("odoo_venv.ovx.resolve_common_preset", return_value=None)
    @patch("odoo_venv.ovx.typer.confirm", return_value=True)
    @patch("sys.stdin.isatty", return_value=True)
    @patch("odoo_venv.ovx.create_and_register_venv")
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="17.0")
    def test_base_venv_is_permanent_and_skips_addon_manifest_deps(
        self,
        mock_release,
        mock_run,
        mock_create_venv,
        mock_isatty,
        mock_confirm,
        mock_preset,
        mock_addons_path,
        mock_tempdir,
        tmp_path,
    ):
        addon = self._make_addon(tmp_path)
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        venv_dir = tmp_path / "new_venv"
        mock_create_venv.side_effect = self._fake_creator(venv_dir)

        run_ovx(
            [addon],
            venv_dir=venv_dir,
            odoo_dir=odoo_dir,
            database="testdb",
            keep_clone=False,
            extra_args=[],
        )

        kwargs = mock_create_venv.call_args[1]
        assert kwargs["install_addons_manifests_requirements"] is False
        assert kwargs["config_args"]["install_addons_manifests_requirements"] is False
        assert kwargs["venv_dir"] == str(venv_dir)
        # Permanent: created where the user asked, still on disk after the run, and no
        # throwaway TemporaryDirectory was ever allocated for it.
        assert venv_dir.is_dir()
        mock_tempdir.assert_not_called()
        # Odoo ran from the base venv itself, no clone needed for a dep-free addon.
        assert mock_run.call_args[0][0][0] == str(venv_dir / "bin" / "python")

    @patch("odoo_venv.ovx.install_python_deps")
    @patch("odoo_venv.ovx.clone_venv")
    @patch("odoo_venv.ovx.missing_python_deps", return_value=["fakepkg"])
    @patch("odoo_venv.ovx._resolve_addons_path", return_value=[])
    @patch("odoo_venv.ovx.resolve_common_preset", return_value=None)
    @patch("odoo_venv.ovx.typer.confirm", return_value=True)
    @patch("sys.stdin.isatty", return_value=True)
    @patch("odoo_venv.ovx.create_and_register_venv")
    @patch("odoo_venv.ovx.run_with_db_lifecycle", return_value=0)
    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="17.0")
    def test_addon_deps_land_in_clone_not_base(
        self,
        mock_release,
        mock_run,
        mock_create_venv,
        mock_isatty,
        mock_confirm,
        mock_preset,
        mock_addons_path,
        mock_missing,
        mock_clone,
        mock_install,
        tmp_path,
    ):
        addon = self._make_addon(tmp_path, deps=["fakepkg"])
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        venv_dir = tmp_path / "new_venv"
        mock_create_venv.side_effect = self._fake_creator(venv_dir)

        clone_dir = tmp_path / "clone"
        (clone_dir / "bin").mkdir(parents=True)
        (clone_dir / "bin" / "python").write_text("#!/bin/python")
        mock_clone.return_value = (clone_dir, lambda: None)

        run_ovx(
            [addon],
            venv_dir=venv_dir,
            odoo_dir=odoo_dir,
            database="testdb",
            keep_clone=False,
            extra_args=[],
        )

        # The freshly created base is checked for deps, then cloned; the install hits the clone.
        assert mock_missing.call_args[0][0] == venv_dir
        mock_clone.assert_called_once_with(venv_dir)
        mock_install.assert_called_once_with(clone_dir, ["fakepkg"])
        assert mock_run.call_args[0][0][0] == str(clone_dir / "bin" / "python")

    @patch("odoo_venv.ovx.resolve_common_preset", return_value=None)
    @patch("odoo_venv.ovx.typer.confirm", return_value=True)
    @patch("sys.stdin.isatty", return_value=True)
    @patch("odoo_venv.ovx.create_and_register_venv")
    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="17.0")
    def test_failed_creation_removes_partial_venv(
        self, mock_release, mock_create_venv, mock_isatty, mock_confirm, mock_preset, tmp_path
    ):
        addon = self._make_addon(tmp_path)
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        venv_dir = tmp_path / "new_venv"

        def half_build(**kwargs):
            (venv_dir / "bin").mkdir(parents=True)
            raise RuntimeError

        mock_create_venv.side_effect = half_build

        with pytest.raises(RuntimeError):
            run_ovx(
                [addon],
                venv_dir=venv_dir,
                odoo_dir=odoo_dir,
                database="testdb",
                keep_clone=False,
                extra_args=[],
            )

        # No rubble: the next run must be able to offer creation again instead of
        # failing on a venv with no .odoo-venv.toml.
        assert not venv_dir.exists()

    @patch("odoo_venv.ovx.resolve_common_preset", return_value=None)
    @patch("odoo_venv.ovx.typer.confirm", return_value=True)
    @patch("sys.stdin.isatty", return_value=True)
    @patch("odoo_venv.ovx.create_and_register_venv")
    @patch("odoo_venv.ovx.get_odoo_version_from_release", return_value="17.0")
    def test_failed_run_keeps_registered_venv(
        self, mock_release, mock_create_venv, mock_isatty, mock_confirm, mock_preset, tmp_path
    ):
        addon = self._make_addon(tmp_path)
        odoo_dir = tmp_path / "odoo"
        odoo_dir.mkdir()
        venv_dir = tmp_path / "new_venv"

        def build_then_fail(**kwargs):
            (venv_dir / "bin").mkdir(parents=True)
            write_venv_config(venv_dir, {}, odoo_version="17.0")
            raise RuntimeError

        mock_create_venv.side_effect = build_then_fail

        with pytest.raises(RuntimeError):
            run_ovx(
                [addon],
                venv_dir=venv_dir,
                odoo_dir=odoo_dir,
                database="testdb",
                keep_clone=False,
                extra_args=[],
            )

        # A venv that got far enough to register itself is usable; do not destroy it.
        assert venv_dir.is_dir()


# ---------------------------------------------------------------------------
# CLI flag parsing in ovx_cmd
# ---------------------------------------------------------------------------


class TestOvxCmdAddonsPathFlag:
    @patch("odoo_venv.cli.ovx_cmd.run_ovx", return_value=0)
    def test_csv_parsed_to_resolved_paths(self, mock_run_ovx, tmp_path):
        addon = tmp_path / "my_addon"
        addon.mkdir()
        (addon / "__manifest__.py").write_text('{"name": "T", "version": "17.0.1.0.0"}')

        extra_a = tmp_path / "extra_a"
        extra_b = tmp_path / "extra_b"
        extra_a.mkdir()
        extra_b.mkdir()

        runner = CliRunner()
        runner.invoke(
            app,
            [str(addon), "--venv-dir", str(tmp_path / "venv"), "--addons-path", f"{extra_a},{extra_b}"],
        )

        assert mock_run_ovx.called
        kwargs = mock_run_ovx.call_args[1]
        assert str(extra_a.resolve()) in kwargs["addons_path"]
        assert str(extra_b.resolve()) in kwargs["addons_path"]

    @patch("odoo_venv.cli.ovx_cmd.run_ovx", return_value=0)
    def test_no_flag_passes_empty_list(self, mock_run_ovx, tmp_path):
        addon = tmp_path / "my_addon"
        addon.mkdir()
        (addon / "__manifest__.py").write_text('{"name": "T", "version": "17.0.1.0.0"}')

        runner = CliRunner()
        runner.invoke(app, [str(addon), "--venv-dir", str(tmp_path / "venv")])

        assert mock_run_ovx.called
        kwargs = mock_run_ovx.call_args[1]
        assert kwargs["addons_path"] == []

    @patch("odoo_venv.cli.ovx_cmd.run_ovx", return_value=0)
    def test_multi_addon_paths_resolved(self, mock_run_ovx, tmp_path):
        addon_a = tmp_path / "mod_a"
        addon_b = tmp_path / "mod_b"
        addon_a.mkdir()
        addon_b.mkdir()
        (addon_a / "__manifest__.py").write_text('{"name": "A", "version": "17.0.1.0.0"}')
        (addon_b / "__manifest__.py").write_text('{"name": "B", "version": "17.0.1.0.0"}')

        runner = CliRunner()
        runner.invoke(app, [f"{addon_a},{addon_b}", "--venv-dir", str(tmp_path / "venv")])

        assert mock_run_ovx.called
        args = mock_run_ovx.call_args[0][0]
        assert len(args) == 2
        assert args[0] == addon_a.resolve()
        assert args[1] == addon_b.resolve()

    @patch("odoo_venv.cli.ovx_cmd.run_ovx", return_value=0)
    def test_tilde_in_dir_options_expanded(self, mock_run_ovx, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        addon = tmp_path / "my_addon"
        addon.mkdir()

        runner = CliRunner()
        runner.invoke(app, [str(addon), "--odoo-dir=~/odoo", "--venv-dir=~/venv"])

        kwargs = mock_run_ovx.call_args[1]
        assert kwargs["odoo_dir"] == (tmp_path / "odoo").resolve()
        assert kwargs["venv_dir"] == (tmp_path / "venv").resolve()

    @patch("odoo_venv.cli.ovx_cmd.run_ovx", return_value=0)
    def test_empty_entry_raises_bad_parameter(self, mock_run_ovx, tmp_path):
        addon = tmp_path / "mod_a"
        addon.mkdir()

        runner = CliRunner()
        result = runner.invoke(app, [f"{addon},"])

        assert result.exit_code != 0
        assert not mock_run_ovx.called
