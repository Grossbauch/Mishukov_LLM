import hashlib
import platform
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", help="Разрешить платный вызов модели для eval.")


@pytest.fixture(scope="session", autouse=True)
def version(record_testsuite_property):
    files = [*ROOT.glob("*.py"), *ROOT.glob("tests/*.py"), ROOT / "examples/probability-rubric.json",
             ROOT / "requirements.txt", ROOT / "pytest.ini"]
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda p: p.relative_to(ROOT).as_posix()):
        digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    record_testsuite_property("source_sha256", digest.hexdigest())
    record_testsuite_property("python", platform.python_version())
    try:
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=ROOT, stderr=subprocess.DEVNULL)

        record_testsuite_property("git_commit", git("rev-parse", "HEAD").decode().strip())
        record_testsuite_property("git_worktree_dirty", bool(git("status", "--porcelain", "--", *files)))
    except (OSError, subprocess.CalledProcessError):
        record_testsuite_property("git_commit", "unknown")
