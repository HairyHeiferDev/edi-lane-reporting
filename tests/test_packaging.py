"""Guards for how the project is run and what must never be committed."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def run_cli(args, cwd=ROOT):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    exe = shutil.which("pytest")
    if exe is None:
        pytest.skip("the pytest console script is not on PATH")
    return subprocess.run([exe, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


def test_plain_pytest_can_import_the_app():
    r = run_cli(["--collect-only", "-q", "tests/test_api.py"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "No module named 'app'" not in r.stdout + r.stderr


def test_pytest_ini_sets_the_import_path():
    ini = (ROOT / "pytest.ini").read_text()
    assert "pythonpath = ." in ini and "testpaths = tests" in ini


def test_ci_and_readme_use_the_same_test_command():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "pytest -q" in ci and "pytest -q" in readme


def test_runtime_requirements_do_not_ship_test_tools():
    runtime = (ROOT / "requirements.txt").read_text().lower()
    assert "pytest" not in runtime and "httpx" not in runtime
    dev = (ROOT / "requirements-dev.txt").read_text().lower()
    assert "pytest" in dev and "httpx" in dev and "-r requirements.txt" in dev


def test_dockerfile_does_not_run_as_root():
    assert "USER " in (ROOT / "Dockerfile").read_text()


def test_gitignore_covers_databases_env_and_keys():
    ignore = (ROOT / ".gitignore").read_text()
    for needle in ("*.db", ".env", "*.pem", "*.key", ".venv/"):
        assert needle in ignore


def test_env_example_has_names_only_no_values():
    for line in (ROOT / ".env.example").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            assert name.startswith("ELR_") and value == "", line


def test_no_freight_app_dependency():
    """The standalone project must not import or reference the freight app."""
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text()
        assert "freight" not in text.lower(), path
        assert "CLK_" not in text, path


def test_this_interpreter_is_supported():
    assert sys.version_info >= (3, 10)
