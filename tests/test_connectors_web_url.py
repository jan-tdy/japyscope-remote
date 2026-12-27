from shared.db import SettingsRepo, db_session
from webui.routes.connectors import VISUAL_ASTRO_WEB_URL, _visual_astro_web_url


def test_visual_astro_web_url_follows_the_device_setting(tmp_path):
    with db_session(str(tmp_path / "w.db")) as conn:
        repo = SettingsRepo(conn)
        assert _visual_astro_web_url(repo) == VISUAL_ASTRO_WEB_URL
        for bad in ("http://insecure.example", "javascript:alert(1)", "not a url"):
            repo.set("visual_astro_web_url", bad)
            assert _visual_astro_web_url(repo) == VISUAL_ASTRO_WEB_URL, bad
        repo.set("visual_astro_web_url", "https://visastro.example/")
        assert _visual_astro_web_url(repo) == "https://visastro.example"
