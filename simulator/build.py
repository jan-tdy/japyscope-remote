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
DEV_ONLY_FILES = {"build.py", "smoke.js"}  # tooling, not part of the published site


def zip_tree(archive: Path, base: Path, roots: tuple[str, ...]) -> None:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in roots:
            for path in sorted((base / name).rglob("*")):
                if path.is_file() and not SKIPPED_PARTS & set(path.parts) and path.suffix != ".pyc":
                    zf.write(path, path.relative_to(base))


def pinned_requirements() -> list[str]:
    """One `name==version --hash=... --hash=...` line per pure-Python package, taken from
    requirements.lock so pip can run with --require-hashes."""
    lines: dict[str, str] = {}
    current = None
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line)
        if match:
            current = match.group(1).lower() if match.group(1).lower() in PURE_PACKAGES else None
            if current:
                lines[current] = f"{match.group(1)}=={match.group(2)}"
        elif current and line.strip().startswith("--hash="):
            lines[current] += " " + line.strip().rstrip("\\").strip()
    missing = PURE_PACKAGES - set(lines)
    if missing:
        raise SystemExit(f"requirements.lock lacks pins for {sorted(missing)}")
    unhashed = [name for name, line in lines.items() if "--hash=" not in line]
    if unhashed:
        raise SystemExit(f"requirements.lock has no hashes for {sorted(unhashed)}")
    return list(lines.values())


def check_output_dir(out: Path) -> None:
    """build.py deletes OUT_DIR first: refuse anything that is, contains or sits inside the
    sources (`python simulator/build.py .` would wipe the checkout)."""
    resolved = out.resolve()
    for protected in (ROOT, SOURCE):
        if resolved == protected or resolved in protected.parents:
            raise SystemExit(f"refusing to use {out} as the output directory: it would delete the sources")
    if (resolved / ".git").exists() or (resolved / "build.py").exists():
        raise SystemExit(f"refusing to use {out} as the output directory: it looks like a source tree")


def main(out_dir: str) -> None:
    out = Path(out_dir)
    check_output_dir(out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    for item in SOURCE.iterdir():
        if item.is_file() and item.name not in DEV_ONLY_FILES:
            shutil.copy2(item, out / item.name)
    zip_tree(out / "app.zip", ROOT, APP_PACKAGES)
    with tempfile.TemporaryDirectory() as tmp:
        requirements = Path(tmp) / "requirements-simulator.txt"
        requirements.write_text("\n".join(pinned_requirements()) + "\n")
        target = Path(tmp) / "site-packages"
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--no-deps", "--require-hashes",
             "--target", str(target), "-r", str(requirements)],
            check=True,
        )
        tmp = str(target)
        # dist-info stays: Flask's test client asks importlib.metadata for Werkzeug's version.
        zip_tree(out / "vendor.zip", Path(tmp), tuple(p.name for p in Path(tmp).iterdir() if p.is_dir() and p.name != "bin"))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "_site")
