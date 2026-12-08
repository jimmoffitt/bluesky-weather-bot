"""
DMAlertChannel

Polls the Bluesky chat API on a configurable interval to check for new
Direct Messages addressed to the bot. Messages that contain a recognizable
location (zip code, city/state, or bare city name) are dispatched as
AlertRequests with source_channel="dm" so the orchestrator routes the
response back via DM rather than a public reply.

Uses chat.bsky.convo.getLog with a cursor for delta sync — only new
events since the last poll are returned, so there is no redundant
re-scanning of old conversations.

The cursor is persisted to the DB channel_state table (when db= is given),
so a restart resumes where it left off instead of jumping to "now" and
silently dropping DMs that arrived while the bot was down. Replayed events
are harmless — dedup below filters them.

Message deduplication is two-layered:
  1. In-memory set (fast, cleared on restart).
  2. DB seen_dm_ids table (survives restarts; requires db= parameter).

Dependencies: pip install atproto
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Optional

from bluesky_weather_bot.channels.alert.base import AlertChannel, AlertRequest, extract_directives
from bluesky_weather_bot.config.settings import Settings
from bluesky_weather_bot.log_util import describe

logger = logging.getLogger(__name__)

_ZIP_RE     = re.compile(r"\b(\d{5})\b")
_CITY_ST_RE = re.compile(r"\b([A-Z][a-zA-Z\s]{2,20}),\s*([A-Z]{2})\b")

DEFAULT_POLL_INTERVAL = 5.0
CURSOR_STATE_KEY = "dm.getlog_cursor"


class DMAlertChannel(AlertChannel):
    """
    Polls Bluesky Direct Messages and dispatches AlertRequests for
    messages that contain weather location requests.
    """

    CHANNEL_NAME = "dm"

    def __init__(
        self,
        settings: Settings,
        db=None,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
    ) -> None:
        super().__init__()
        self._handle        = settings.bluesky_handle
        self._app_password  = settings.bluesky_app_password
        self._db            = db          # Optional[Database] for seen_dm_ids persistence
        self._poll_interval = poll_interval
        self._stop_event    = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._client        = None        # atproto Client, set in _login()
        self._chat_client   = None        # proxy client for chat.bsky.convo.*
        self._own_did: str  = ""          # bot's own DID, set in _login()
        self._cursor: Optional[str] = None  # get_log delta cursor
        self._cursor_loaded = False         # tried loading the saved cursor yet?
        self._cursor_unproven = False       # saved cursor not yet accepted by server
        self._seen_ids: set[str] = set()  # in-memory dedup (session only)

    # ------------------------------------------------------------------
    # AlertChannel interface
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Spawns the polling thread and returns immediately (non-blocking)."""
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="DMPoller",
            daemon=True,
        )
        self._thread.start()
        logger.info("[dm] Started — polling every %.0fs", self._poll_interval)

    def stop(self) -> None:
        """Signals the polling thread to exit and waits for the current poll to finish."""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=self._poll_interval + 2)
        logger.info("[dm] Stopped.")

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _poll_loop(self) -> None:
        """
        Polling thread entry point: logs in once, then loops checking for
        new DMs every poll_interval seconds until stop() is called.
        Re-logs in automatically if a poll error looks auth-related.
        """
        self._login()
        while not self._stop_event.is_set():
            try:
                self._check_dms()
            except Exception as exc:
                logger.warning("[dm] Error during poll: %s", describe(exc))
                if "auth" in str(exc).lower() or "expired" in str(exc).lower():
                    self._login()
            self._stop_event.wait(timeout=self._poll_interval)

    def _login(self) -> None:
        """Authenticates and sets up the chat-proxy client used for all
        DM operations. On failure, logs the error and lets the next poll retry."""
        try:
            from bluesky_weather_bot.bsky_client import make_client
            self._client = make_client()
            self._client.login(self._handle, self._app_password)
            self._own_did = self._client.me.did
            self._chat_client = self._client.with_bsky_chat_proxy()
            logger.info("[dm] Authenticated as %s (DID: %s)", self._handle, self._own_did)
        except ImportError:
            logger.error("[dm] atproto not installed: pip install atproto")
            self._stop_event.set()
        except Exception as exc:
            logger.error("[dm] Login failed: %s", describe(exc))

    def _check_dms(self) -> None:
        """
        One poll cycle: fetches new events since the last cursor via
        chat.bsky.convo.get_log, filters down to new inbound messages
        (skipping the bot's own sends and already-seen IDs), and dispatches
        an AlertRequest per message — a command (see _extract_command) or a
        location request, whichever the text parses as.
        """
        if self._chat_client is None:
            return

        self._load_cursor()

        from atproto import models as atproto_models
        from atproto_client.models.utils import get_or_create

        # Query getLog raw rather than via chat.bsky.convo.get_log(): the SDK
        # validates the whole page against a closed union of log types, so a
        # single event type newer than the installed atproto (e.g.
        # logReadConvo, Oct 2026) fails the entire page — and since the cursor
        # never advances, the poller is stuck on that page forever. Validating
        # entries one at a time lets us skip types we don't know.
        try:
            params = atproto_models.ChatBskyConvoGetLog.Params(cursor=self._cursor)
            raw = self._chat_client.invoke_query(
                "chat.bsky.convo.getLog", params=params, output_encoding="application/json"
            )
            content = raw.content if isinstance(raw.content, dict) else {}
        except Exception as exc:
            logger.warning("[dm] get_log failed: %s", describe(exc))
            if self._cursor_unproven:
                # A saved cursor may be too old for the server to honor;
                # don't let it wedge the poller — restart from "now".
                logger.warning("[dm] Discarding saved cursor %s; resuming from now", self._cursor)
                self._cursor = None
                self._cursor_unproven = False
            return

        self._cursor_unproven = False
        new_cursor = content.get("cursor")
        if new_cursor and new_cursor != self._cursor:
            self._cursor = new_cursor
            self._save_cursor()

        create_type = atproto_models.ChatBskyConvoDefs.LogCreateMessage.model_fields["py_type"].default
        for entry in content.get("logs") or []:
            try:
                if not isinstance(entry, dict) or entry.get("$type") != create_type:
                    continue

                log = get_or_create(entry, atproto_models.ChatBskyConvoDefs.LogCreateMessage, strict=True)
                msg = log.message

                # Skip messages sent by the bot itself
                if getattr(getattr(msg, "sender", None), "did", "") == self._own_did:
                    continue

                msg_id = getattr(msg, "id", None)
                if not msg_id or self._is_seen(msg_id):
                    continue

                text = getattr(msg, "text", "") or ""
                command = self._extract_command(text)
                location_text, directives = extract_directives(text)
                raw_location = None if command else self._extract_location(location_text)

                # Mark seen before dispatch so a crash mid-pipeline doesn't reprocess
                self._mark_seen(msg_id, log.convo_id)

                if not command and raw_location is None:
                    logger.debug("[dm] No location in message %s: %r", msg_id, text[:60])

                sender_did    = getattr(getattr(msg, "sender", None), "did", "") or ""
                sender_handle = self._did_to_handle(sender_did) or sender_did

                request = AlertRequest(
                    source_channel="dm",
                    requester_handle=sender_handle,
                    requester_did=sender_did or None,
                    raw_location=raw_location,
                    raw_content=text,
                    directives=directives,
                    # reply_to_uri carries convo_id so BlueskyDMNotifyChannel
                    # knows which conversation to reply to
                    reply_to_uri=log.convo_id,
                    command=command,
                )
                self._dispatch(request)

            except Exception as exc:
                logger.debug("[dm] Skipping malformed log entry: %s", exc)

    # ------------------------------------------------------------------
    # Cursor persistence
    # ------------------------------------------------------------------

    def _load_cursor(self) -> None:
        """Once per instance: resume from the DB-saved cursor, if any."""
        if self._cursor_loaded:
            return
        self._cursor_loaded = True
        if self._db is None or self._cursor is not None:
            return
        try:
            saved = self._db.get_channel_state(CURSOR_STATE_KEY)
        except Exception as exc:
            logger.debug("[dm] Could not load saved cursor: %s", exc)
            return
        if saved:
            self._cursor = saved
            self._cursor_unproven = True
            logger.info("[dm] Resuming from saved cursor %s", saved)

    def _save_cursor(self) -> None:
        """Persists the current cursor. Best-effort, like _mark_seen."""
        if self._db is None or not self._cursor:
            return
        try:
            self._db.set_channel_state(CURSOR_STATE_KEY, self._cursor)
        except Exception as exc:
            logger.debug("[dm] Could not persist cursor: %s", exc)

    # ------------------------------------------------------------------
    # Deduplication helpers
    # ------------------------------------------------------------------

    def _is_seen(self, msg_id: str) -> bool:
        """Checks the in-memory set first, then the DB (if configured) —
        see module docstring for why dedup is two-layered."""
        if msg_id in self._seen_ids:
            return True
        if self._db is not None:
            try:
                return self._db.is_dm_seen(msg_id)
            except Exception:
                pass
        return False

    def _mark_seen(self, msg_id: str, convo_id: str) -> None:
        """Records a message as processed in both dedup layers. Called
        before dispatch (see _check_dms) so a crash mid-pipeline can't reprocess it."""
        self._seen_ids.add(msg_id)
        if self._db is not None:
            try:
                self._db.mark_dm_seen(msg_id, convo_id)
            except Exception as exc:
                logger.debug("[dm] Could not persist seen DM %s: %s", msg_id, exc)

    # ------------------------------------------------------------------
    # Misc helpers
    # ------------------------------------------------------------------

    def _did_to_handle(self, did: str) -> Optional[str]:
        """Resolves a DID to a handle string. Best-effort."""
        if not did or self._client is None:
            return None
        try:
            profile = self._client.app.bsky.actor.get_profile({"actor": did})
            return getattr(profile, "handle", None)
        except Exception:
            return None

    @staticmethod
    def _extract_command(text: str) -> Optional[str]:
        """
        Detects preference and alarm commands in DM text.

        Returns a command string or None if the message is a location request.
        Commands take priority over location extraction.
        """
        normalised = text.strip().lower()
        if normalised.startswith("set home"):
            return "set_home"
        if normalised in ("imperial", "set imperial", "use imperial", "fahrenheit"):
            return "set_units_imperial"
        if normalised in ("metric", "set metric", "use metric", "celsius"):
            return "set_units_metric"
        if normalised in ("set units imperial", "units imperial"):
            return "set_units_imperial"
        if normalised in ("set units metric", "units metric"):
            return "set_units_metric"
        if normalised in ("clear home", "clearhome", "remove home", "reset home"):
            return "clear_home"
        if normalised in ("reset", "reset prefs", "reset preferences"):
            return "reset_prefs"
        if normalised in ("settings", "prefs", "preferences", "my settings"):
            return "settings"
        if normalised in ("help", "?", "commands"):
            return "help"
        if normalised in ("desktop", "set layout desktop", "laptop", "set layout laptop", "wide"):
            return "set_layout_desktop"
        if normalised in ("phone", "set layout phone", "mobile", "set layout mobile", "portrait"):
            return "set_layout_phone"

        # ---- Alarm management ----
        if normalised in (
            "alarms", "list alarms", "my alarms", "show alarms",
            "alerts", "list alerts", "my alerts", "show alerts",
        ):
            return "list_alarms"
        if normalised in (
            "clear alarms", "delete all alarms", "remove all alarms", "clear all alarms",
            "clear alerts", "delete all alerts", "remove all alerts", "clear all alerts",
        ):
            return "clear_alarms"
        if re.match(r"^(?:delete|remove)\s+(?:alarm|alert)\s+\d+$", normalised):
            return "delete_alarm"
        if re.match(r"^(?:edit|update|change)\s+(?:alarm|alert)\s+\d+\b", normalised):
            return "edit_alarm"

        # ---- Alarm creation ----
        # "alert me if …", "notify me when …", "send me a DM if …", etc.
        # "publicly"/"with post" may sit between "me" and "if/when"
        # ("alert me publicly if …") — tolerate a short optional gap there.
        _ALARM_TRIGGERS = [
            r"^(?:alert|notify|warn)\s+me\s+(?:\w+\s+){0,2}?(?:if|when)\b",
            r"^send\s+me\s+a?\s*(?:dm|message|notification)\s+(?:if|when)\b",
            r"^(?:alert|notify)\s+(?:if|when)\b",
            r"^set\s+alarm\b",
            r"^add\s+alarm\b",
        ]
        for pattern in _ALARM_TRIGGERS:
            if re.match(pattern, normalised):
                return "set_alarm"

        return None

    @staticmethod
    def _extract_location(text: str) -> Optional[str]:
        """
        Extracts a location from DM text.

        Priority:
          1. 5-digit zip code
          2. City, ST pattern
          3. Raw text as-is (if 3–50 chars)
        """
        zip_m = _ZIP_RE.search(text)
        if zip_m:
            return zip_m.group(1)

        city_m = _CITY_ST_RE.search(text)
        if city_m:
            return f"{city_m.group(1).strip()}, {city_m.group(2)}"

        # Bare city name fallback — accept only if no digits present
        # (zip codes are already caught above; digits here mean an address or
        # building number, not a city name, e.g. "Desktop Solutions, 6219")
        clean = text.strip()
        if 3 <= len(clean) <= 50 and not any(c.isdigit() for c in clean):
            return clean

        return None
