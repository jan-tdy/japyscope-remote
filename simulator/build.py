"""Assembles the GitHub Pages simulator into OUT_DIR: the static page, the
repository's Python code, and the pure-Python Web UI dependencies pinned in
requirements.lock (Pyodide provides Pillow, requests and MarkupSafe)."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = Path(__file__).resolve().parent
PURE_PACKAGES = {"flask", "werkzeug", "jinja2", "itsdangerous", "click", "blinker", "defusedxml"}
APP_PACKAGES = ("firmware", "shared", "webui")
SKIPPED_PARTS = {"__pycache__"}


def zip_tree(archive: Path, base: Path, roots: tuple[str, ...]) -> None:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in roots:
            for path in sorted((base / name).rglob("*")):
                if path.is_file() and not SKIPPED_PARTS & set(path.parts) and path.suffix != ".pyc":
                    zf.write(path, path.relative_to(base))


def pinned_requirements() -> list[str]:
    pins = []
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line)
        if match and match.group(1).lower() in PURE_PACKAGES:
            pins.append(f"{match.group(1)}=={match.group(2)}")
    missing = PURE_PACKAGES - {pin.split("==")[0].lower() for pin in pins}
    if missing:
        raise SystemExit(f"requirements.lock lacks pins for {sorted(missing)}")
    return pins


def main(out_dir: str) -> None:
    out = Path(out_dir)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    for item in SOURCE.iterdir():
        if item.is_file() and item.name != "build.py":
            shutil.copy2(item, out / item.name)
    zip_tree(out / "app.zip", ROOT, APP_PACKAGES)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--no-deps", "--target", tmp, *pinned_requirements()],
            check=True,
        )
        # dist-info stays: Flask's test client asks importlib.metadata for Werkzeug's version.
        zip_tree(out / "vendor.zip", Path(tmp), tuple(p.name for p in Path(tmp).iterdir() if p.is_dir() and p.name != "bin"))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "_site")
