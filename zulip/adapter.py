"""Zulip platform adapter for Hermes Agent: thin glue over zulipapi.py.

Env: ZULIP_SITE, ZULIP_EMAIL, ZULIP_API_KEY, and optionally ZULIP_API_URL and ZULIP_WATCH_CHANNELS
(channels whose every message reaches the agent). Who may talk to the
agent is left to Hermes's GATEWAY_* settings.

Sessions: a channel message is chat "stream:<channel>" with the topic as thread_id (chat_type
"thread"), so each topic is one shared conversation. A DM is chat "dm:<other emails>".
"""

import asyncio
import contextlib
import datetime
import logging
import os
import threading
from typing import Any

from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter, SendResult, get_inbound_media_max_bytes
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import ThreadParticipationTracker
from gateway.platforms.media_cache import cache_media_bytes

try:
    from . import zulipapi
except ImportError:  # loaded outside a package (tests put the folder on sys.path)
    import zulipapi

try:
    from gateway.platforms._shared import get_scoped_secret as _scoped_secret
except ImportError:  # older Hermes: plain environment
    _scoped_secret = None

logger = logging.getLogger(__name__)

MAX_MESSAGE = 9500  # Zulip's limit is 10000 characters
NO_TOPIC = "(no topic)"
# The message type for a message with attachments, by the first attachment's MIME type; as Mattermost's.
_MEDIA_MSG_TYPES = (("image/", MessageType.PHOTO), ("audio/", MessageType.VOICE))
# Starts a follow-up's text, so the agent can tell it from a message that @-mentioned it (the
# mention itself is stripped).
FOLLOWUP_MARK = "(not addressed to you) "


def _env(name: str) -> str:
    value = _scoped_secret(name) if _scoped_secret else os.environ.get(name)
    return (value or "").strip()


def _settings(config) -> dict[str, str]:
    extra = getattr(config, "extra", {}) or {}
    return {
        "site": _env("ZULIP_SITE") or str(extra.get("site", "")),
        "email": _env("ZULIP_EMAIL") or str(extra.get("email", "")),
        "api_url": _env("ZULIP_API_URL") or str(extra.get("api_url", "")),
        "api_key": _env("ZULIP_API_KEY"),
        "watch": _env("ZULIP_WATCH_CHANNELS"),
    }


def _chunks(text: str, limit: int = MAX_MESSAGE):
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        yield text[:cut].rstrip()
        text = text[cut:].lstrip("\n")
    if text or not limit:
        yield text


class ZulipAdapter(BasePlatformAdapter):
    def __init__(self, config, **kwargs):
        super().__init__(config=config, platform=Platform("zulip"))
        self._settings = _settings(config)
        self._watched = zulipapi.parse_channels(self._settings["watch"])
        self._client: zulipapi.Client | None = None
        self._me_email = ""
        self._me_name = ""
        self._queue: asyncio.Queue | None = None
        self._consumer: asyncio.Task | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Topics the bot was @-mentioned in, where people may then talk to it without a mention.
        # Kept in $HERMES_HOME/zulip_threads.json, so a restart doesn't forget them.
        self._topics = ThreadParticipationTracker("zulip")

    @property
    def name(self) -> str:
        return "Zulip"

    def _fail(self, code: str, message: str, *, retryable: bool) -> bool:
        self._set_fatal_error(code, message, retryable=retryable)
        return False

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        s = self._settings
        if not (s["site"] and s["email"] and s["api_key"]):
            logger.error("Zulip: ZULIP_SITE, ZULIP_EMAIL and ZULIP_API_KEY must be set")
            return self._fail(
                "config_missing", "ZULIP_SITE, ZULIP_EMAIL and ZULIP_API_KEY must be set", retryable=False
            )
        try:
            client = zulipapi.Client.for_site(s["site"], s["api_url"], s["email"], s["api_key"])
        except ValueError as e:
            logger.error("Zulip: %s", e)
            return self._fail("config_invalid", str(e), retryable=False)
        if not self._acquire_platform_lock(
            "zulip", f"{s['site']}:{s['email']}", f"Zulip identity {s['email']}"
        ):
            return False
        try:
            me = await asyncio.to_thread(client.me)
            await asyncio.to_thread(client.register)
        except zulipapi.ZulipError as e:
            logger.error("Zulip: could not connect: %s", e)
            # 4xx from Zulip (bad key, bot deactivated) will not fix itself; anything else may.
            return self._fail("connect_failed", str(e), retryable=not (e.status and 400 <= e.status < 500))
        self._client = client
        self._me_email = me.get("email") or s["email"]
        self._me_name = me.get("full_name") or ""
        self._stop.clear()
        self._queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def deliver(event):  # runs on the poll thread
            loop.call_soon_threadsafe(self._queue.put_nowait, event["message"])

        # A daemon thread, so a 90 s long-poll never holds up shutdown.
        self._thread = threading.Thread(
            target=zulipapi.run_poll_loop, args=(client, deliver, self._stop), name="zulip-poll", daemon=True
        )
        self._thread.start()
        self._consumer = asyncio.create_task(self._consume())
        self._mark_connected()
        logger.info("Zulip: connected to %s as %s", s["site"], self._me_email)
        if hasattr(self, "_wire_plugin_handlers"):
            self._wire_plugin_handlers(None)
        return True

    async def disconnect(self) -> None:
        self._stop.set()
        with contextlib.suppress(Exception):
            self._release_platform_lock()
        self._mark_disconnected()
        if self._consumer:
            self._consumer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._consumer
        self._consumer = None
        self._client = None

    async def _consume(self) -> None:
        while True:
            msg = await self._queue.get()
            try:
                await self._on_message(msg)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(
                    "Zulip: could not handle a message: %s",
                    e if isinstance(e, zulipapi.ZulipError) else type(e).__name__,
                )

    async def _on_message(self, msg: dict[str, Any]) -> None:
        if not self._message_handler:
            return
        mentioned = zulipapi.should_handle(msg, self._me_email, self._me_name)
        watched = not mentioned and zulipapi.is_watched(msg, self._me_email, self._watched)
        followup = not (mentioned or watched) and zulipapi.is_followup(msg, self._me_email, self._topics)
        if not (mentioned or watched or followup):
            return
        email = msg.get("sender_email", "")
        is_bot = await asyncio.to_thread(self._client.is_bot, msg.get("sender_id"), email)
        if mentioned and msg.get("type") == "stream":
            await self._topics.mark_async(zulipapi.topic_key(msg))
        text = msg.get("content", "")
        if msg.get("type") == "stream":
            text = zulipapi.strip_mention(text, self._me_name)
            if followup:
                text = FOLLOWUP_MARK + text
            topic = zulipapi.clip_topic(msg.get("subject", ""))
            chat_name, chat_type, thread_id = (
                msg["display_recipient"],
                ("thread" if topic else "group"),
                topic or None,
            )
        else:
            chat_name, chat_type, thread_id = ", ".join(zulipapi._dm_others(msg, self._me_email)), "dm", None
        source = self.build_source(
            chat_id=zulipapi.chat_id_for(msg, self._me_email),
            chat_name=chat_name,
            chat_type=chat_type,
            user_id=email,
            user_name=f"{msg.get('sender_full_name', email)} <{email}>",
            thread_id=thread_id,
            is_bot=is_bot,
            message_id=str(msg.get("id", "")),
        )
        media_urls, media_types, missed = await self._fetch_uploads(text, source)
        if missed:
            text += "\n\n" + "\n".join(missed)
        message_type = MessageType.TEXT
        if media_types:
            first = media_types[0]
            message_type = next((t for p, t in _MEDIA_MSG_TYPES if first.startswith(p)), MessageType.DOCUMENT)
        await self.handle_message(
            MessageEvent(
                text=text,
                message_type=message_type,
                source=source,
                raw_message=msg,
                message_id=str(msg.get("id", "")),
                media_urls=media_urls,
                media_types=media_types,
                timestamp=datetime.datetime.now(),
                # The agent may stay silent ([SILENT]) on a follow-up, which may be others talking
                # among themselves, and on anything from another bot: agents may talk as long as they
                # like, and each decides when it's done. A person who @-mentions or DMs it gets
                # Hermes's notice if it says nothing. A watched channel's messages (alerts, say) aren't
                # addressed to it either.
                reply_expected=False if (followup or watched or is_bot) else None,
            )
        )

    async def _fetch_uploads(self, text: str, source) -> tuple[list[str], list[str], list[str]]:
        """Download the files uploaded to Zulip and linked in text, which the agent can't open
        without the bot's key. Returns (local paths, MIME types, a note for each file not downloaded).

        As in Hermes's Mattermost adapter, only a sender the gateway explicitly authorizes gets this:
        it spends the bot's key and disk on files the sender chose."""
        links = zulipapi.upload_links(text, self._settings["site"])
        if not links or not hasattr(self, "_is_sender_authorized"):
            return [], [], []
        allowed = self._is_sender_authorized(
            source.user_id, source.chat_type, source.chat_id, is_bot=source.is_bot, thread_id=source.thread_id
        )
        if allowed is not True:
            return [], [], []
        max_bytes = get_inbound_media_max_bytes()
        paths, types, missed = [], [], []
        for name, path in links:
            try:
                data, mime = await asyncio.to_thread(self._client.download, path, max_bytes)
                paths.append(await asyncio.to_thread(cache_media_bytes, data, mime, filename_hint=name))
                types.append(mime)
            except zulipapi.ZulipError as e:
                logger.warning("Zulip: could not download an attachment: %s", e)
                why = "download failed"
                if e.code == "TOO_LARGE":
                    why = f"over the {max_bytes / 1_000_000:g} MB limit"
                missed.append(f"[Attachment {name!r} was not downloaded: {why}.]")
            except (OSError, ValueError) as e:
                logger.warning("Zulip: could not save an attachment: %s", type(e).__name__)
                missed.append(f"[Attachment {name!r} was not downloaded: could not save it.]")
        return paths, types, missed

    async def send(
        self, chat_id: str, content: str, reply_to: str | None = None, metadata: dict[str, Any] | None = None
    ) -> SendResult:
        if not self._client:
            return SendResult(success=False, error="Not connected")
        try:
            kind, rest = zulipapi.parse_chat_id(chat_id)
        except ValueError as e:
            return SendResult(success=False, error=str(e))
        topic = zulipapi.clip_topic((metadata or {}).get("thread_id") or NO_TOPIC)
        last_id = None
        try:
            for chunk in _chunks(content):
                if kind == "stream":
                    last_id = await asyncio.to_thread(self._client.send_stream, rest, topic, chunk)
                else:
                    last_id = await asyncio.to_thread(self._client.send_direct, rest.split(","), chunk)
        except zulipapi.ZulipError as e:
            return SendResult(success=False, error=str(e), retryable=not (e.status and 400 <= e.status < 500))
        return SendResult(success=True, message_id=str(last_id) if last_id is not None else None)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """No typing indicator."""

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        try:
            kind, rest = zulipapi.parse_chat_id(chat_id)
        except ValueError:
            return {"name": chat_id, "type": "dm"}
        if kind == "stream":
            return {"name": rest, "type": "group"}
        return {"name": rest.replace(",", ", "), "type": "dm"}


def check_requirements() -> bool:
    return bool(_env("ZULIP_SITE") and _env("ZULIP_EMAIL") and _env("ZULIP_API_KEY"))


def validate_config(config) -> bool:
    s = _settings(config)
    return bool(s["site"] and s["email"] and s["api_key"])


def _env_enablement() -> dict | None:
    """Seed PlatformConfig.extra from the environment; None when Zulip is not configured.
    The API key is deliberately not copied: it is read from the environment when needed."""
    if not check_requirements():
        return None
    extra = {"site": _env("ZULIP_SITE"), "email": _env("ZULIP_EMAIL")}
    if _env("ZULIP_API_URL"):
        extra["api_url"] = _env("ZULIP_API_URL")
    return extra


def register(ctx) -> None:
    """Plugin entry point, called by Hermes. No allowed_users_env / allow_all_env: who may talk to
    the agent is decided by Hermes's GATEWAY_* settings."""
    ctx.register_platform(
        name="zulip",
        label="Zulip",
        adapter_factory=ZulipAdapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=validate_config,
        required_env=["ZULIP_SITE", "ZULIP_EMAIL", "ZULIP_API_KEY"],
        install_hint="No extra packages needed (stdlib only)",
        env_enablement_fn=_env_enablement,
        max_message_length=MAX_MESSAGE,
        emoji="💬",
        platform_hint=(
            "You are chatting via Zulip, which renders Markdown. In channels you are addressed with an "
            "@-mention, and each topic is its own conversation; a reply goes to the same topic. "
            "Messages are labelled with the sender's name and email. Once you are @-mentioned in a "
            "topic, later messages there reach you too, starting with "
            f"{FOLLOWUP_MARK.strip()!r}. Other agents are Zulip users like anyone else, and you may "
            "talk with them as long as it's useful. When a message isn't for you, or another agent's "
            "message needs no answer because you're done, reply with exactly [SILENT] and nothing is "
            "posted."
        ),
    )
