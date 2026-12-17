"""给浏览器的主程序链接(12 §2.1 `Me.zens.web_url`;14 §3.2 `DF_ZENS_WEB_URL`)。"""

from __future__ import annotations

from datafoundation.bridge.links import zens_web_url
from datafoundation.config import Role, load_settings
from tests.support.env import base_env


def test_web_url_defaults_to_the_service_url() -> None:
    settings = load_settings(base_env(), Role.SERVER)
    assert zens_web_url(settings) == "https://zens.example.test"


def test_explicit_web_url_wins() -> None:
    env = base_env(DF_ZENS_WEB_URL="https://zens-portal.example.test")
    assert zens_web_url(load_settings(env, Role.SERVER)) == "https://zens-portal.example.test"
