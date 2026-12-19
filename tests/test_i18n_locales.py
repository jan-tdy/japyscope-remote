import io
import json
import re
import zipfile
from pathlib import Path

import pytest

from firmware.ui import i18n
from firmware.ui.i18n import DEFAULT_LANGUAGE, LANGUAGES, STRINGS, t
from firmware.ui.menu import MENU_KEYS
from tools import tolgee_pull
from tools.tolgee_pull import TolgeeError, check_placeholders, export_url, parse_export, placeholders, pull

CODES = [code for _, code in LANGUAGES]
ROOT = Path(__file__).resolve().parent.parent


def test_every_language_has_the_same_keys_and_no_empty_text():
    english = set(STRINGS[DEFAULT_LANGUAGE])
    assert english
    for code in CODES:
        assert set(STRINGS[code]) == english, code
        assert all(text.strip() for text in STRINGS[code].values()), code


def test_placeholders_match_english_in_every_language():
    check_placeholders({code: STRINGS[code] for code in CODES})


def test_every_translated_key_used_in_code_exists():
    used = set(re.findall(r"_t\(\s*\"([a-z_0-9]+\.[a-z_0-9.]+)\"", (ROOT / "firmware/ui/controller.py").read_text()))
    assert used and used <= set(STRINGS[DEFAULT_LANGUAGE])
    assert set(MENU_KEYS) <= set(STRINGS[DEFAULT_LANGUAGE])


def test_t_falls_back_to_english_then_to_the_key():
    assert t("home.catalog", "sk") == "Katalóg"
    assert t("home.catalog", "xx") == "Catalog"
    assert t("no.such.key", "sk") == "no.such.key"
    assert t("about.line3", "sk", version="1.2") == "Firmvér 1.2"


def test_load_locale_tolerates_missing_and_broken_files(tmp_path, monkeypatch):
    monkeypatch.setattr(i18n, "LOCALES_DIR", tmp_path)
    assert i18n.load_locale("sk") == {}
    (tmp_path / "sk.json").write_text("not json")
    assert i18n.load_locale("sk") == {}
    (tmp_path / "sk.json").write_text('["a"]')
    assert i18n.load_locale("sk") == {}
    (tmp_path / "sk.json").write_text('{"a": "b", "c": 1}')
    assert i18n.load_locale("sk") == {"a": "b"}


def test_export_url_requires_https_and_asks_for_flat_json():
    url = export_url("https://tolgee.example/", "sk")
    assert url.startswith("https://tolgee.example/v2/projects/export?")
    assert "languages=sk" in url and "structureDelimiter=&" in url and "zip=false" in url
    with pytest.raises(TolgeeError):
        export_url("http://tolgee.example", "sk")


def _zip_of(name, payload):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, payload)
    return buffer.getvalue()


def test_parse_export_accepts_plain_wrapped_and_zipped_json():
    flat = json.dumps({"a": "A"}).encode()
    assert parse_export(flat, "sk") == {"a": "A"}
    assert parse_export(json.dumps({"sk": {"a": "A"}}).encode(), "sk") == {"a": "A"}
    assert parse_export(_zip_of("sk.json", flat), "sk") == {"a": "A"}


@pytest.mark.parametrize("body", [
    b"", b"not json", b"[]", b"{}", b'{"a": 1}', b'{"a": {"b": "c"}}',
    json.dumps({"a": "A"}).encode().replace(b"A", b"\xff"),
])
def test_parse_export_rejects_bad_bodies(body):
    with pytest.raises(TolgeeError):
        parse_export(body, "sk")


def test_parse_export_rejects_zip_without_exactly_one_json():
    with pytest.raises(TolgeeError):
        parse_export(_zip_of("readme.txt", b"x"), "sk")


def test_placeholders():
    assert placeholders("Firmware {version}") == {"version"}
    assert placeholders("plain") == set()
    with pytest.raises(TolgeeError):
        placeholders("{count, plural, one {x} other {y}}")


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _urlopen(bodies):
    seen = []

    def urlopen(request, timeout=None):
        seen.append(request)
        code = re.search(r"languages=(\w+)", request.full_url).group(1)
        return _Response(bodies[code])

    urlopen.seen = seen
    return urlopen


def test_pull_writes_every_language_and_sends_the_api_key(tmp_path):
    bodies = {
        "en": json.dumps({"a": "Hello {name}"}).encode(),
        "sk": json.dumps({"a": "Ahoj {name}"}, ensure_ascii=False).encode(),
    }
    urlopen = _urlopen(bodies)
    counts = pull("https://tolgee.example", "secret", tmp_path, urlopen)
    assert counts == {"en": 1, "sk": 1}
    assert json.loads((tmp_path / "sk.json").read_text(encoding="utf-8")) == {"a": "Ahoj {name}"}
    assert all(request.get_header("X-api-key") == "secret" for request in urlopen.seen)


def test_pull_writes_nothing_when_a_language_is_invalid(tmp_path):
    bodies = {"en": json.dumps({"a": "Hello {name}"}).encode(), "sk": json.dumps({"a": "Ahoj {meno}"}).encode()}
    with pytest.raises(TolgeeError):
        pull("https://tolgee.example", "secret", tmp_path, _urlopen(bodies))
    assert list(tmp_path.iterdir()) == []


def test_pull_reports_network_errors_as_tolgee_errors(tmp_path):
    def urlopen(request, timeout=None):
        raise OSError("unreachable")

    with pytest.raises(TolgeeError):
        pull("https://tolgee.example", "secret", tmp_path, urlopen)


def test_main_requires_an_api_key(monkeypatch, capsys):
    monkeypatch.delenv("TOLGEE_API_KEY", raising=False)
    assert tolgee_pull.main() == 2
    assert "TOLGEE_API_KEY" in capsys.readouterr().err
