"""Bluesky clients get a timeout long enough to outlast a slow DNS lookup."""

from bluesky_weather_bot.bsky_client import TIMEOUT_S, make_client


def test_client_timeout_is_longer_than_httpx_default():
    assert make_client().request._client.timeout.connect == TIMEOUT_S >= 30


def test_chat_proxy_clone_keeps_the_timeout():
    chat = make_client().with_bsky_chat_proxy()
    assert chat.request._client.timeout.connect == TIMEOUT_S
