"""Log lines name the error, even when its message is empty."""

import httpx
from atproto_client import exceptions

from bluesky_weather_bot.log_util import describe


def _raised(make):
    try:
        make()
    except Exception as exc:
        return exc


def test_type_and_message():
    assert describe(ValueError("bad value")) == "ValueError: bad value"


def test_empty_message_still_names_the_type():
    assert describe(TimeoutError()) == "TimeoutError"


def test_atproto_error_shows_the_httpx_cause():
    def fail():
        try:
            raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution")
        except httpx.ConnectError as e:
            raise exceptions.NetworkError from e
    assert describe(_raised(fail)) == (
        "NetworkError (from ConnectError: [Errno -3] Temporary failure in name resolution)")


def test_suppressed_context_is_left_out():
    def fail():
        try:
            raise KeyError("x")
        except KeyError:
            raise RuntimeError("clean") from None
    assert describe(_raised(fail)) == "RuntimeError: clean"
