"""The generated Homebrew formula: nothing here runs Homebrew (the release workflow does)."""

import hashlib
import importlib.util
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location(
    "homebrew_formula", ROOT / "scripts/homebrew_formula.py"
)
homebrew_formula = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(homebrew_formula)


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "lbxd-9.9.9.tar.gz"
    path.write_bytes(b"archive")
    return path


@pytest.fixture
def lock():
    return tomllib.loads((ROOT / "uv.lock").read_text())


def test_formula_downloads_the_archive_from_pypi(archive, lock):
    text = homebrew_formula.formula(archive, lock)
    digest = hashlib.blake2b(b"archive", digest_size=32).hexdigest()
    path = f"{digest[:2]}/{digest[2:4]}/{digest[4:]}/lbxd-9.9.9.tar.gz"
    assert f'  url "https://files.pythonhosted.org/packages/{path}"' in text
    assert f'  sha256 "{hashlib.sha256(b"archive").hexdigest()}"' in text


def test_formula_covers_every_runtime_dependency(archive, lock):
    text = homebrew_formula.formula(archive, lock)
    provided = set(re.findall(r'^  (?:resource|depends_on) "([^"]+)"', text, re.MULTILINE))
    direct = {
        re.split(r"[<>=]", requirement)[0]
        for requirement in tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
            "dependencies"
        ]
    }
    assert direct <= provided
    assert not {"pytest", "ruff", "colorama", "pydantic-core"} & provided


def test_a_different_url_can_be_given(archive, lock):
    text = homebrew_formula.formula(archive, lock, "file:///tmp/lbxd-9.9.9.tar.gz")
    assert '  url "file:///tmp/lbxd-9.9.9.tar.gz"' in text


@pytest.mark.parametrize(
    ("marker", "included"),
    [("sys_platform == 'win32'", False), ("sys_platform != 'win32'", True), (None, True)],
)
def test_only_windows_dependencies_are_left_out(marker, included):
    dependency = {"name": "dep"} | ({"marker": marker} if marker else {})
    lock = {"package": [{"name": "lbxd", "dependencies": [dependency]}, {"name": "dep"}]}
    assert bool(homebrew_formula.resources(lock)) is included
