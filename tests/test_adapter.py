"""Glue test for adapter.py against stand-ins for Hermes's gateway modules.

The stubs follow gateway/platforms/base.py, event.py and session.py of Hermes v1.0.4 for the parts the
adapter uses. The real modules need much of Hermes installed, so this does not import them.
"""

import asyncio
import os
import sys
import types
import unittest
from dataclasses import dataclass
from typing import Any

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "zulip"))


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

    @dataclass
    class MessageEvent:
        text: str
        message_type: Any = None
        source: Any = None
        raw_message: Any = None
        message_id: str | None = None
        timestamp: Any = None

    mods = {
        "gateway": types.ModuleType("gateway"),
        "gateway.config": types.SimpleNamespace(Platform=lambda v: v),
        "gateway.platforms": types.ModuleType("gateway.platforms"),
        "gateway.platforms.base": types.SimpleNamespace(BasePlatformAdapter=Base, SendResult=SendResult),
        "gateway.platforms.event": types.SimpleNamespace(
            MessageEvent=MessageEvent, MessageType=types.SimpleNamespace(TEXT="text")
        ),
    }
    for k, v in mods.items():
        sys.modules.setdefault(k, v)


_install_stubs()
import adapter  # noqa: E402
import test_zulipapi as t  # noqa: E402


class AdapterTest(unittest.TestCase):
    def run_adapter(self, event_msgs, send_to=None, expect=0):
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
            }
        )
        self.addCleanup(s.close)
        os.environ.update(
            ZULIP_SITE="https://chat.example.com",
            ZULIP_EMAIL=t.ME,
            ZULIP_API_KEY=t.API_KEY,
            ZULIP_API_URL=s.url,
        )

        async def go():
            a = adapter.ZulipAdapter(types.SimpleNamespace(extra={}))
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
