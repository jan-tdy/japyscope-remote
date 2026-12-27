import io
import json
import re
from pathlib import Path

import pytest

from firmware.ui import i18n
from firmware.ui.i18n import DEFAULT_LANGUAGE, LANGUAGES, STRINGS, t
from firmware.ui.menu import MENU_KEYS
from tools import tolgee_pull
from tools.tolgee_pull import TolgeeError, cdn_file_url, check_placeholders, parse_translations, placeholders, pull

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


def test_cdn_file_url_uses_the_tolgee_language_tag_and_requires_https():
    assert cdn_file_url("https://cdn.example/abc/", "en") == "https://cdn.example/abc/en.json"
    assert cdn_file_url("https://cdn.example/abc", "sk") == "https://cdn.example/abc/sk-SK.json"
    with pytest.raises(TolgeeError):
        cdn_file_url("http://cdn.example/abc", "en")


def test_parse_translations_accepts_flat_json_with_or_without_bom():
    body = json.dumps({"a": "A"}).encode()
    assert parse_translations(body, "sk") == {"a": "A"}
    assert parse_translations(b"\xef\xbb\xbf" + body, "sk") == {"a": "A"}


@pytest.mark.parametrize("body", [
    b"", b"not json", b"[]", b"{}", b'{"a": 1}', b'{"a": {"b": "c"}}',
    b'<?xml version="1.0"?><Error><Code>BlobNotFound</Code></Error>',
    json.dumps({"a": "A"}).encode().replace(b"A", b"\xff"),
])
def test_parse_translations_rejects_bad_bodies(body):
    with pytest.raises(TolgeeError):
        parse_translations(body, "sk")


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

    def urlopen(url, timeout=None):
        seen.append(url)
        return _Response(bodies[url.rsplit("/", 1)[1]])

    urlopen.seen = seen
    return urlopen


def test_pull_writes_every_language_from_the_cdn(tmp_path):
    bodies = {
        "en.json": json.dumps({"a": "Hello {name}"}).encode(),
        "sk-SK.json": json.dumps({"a": "Ahoj {name}"}, ensure_ascii=False).encode(),
    }
    urlopen = _urlopen(bodies)
    counts = pull("https://cdn.example/abc", tmp_path, urlopen)
    assert counts == {"en": 1, "sk": 1}
    assert json.loads((tmp_path / "sk.json").read_text(encoding="utf-8")) == {"a": "Ahoj {name}"}
    assert urlopen.seen == ["https://cdn.example/abc/en.json", "https://cdn.example/abc/sk-SK.json"]


def test_pull_writes_nothing_when_a_language_is_invalid(tmp_path):
    bodies = {"en.json": json.dumps({"a": "Hello {name}"}).encode(), "sk-SK.json": json.dumps({"a": "Ahoj {meno}"}).encode()}
    with pytest.raises(TolgeeError):
        pull("https://cdn.example/abc", tmp_path, _urlopen(bodies))
    assert list(tmp_path.iterdir()) == []


def test_pull_reports_network_errors_as_tolgee_errors(tmp_path):
    def urlopen(url, timeout=None):
        raise OSError("unreachable")

    with pytest.raises(TolgeeError):
        pull("https://cdn.example/abc", tmp_path, urlopen)


def test_main_reports_errors_with_a_nonzero_exit(monkeypatch, capsys):
    monkeypatch.setenv("TOLGEE_CDN_URL", "http://insecure.example")
    assert tolgee_pull.main() == 1
    assert "https://" in capsys.readouterr().err
