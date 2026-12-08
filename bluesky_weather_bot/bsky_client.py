"""
The one place the bot makes a Bluesky client.

atproto's default request timeout is httpx's 5 seconds. On the Pi's network a
DNS lookup sometimes took 5 seconds by itself (the T-Mobile gateway dropped one
of the two parallel IPv4/IPv6 replies), and then requests on a new connection
timed out: DM polling logged "get_log failed" every few seconds on Dec 8, 2026.
The Pi's resolver is fixed now; this gives every request room to spare anyway.
30 seconds still gives up on a dead connection.
"""

from __future__ import annotations

TIMEOUT_S = 30.0


def make_client():
    from atproto import Client
    from atproto_client.request import Request
    return Client(request=Request(timeout=TIMEOUT_S))
