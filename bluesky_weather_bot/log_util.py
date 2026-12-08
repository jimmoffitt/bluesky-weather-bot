"""
Exceptions as text for log lines.

Many errors have an empty message: atproto's InvokeTimeoutError and
NetworkError print as nothing at all, so a log line read "[dm] get_log
failed:" and said nothing. describe() gives the type, the message if there
is one, and what caused it (atproto raises its errors from the underlying
httpx error, which says what really went wrong), e.g.
    NetworkError (from ConnectError: [Errno -3] Temporary failure in name resolution)
"""

from __future__ import annotations


def _one(exc: BaseException) -> str:
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def describe(exc: BaseException) -> str:
    text = _one(exc)
    cause = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    if cause is not None:
        text += f" (from {_one(cause)})"
    return text
