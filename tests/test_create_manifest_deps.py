"""odoo-venv create reads the external python dependencies of Odoo's own addons."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from odoo_venv.main import create_odoo_venv
from odoo_venv.utils import load_presets


def _add_module(addons_dir: Path, name: str, dep: str) -> None:
    (addons_dir / name).mkdir(parents=True)
    (addons_dir / name / "__manifest__.py").write_text(
        repr({"name": name, "external_dependencies": {"python": [dep]}}), encoding="utf-8"
    )


@pytest.fixture
def odoo_dir(tmp_path: Path) -> Path:
    path = tmp_path / "odoo"
    _add_module(path / "addons", "account_peppol", "phonenumbers")
    _add_module(path / "odoo" / "addons", "test_core", "asn1crypto")
    (path / "requirements.txt").write_text("cryptography==3.4.8\n", encoding="utf-8")
    return path


def _requirements(tmp_path: Path, odoo_dir: Path, **kwargs) -> list[str]:
    """Return the requirement lines create_odoo_venv() would hand to uv."""
    captured: list[str] = []
    result = MagicMock(spec=subprocess.CompletedProcess, returncode=0, stdout="")
    with (
        patch("odoo_venv.main.os.remove", side_effect=captured.append),
        patch("odoo_venv.main.subprocess.run", return_value=result),
        patch("odoo_venv.main._run_command"),
    ):
        create_odoo_venv(
            odoo_version="19.0",
            odoo_dir=str(odoo_dir),
            venv_dir=str(tmp_path / ".venv"),
            python_version="3.10",
            install_odoo=False,
            **kwargs,
        )
    path = Path(captured[0])
    lines = path.read_text(encoding="utf-8").splitlines()
    path.unlink()
    return lines


def test_manifests_flag_scans_core_addons(tmp_path, odoo_dir):
    lines = _requirements(tmp_path, odoo_dir, install_addons_manifests_requirements=True)
    assert {"phonenumbers", "asn1crypto"} <= set(lines)


def test_without_manifests_flag_core_addons_are_not_scanned(tmp_path, odoo_dir):
    lines = _requirements(tmp_path, odoo_dir)
    assert not {"phonenumbers", "asn1crypto"} & set(lines)


def test_addons_paths_are_scanned_along_with_core_addons(tmp_path, odoo_dir):
    _add_module(tmp_path / "oca", "my_mod", "stdnum")
    lines = _requirements(
        tmp_path,
        odoo_dir,
        install_addons_manifests_requirements=True,
        addons_paths=[str(tmp_path / "oca"), str(odoo_dir / "addons")],
    )
    assert {"python-stdnum", "asn1crypto"} <= set(lines)
    # <odoo_dir>/addons is listed explicitly too: its modules must not be read twice
    assert lines.count("phonenumbers") == 1


@pytest.mark.parametrize(("preset", "expected"), [("local", True), ("demo", True), ("project", False), ("ci", True)])
def test_presets_manifests_flag(preset, expected):
    assert load_presets()[preset].install_addons_manifests_requirements is expected
