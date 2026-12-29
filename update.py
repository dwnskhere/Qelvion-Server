"""Fetch UPSTREAM_REPO into a temporary folder and install it only if it compiles."""
import compileall
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from dotenv import load_dotenv

load_dotenv("config.env")
ROOT = Path(__file__).resolve().parent
ITEMS = ("app", "update.py", "start.sh", "pyproject.toml", "uv.lock")


def main() -> None:
    repo = os.getenv("UPSTREAM_REPO", "").strip().strip('"')
    branch = os.getenv("UPSTREAM_BRANCH", "").strip().strip('"') or "master"
    if not repo:
        return
    with tempfile.TemporaryDirectory() as tmp:
        #----- Output is captured: git messages can include the token in the URL
        got = subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", branch, repo, tmp], capture_output=True)
        source = Path(tmp)
        if got.returncode or not all((source / i).exists() for i in ITEMS) or \
                not compileall.compile_dir(source / "app", quiet=2):
            print("Update skipped: could not fetch a valid copy. Running the current code")
            return
        for item in ITEMS:
            new, old = source / item, ROOT / item
            if new.is_dir():
                staged = ROOT / f"{item}.new"
                shutil.rmtree(staged, ignore_errors=True)
                shutil.copytree(new, staged, ignore=shutil.ignore_patterns("__pycache__"))
                shutil.rmtree(old, ignore_errors=True)
                staged.rename(old)
            else:
                shutil.copy2(new, old)
        print("Updated from upstream")


if __name__ == "__main__":
    main()
