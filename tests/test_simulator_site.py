import hashlib
import importlib.util
import sys
import types
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SIM_DIR = ROOT / "simulator"


def load(name):
    spec = importlib.util.spec_from_file_location(f"sim_{name}", SIM_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def bootstrap(monkeypatch, tmp_path):
    pyodide = types.ModuleType("pyodide")
    ffi = types.ModuleType("pyodide.ffi")
    ffi.to_js = lambda value: value
    pyodide.ffi = ffi
    monkeypatch.setitem(sys.modules, "pyodide", pyodide)
    monkeypatch.setitem(sys.modules, "pyodide.ffi", ffi)
    module = load("bootstrap")
    monkeypatch.setattr(module, "DB_PATH", str(tmp_path / "sim.db"))
    monkeypatch.setattr(sys, "path", list(sys.path))
    return module


@pytest.mark.parametrize("dklen", [None, 16, 50])
def test_pure_python_pbkdf2_matches_hashlib(bootstrap, dklen):
    assert bootstrap._pbkdf2_hmac("sha256", b"pw", b"salt", 50, dklen) == hashlib.pbkdf2_hmac("sha256", b"pw", b"salt", 50, dklen)


def test_controller_and_web_ui_share_one_simulator(bootstrap):
    sim = bootstrap.Simulator("/site/app")
    seq, width, height, bitmap, lines, invert_row = sim.step()
    assert (width, height) == (250, 122)
    assert lines[:2] == ["In park position?", "> Yes, parked"] and invert_row is None
    assert len(bitmap) == 32 * 122

    sim.key("ENC_DOWN", "down")
    sim.key("ENC_DOWN", "up")
    assert sim.step()[4][2].startswith("> ")  # selection moved to the third row
    assert sim.step() is None  # nothing changed since

    status, headers, body = sim.http("GET", "/", "", b"")
    assert status == 200 and b"six-digit code" in body
    status, headers, _ = sim.http("GET", "/status", "", b"")
    assert status == 302 and dict(headers)["Location"] == "/site/app/"


def test_web_ui_session_persists_between_requests(bootstrap):
    sim = bootstrap.Simulator("/site/app")
    code = sim.ui.codes
    code.issue("123456", 600)
    _, _, page = sim.http("GET", "/", "", b"")
    token = page.decode().split('name="csrf_token" value="')[1].split('"')[0]
    status, headers, _ = sim.http(
        "POST", "/", "application/x-www-form-urlencoded", f"code=123456&csrf_token={token}".encode(),
    )
    assert status == 302
    status, _, body = sim.http("GET", "/status", "", b"")
    assert status == 200 and b"Mount Status" in body


def test_http_headers_reach_the_api(bootstrap):
    sim = bootstrap.Simulator("/site/app")
    status, _, body = sim.http("POST", "/api/v1/logout", "", b"", '{"X-Japyscope-App": "android"}')
    assert status != 400, body


def test_build_helpers(tmp_path):
    build = load("build")
    pins = build.pinned_requirements()
    assert {pin.split("==")[0].lower() for pin in pins} == build.PURE_PACKAGES
    archive = tmp_path / "app.zip"
    build.zip_tree(archive, ROOT, build.APP_PACKAGES)
    names = set(zipfile.ZipFile(archive).namelist())
    assert {"firmware/ui/controller.py", "webui/app.py", "webui/templates/base.html", "shared/db.py"} <= names
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in names)
