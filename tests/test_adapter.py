"""Glue test for adapter.py against stand-ins for Hermes's gateway modules.

The stubs follow gateway/platforms/base.py, event.py and session.py of Hermes v1.0.4 for the parts the
adapter uses. The real modules need much of Hermes installed, so this does not import them.
"""

import asyncio
import os
import sys
import types
import unittest
from dataclasses import dataclass, field
from typing import Any

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "zulip"))


MAX_MEDIA = 100  # bytes: the stand-in for Hermes's inbound media cap
ZIP = {"Content-Type": "application/zip"}


def _install_stubs():
    @dataclass
    class SendResult:
        success: bool
        message_id: str | None = None
        error: str | None = None
        retryable: bool = False

    class Base:
        def __init__(self, config, platform):
            self.config, self.platform = config, platform
            self._message_handler = object()
            self.handled, self.fatal, self.connected = [], None, False

        def build_source(
            self,
            chat_id,
            chat_name=None,
            chat_type="dm",
            user_id=None,
            user_name=None,
            thread_id=None,
            is_bot=False,
            message_id=None,
            **kw,
        ):
            return types.SimpleNamespace(
                chat_id=chat_id,
                chat_name=chat_name,
                chat_type=chat_type,
                user_id=user_id,
                user_name=user_name,
                thread_id=thread_id,
                is_bot=is_bot,
                message_id=message_id,
            )

        async def handle_message(self, event):
            self.handled.append(event)

        def _acquire_platform_lock(self, *a):
            return True

        def _release_platform_lock(self):
            pass

        def _set_fatal_error(self, code, message, retryable):
            self.fatal = (code, message, retryable)

        def _mark_connected(self):
            self.connected = True

        def _mark_disconnected(self):
            self.connected = False

        def _is_sender_authorized(self, user_id, chat_type=None, chat_id=None, **kw):
            return getattr(self, "authorized", True)

    @dataclass
    class MessageEvent:
        text: str
        message_type: Any = None
        source: Any = None
        raw_message: Any = None
        message_id: str | None = None
        media_urls: list = field(default_factory=list)
        media_types: list = field(default_factory=list)
        timestamp: Any = None
        reply_expected: bool | None = None

    class ThreadParticipationTracker:  # in memory; Hermes's persists to a file
        def __init__(self, platform_name):
            self.threads = set()

        def __contains__(self, thread_id):
            return thread_id in self.threads

        async def mark_async(self, thread_id):
            self.threads.add(thread_id)

    cached = []

    def cache_media_bytes(data, mime, *, filename_hint="", kind_hint=None, ext_overrides=None):
        cached.append((data, mime, filename_hint))
        return f"/cache/{filename_hint}"

    mods = {
        "gateway": types.ModuleType("gateway"),
        "gateway.config": types.SimpleNamespace(Platform=lambda v: v),
        "gateway.platforms": types.ModuleType("gateway.platforms"),
        "gateway.platforms.base": types.SimpleNamespace(
            BasePlatformAdapter=Base, SendResult=SendResult, get_inbound_media_max_bytes=lambda: MAX_MEDIA
        ),
        "gateway.platforms.event": types.SimpleNamespace(
            MessageEvent=MessageEvent,
            MessageType=types.SimpleNamespace(TEXT="text", PHOTO="photo", VOICE="voice", DOCUMENT="document"),
        ),
        "gateway.platforms.helpers": types.SimpleNamespace(
            ThreadParticipationTracker=ThreadParticipationTracker
        ),
        "gateway.platforms.media_cache": types.SimpleNamespace(
            cache_media_bytes=cache_media_bytes, cached=cached
        ),
    }
    for k, v in mods.items():
        sys.modules.setdefault(k, v)


_install_stubs()
import adapter  # noqa: E402
import test_zulipapi as t  # noqa: E402


class AdapterTest(unittest.TestCase):
    def run_adapter(self, event_msgs, send_to=None, expect=0, files=None, authorized=True, watch=""):
        s = t.FakeZulip(
            {
                "/api/v1/users/me": [
                    (200, {"result": "success", "email": t.ME, "full_name": t.ME_NAME, "user_id": 1})
                ],
                "/api/v1/register": [(200, {"result": "success", "queue_id": "q", "last_event_id": -1})],
                "/api/v1/users": [
                    (
                        200,
                        {
                            "result": "success",
                            "members": [
                                {"user_id": 7, "email": "alice@example.com", "is_bot": False},
                                {"user_id": 9, "email": "robot@example.com", "is_bot": True},
                                # an incoming-webhook bot (bot_type 2), as Alertmanager posts with
                                {"user_id": 11, "email": "am-bot@example.com", "is_bot": True, "bot_type": 2},
                            ],
                        },
                    )
                ],
                "/api/v1/events": [
                    (
                        200,
                        {
                            "result": "success",
                            "events": [
                                {"id": i, "type": "message", "message": m} for i, m in enumerate(event_msgs)
                            ],
                        },
                    ),
                    (200, {"result": "success", "events": [{"id": 99, "type": "heartbeat"}]}),
                ],
                "/api/v1/messages": [(200, {"result": "success", "id": 5})],
                **(files or {}),
            }
        )
        self.addCleanup(s.close)
        os.environ.update(
            ZULIP_SITE="https://chat.example.com",
            ZULIP_EMAIL=t.ME,
            ZULIP_API_KEY=t.API_KEY,
            ZULIP_API_URL=s.url,
            ZULIP_WATCH_CHANNELS=watch,
        )

        async def go():
            a = adapter.ZulipAdapter(types.SimpleNamespace(extra={}))
            a.authorized = authorized
            self.assertTrue(await a.connect())
            for _ in range(100):
                if len(a.handled) >= expect:
                    break
                await asyncio.sleep(0.05)
            result = None
            if send_to:
                result = await a.send(*send_to[:2], metadata=send_to[2])
            await a.disconnect()
            return a, result

        return asyncio.run(go()), s

    def test_dm_and_channel_sources(self):
        (a, _), s = self.run_adapter(
            [
                t.dm(sender="robot@example.com", sender_id=9, content="beep", to=(t.ME, "robot@example.com")),
                t.chan(content="no mention"),
                t.chan(content=f"@**{t.ME_NAME}** do it", topic="plans"),
            ],
            expect=2,
        )
        texts = [
            (e.text, e.source.chat_type, e.source.chat_id, e.source.thread_id, e.source.is_bot)
            for e in a.handled
        ]
        self.assertEqual(
            texts,
            [
                ("beep", "dm", "dm:robot@example.com", None, True),
                ("do it", "thread", "stream:lab", "plans", False),
            ],
        )
        self.assertIn("alice@example.com", a.handled[1].source.user_name)
        # a bot may be left unanswered; a person who @-mentions it may not
        self.assertEqual([e.reply_expected for e in a.handled], [False, None])
        self.assertEqual(s.requests[0]["host"], "chat.example.com")

    def test_send_to_topic_and_dm(self):
        (_, r), s = self.run_adapter([], send_to=("stream:lab", "x" * 25000, {"thread_id": "plans"}))
        self.assertTrue(r.success)
        posts = [q for q in s.requests if q["path"] == "/api/v1/messages"]
        self.assertEqual(len(posts), 3)  # chunked under Zulip's limit
        self.assertEqual({p["params"]["topic"] for p in posts}, {"plans"})
        (_, r), s = self.run_adapter([], send_to=("dm:a@example.com,b@example.com", "yo", None))
        posts = [q for q in s.requests if q["path"] == "/api/v1/messages"]
        self.assertEqual(posts[-1]["params"]["type"], "direct")

    def test_followups_in_a_mentioned_topic(self):
        def robot(content):  # another agent: a bot, user 9
            return {**t.chan(content=content, topic="plans", sender="robot@example.com"), "sender_id": 9}

        mention = t.chan(content=f"@**{t.ME_NAME}** look at this", topic="Plans")
        (a, _), _ = self.run_adapter(
            [
                t.chan(content="before the mention", topic="plans"),
                mention,
                t.chan(content="and also this", topic="plans"),  # topics compare without case
                t.chan(content="other topic", topic="lunch"),
                robot(content="from another agent"),  # agents may follow up too
                t.chan(content="my own reply", topic="plans", sender=t.ME),
                {**t.chan(content="same topic, other channel", topic="plans"), "display_recipient": "ops"},
                robot(content=f"@**{t.ME_NAME}** you too"),
            ],
            expect=4,
        )
        got = [(e.text, e.reply_expected, e.source.thread_id) for e in a.handled]
        self.assertEqual(
            got,
            [
                ("look at this", None, "Plans"),
                ("(not addressed to you) and also this", False, "plans"),
                ("(not addressed to you) from another agent", False, "plans"),
                ("you too", False, "plans"),  # from a bot: it may stay silent
            ],
        )

    def test_watched_channel(self):
        def alerts(content, sender="alice@example.com", sender_id=7):
            msg = t.chan(content=content, topic="DiskFull", channel="alerts", sender=sender)
            return {**msg, "sender_id": sender_id}

        (a, _), _ = self.run_adapter(
            [
                alerts("[FIRING:1] DiskFull", sender="am-bot@example.com", sender_id=11),  # Alertmanager
                alerts("on it", sender="robot@example.com", sender_id=9),  # another agent
                alerts("anyone seeing this?"),  # a person, no mention
                alerts("my triage", sender=t.ME),  # its own reply
                t.chan(content="unwatched", channel="lab"),
                alerts(f"@**{t.ME_NAME}** look"),
            ],
            expect=4,
            watch="Alerts",
        )
        got = [
            (e.text, e.reply_expected, e.source.chat_id, e.source.thread_id, e.source.is_bot)
            for e in a.handled
        ]
        self.assertEqual(
            got,
            [
                # A webhook bot can't read, so it can't be in a loop: not is_bot, so a burst of alerts
                # doesn't trip Hermes's bot loop guard. Another agent's bot still is.
                ("[FIRING:1] DiskFull", False, "stream:alerts", "DiskFull", False),
                ("on it", False, "stream:alerts", "DiskFull", True),
                ("anyone seeing this?", False, "stream:alerts", "DiskFull", False),
                ("look", None, "stream:alerts", "DiskFull", False),  # a mention still expects a reply
            ],
        )

    def test_uploads_are_downloaded(self):
        sys.modules["gateway.platforms.media_cache"].cached.clear()
        files = {
            "/user_uploads/2/ab/pic.png": [(200, b"png!", {"Content-Type": "image/png"})],
            "/user_uploads/2/cd/notes.txt": [(200, b"text", {"Content-Type": "text/plain"})],
            "/user_uploads/2/ef/huge.bin": [(200, b"x" * (MAX_MEDIA + 1), ZIP)],
        }
        content = (
            "look [pic.png](/user_uploads/2/ab/pic.png) [notes.txt](/user_uploads/2/cd/notes.txt) "
            "[huge.bin](/user_uploads/2/ef/huge.bin) [gone.png](/user_uploads/2/zz/gone.png)"
        )
        (a, _), s = self.run_adapter([t.dm(content=content)], expect=1, files=files)
        (e,) = a.handled
        self.assertEqual(e.media_urls, ["/cache/pic.png", "/cache/notes.txt"])
        self.assertEqual(e.media_types, ["image/png", "text/plain"])
        self.assertEqual(e.message_type, "photo")
        self.assertIn("[Attachment 'huge.bin' was not downloaded: over the 0.0001 MB limit.]", e.text)
        self.assertIn("[Attachment 'gone.png' was not downloaded: download failed.]", e.text)
        cached = sys.modules["gateway.platforms.media_cache"].cached
        self.assertEqual(cached[0], (b"png!", "image/png", "pic.png"))
        fetched = [r for r in s.requests if r["path"].startswith("/user_uploads/")]
        self.assertTrue(all(r["auth"] and r["host"] == "chat.example.com" for r in fetched))

    def test_uploads_not_downloaded_unless_authorized(self):
        files = {"/user_uploads/2/ab/pic.png": [(200, b"png!", {"Content-Type": "image/png"})]}
        content = "look [pic.png](/user_uploads/2/ab/pic.png)"
        for authorized in (None, False):
            (a, _), s = self.run_adapter(
                [t.dm(content=content)], expect=1, files=files, authorized=authorized
            )
            self.assertEqual(a.handled[0].media_urls, [])
            self.assertEqual(a.handled[0].message_type, "text")
            self.assertFalse([r for r in s.requests if r["path"].startswith("/user_uploads/")])

    def test_missing_config_is_fatal_not_retryable(self):
        for k in ("ZULIP_SITE", "ZULIP_EMAIL", "ZULIP_API_KEY", "ZULIP_API_URL"):
            os.environ.pop(k, None)
        a = adapter.ZulipAdapter(types.SimpleNamespace(extra={}))
        self.assertFalse(asyncio.run(a.connect()))
        self.assertEqual(a.fatal[0], "config_missing")
        self.assertFalse(a.fatal[2])

    def test_non_http_site_is_fatal_not_retryable(self):
        os.environ.update(ZULIP_SITE="file:///etc", ZULIP_EMAIL="bot@example.com", ZULIP_API_KEY="k")
        os.environ.pop("ZULIP_API_URL", None)
        try:
            a = adapter.ZulipAdapter(types.SimpleNamespace(extra={}))
            self.assertFalse(asyncio.run(a.connect()))
            self.assertEqual(a.fatal[0], "config_invalid")
            self.assertFalse(a.fatal[2])
        finally:
            for k in ("ZULIP_SITE", "ZULIP_EMAIL", "ZULIP_API_KEY"):
                os.environ.pop(k, None)


if __name__ == "__main__":
    unittest.main()
