import base64
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "zulip"))
import zulipapi

ME = "bot-bot@zulip.example.com"
ME_NAME = "Test Bot"
API_KEY = "s3cr3t-api-key-XYZ"


def dm(sender="alice@example.com", to=(ME, "alice@example.com"), content="hi", sender_id=7):
    return {
        "id": 1,
        "type": "private",
        "sender_email": sender,
        "sender_id": sender_id,
        "sender_full_name": "Alice",
        "content": content,
        "display_recipient": [{"email": e, "id": i, "full_name": e} for i, e in enumerate(to)],
    }


def chan(content="hello", sender="alice@example.com", topic="plans", channel="lab"):
    return {
        "id": 2,
        "type": "stream",
        "sender_email": sender,
        "sender_id": 7,
        "sender_full_name": "Alice",
        "content": content,
        "display_recipient": channel,
        "subject": topic,
    }


class MessageRulesTest(unittest.TestCase):
    def test_dm_is_handled(self):
        self.assertTrue(zulipapi.should_handle(dm(), ME, ME_NAME))

    def test_parse_channels(self):
        self.assertEqual(zulipapi.parse_channels(" Alerts , ,deploys"), frozenset({"alerts", "deploys"}))
        self.assertEqual(zulipapi.parse_channels(""), frozenset())

    def test_is_watched(self):
        w = frozenset({"alerts"})
        self.assertTrue(zulipapi.is_watched(chan(channel="Alerts"), ME, w))
        self.assertFalse(zulipapi.is_watched(chan(channel="lab"), ME, w))
        self.assertFalse(zulipapi.is_watched(chan(channel="alerts", sender=ME), ME, w))  # never its own
        self.assertFalse(zulipapi.is_watched(dm(), ME, w))

    def test_ignores_own_message(self):
        self.assertFalse(zulipapi.should_handle(dm(sender=ME), ME, ME_NAME))
        self.assertFalse(zulipapi.should_handle(chan(content=f"@**{ME_NAME}** x", sender=ME), ME, ME_NAME))

    def test_channel_message_without_mention_ignored(self):
        self.assertFalse(zulipapi.should_handle(chan(content="hello everyone"), ME, ME_NAME))
        # a silent mention and a wildcard do not count
        self.assertFalse(zulipapi.should_handle(chan(content=f"@_**{ME_NAME}** fyi"), ME, ME_NAME))
        self.assertFalse(zulipapi.should_handle(chan(content="@**all** hi"), ME, ME_NAME))

    def test_channel_mention_is_handled(self):
        self.assertTrue(zulipapi.should_handle(chan(content=f"@**{ME_NAME}** help"), ME, ME_NAME))
        self.assertTrue(zulipapi.should_handle(chan(content=f"@**{ME_NAME}|12** help"), ME, ME_NAME))
        self.assertEqual(zulipapi.strip_mention(f"@**{ME_NAME}** help me", ME_NAME), "help me")
        self.assertEqual(zulipapi.strip_mention(f"hey @**{ME_NAME}|12**, help", ME_NAME), "hey , help")

    def test_reply_goes_to_same_topic(self):
        t = zulipapi.reply_target(chan(topic="plans", channel="lab"), ME)
        self.assertEqual(t, {"type": "stream", "channel": "lab", "topic": "plans"})

    def test_reply_to_dm_excludes_me(self):
        t = zulipapi.reply_target(dm(to=(ME, "alice@example.com", "bob@example.com")), ME)
        self.assertEqual(t["type"], "private")
        self.assertEqual(sorted(t["to"]), ["alice@example.com", "bob@example.com"])
        self.assertNotIn(ME, t["to"])

    def test_clip_topic_60(self):
        self.assertEqual(zulipapi.clip_topic("short"), "short")
        self.assertEqual(len(zulipapi.clip_topic("x" * 100)), 60)
        self.assertLessEqual(len(zulipapi.clip_topic("é" * 100)), 60)

    def test_followup(self):
        followed = {zulipapi.topic_key(chan(topic="plans"))}
        self.assertTrue(zulipapi.is_followup(chan(topic="PLANS"), ME, followed))
        self.assertFalse(zulipapi.is_followup(chan(topic="lunch"), ME, followed))
        self.assertFalse(zulipapi.is_followup(chan(topic="plans", sender=ME), ME, followed))
        self.assertFalse(zulipapi.is_followup(dm(), ME, followed))
        # the channel's id, when there is one, so a renamed channel keeps its topics
        self.assertEqual(zulipapi.topic_key({**chan(topic="Plans"), "stream_id": 12}), "12:plans")

    def test_upload_links(self):
        site = "https://chat.example.com"
        content = (
            "see [report.pdf](/user_uploads/2/ab/cd/report.pdf) and "
            "[pic](https://chat.example.com/user_uploads/2/ef/pic%201.png), again "
            "[report.pdf](/user_uploads/2/ab/cd/report.pdf), "
            "[](/user_uploads/2/gh/notes%20v2.txt), "
            "[elsewhere](https://evil.example.net/user_uploads/2/x/y.png), "
            "[temp](/user_uploads/temporary/abc/z.png), [web](https://example.org/a.png)"
        )
        self.assertEqual(
            zulipapi.upload_links(content, site),
            [
                ("report.pdf", "/user_uploads/2/ab/cd/report.pdf"),
                ("pic", "/user_uploads/2/ef/pic%201.png"),
                ("notes v2.txt", "/user_uploads/2/gh/notes%20v2.txt"),
            ],
        )
        self.assertEqual(zulipapi.upload_links("", site), [])

    def test_chat_id_roundtrip(self):
        cid = zulipapi.chat_id_for(chan(channel="a:b"), ME)
        self.assertEqual(zulipapi.parse_chat_id(cid), ("stream", "a:b"))
        cid = zulipapi.chat_id_for(dm(to=(ME, "bob@example.com", "alice@example.com")), ME)
        self.assertEqual(zulipapi.parse_chat_id(cid), ("dm", "alice@example.com,bob@example.com"))


class FakeZulip:
    """A scripted Zulip server on 127.0.0.1. responses: path -> list of (status, body) or
    (status, body, headers), consumed in order; the last one repeats. A bytes body is sent as is
    (an uploaded file), anything else as JSON."""

    def __init__(self, responses):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.requests = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                u = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode() if length else ""
                params = {k: v[0] for k, v in parse_qs(u.query or body).items()}
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": u.path,
                        "params": params,
                        "host": self.headers.get("Host"),
                        "auth": self.headers.get("Authorization"),
                    }
                )
                queue = outer.responses.get(u.path, [(404, {"result": "error", "msg": "nope"})])
                status, payload, *headers = queue.pop(0) if len(queue) > 1 else queue[0]
                headers = {"Content-Type": "application/json", **(headers[0] if headers else {})}
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()

    def fake(self, responses):
        s = FakeZulip(responses)
        self.servers.append(s)
        return s

    def test_bad_queue_reregisters(self):
        s = self.fake(
            {
                "/api/v1/register": [
                    (200, {"result": "success", "queue_id": "q1", "last_event_id": -1}),
                    (200, {"result": "success", "queue_id": "q2", "last_event_id": 5}),
                ],
                "/api/v1/events": [
                    (400, {"result": "error", "code": "BAD_EVENT_QUEUE_ID", "msg": "Bad event queue ID: q1"}),
                    (200, {"result": "success", "events": [{"id": 6, "type": "message", "message": dm()}]}),
                ],
            }
        )
        c = zulipapi.Client(s.url, ME, API_KEY)
        q, last = c.register()
        self.assertEqual((q, last), ("q1", -1))
        events = c.events(q, last)
        self.assertEqual([e["id"] for e in events], [6])
        self.assertEqual(c.queue_id, "q2")
        self.assertEqual(c.last_event_id, 6)
        polls = [r for r in s.requests if r["path"] == "/api/v1/events"]
        self.assertEqual(polls[-1]["params"]["queue_id"], "q2")
        self.assertEqual(polls[-1]["params"]["last_event_id"], "5")

    def test_only_http_urls(self):
        for url in ("file:///etc/passwd", "ftp://chat.example.com", "chat.example.com"):
            with self.assertRaises(ValueError):
                zulipapi.Client(url, ME, API_KEY)

    def test_key_not_in_errors(self):
        # a careless server that echoes the credentials back in its error message
        basic = base64.b64encode(f"{ME}:{API_KEY}".encode()).decode()
        s = self.fake(
            {"/api/v1/messages": [(401, {"result": "error", "msg": f"bad key {API_KEY} / {basic}"})]}
        )
        c = zulipapi.Client(s.url, ME, API_KEY)
        with self.assertRaises(zulipapi.ZulipError) as cm:
            c.send_stream("lab", "t", "hi")
        self.assertNotIn(API_KEY, str(cm.exception))
        self.assertNotIn(basic, str(cm.exception))
        self.assertNotIn(API_KEY, repr(cm.exception))
        # and a connection error
        dead = zulipapi.Client("http://127.0.0.1:1", ME, API_KEY)
        with self.assertRaises(zulipapi.ZulipError) as cm:
            dead.send_stream("lab", "t", "hi")
        self.assertNotIn(API_KEY, str(cm.exception))

    def test_bot_sender_marked(self):
        s = self.fake(
            {
                "/api/v1/users": [
                    (
                        200,
                        {
                            "result": "success",
                            "members": [
                                {"user_id": 7, "email": "alice@example.com", "is_bot": False},
                                {"user_id": 9, "email": "other-bot@example.com", "is_bot": True},
                            ],
                        },
                    )
                ]
            }
        )
        c = zulipapi.Client(s.url, ME, API_KEY)
        self.assertTrue(c.is_bot(9, "other-bot@example.com"))
        self.assertFalse(c.is_bot(7, "alice@example.com"))
        self.assertEqual(len([r for r in s.requests if r["path"] == "/api/v1/users"]), 1)  # cached
        self.assertFalse(c.is_bot(99, "new@example.com"))  # unknown: defaults to human

    def test_unknown_sender_refreshes(self):
        s = self.fake(
            {
                "/api/v1/users": [
                    (200, {"result": "success", "members": []}),
                    (
                        200,
                        {
                            "result": "success",
                            "members": [{"user_id": 5, "email": "b@example.com", "is_bot": True}],
                        },
                    ),
                ]
            }
        )
        c = zulipapi.Client(s.url, ME, API_KEY, refresh_min_interval=0)
        self.assertFalse(c.is_bot(1, "x@example.com"))
        self.assertTrue(c.is_bot(5, "b@example.com"))

    def test_host_header_from_site(self):
        s = self.fake({"/api/v1/messages": [(200, {"result": "success", "id": 1})]})
        c = zulipapi.Client.for_site("https://chat.example.com", s.url, ME, API_KEY)
        c.send_stream("lab", "t", "hi")
        self.assertEqual(s.requests[0]["host"], "chat.example.com")
        # no override when the API URL is the site itself
        c2 = zulipapi.Client.for_site("https://chat.example.com", "", ME, API_KEY)
        self.assertEqual(c2.base_url, "https://chat.example.com")
        self.assertIsNone(c2.host_header)

    def test_send_shapes(self):
        s = self.fake({"/api/v1/messages": [(200, {"result": "success", "id": 42})]})
        c = zulipapi.Client(s.url, ME, API_KEY)
        self.assertEqual(c.send_stream("lab", "topic", "hello"), 42)
        c.send_direct(["a@example.com", "b@example.com"], "yo")
        a, b = s.requests
        self.assertEqual(a["params"]["type"], "stream")
        self.assertEqual(a["params"]["to"], "lab")
        self.assertEqual(a["params"]["topic"], "topic")
        self.assertEqual(b["params"]["type"], "direct")
        self.assertEqual(json.loads(b["params"]["to"]), ["a@example.com", "b@example.com"])
        self.assertTrue(a["auth"].startswith("Basic "))

    def test_download(self):
        path = "/user_uploads/2/ab/pic.png"
        s = self.fake({path: [(200, b"\x89PNG-bytes", {"Content-Type": "image/png"})]})
        c = zulipapi.Client.for_site("https://chat.example.com", s.url, ME, API_KEY)
        self.assertEqual(c.download(path, 1000), (b"\x89PNG-bytes", "image/png"))
        self.assertTrue(s.requests[0]["auth"].startswith("Basic "))
        self.assertEqual(s.requests[0]["host"], "chat.example.com")
        with self.assertRaises(zulipapi.ZulipError) as cm:
            c.download(path, 5)
        self.assertEqual(cm.exception.code, "TOO_LARGE")
        with self.assertRaises(ValueError):
            c.download("/api/v1/users", 1000)

    def test_download_errors_carry_status(self):
        s = self.fake({})  # every path is a 404
        c = zulipapi.Client(s.url, ME, API_KEY)
        with self.assertRaises(zulipapi.ZulipError) as cm:
            c.download("/user_uploads/2/ab/gone.png", 1000)
        self.assertEqual(cm.exception.status, 404)

    def test_download_redirect_elsewhere_drops_key(self):
        # Zulip's S3 backend redirects to a signed URL on another host
        s3 = self.fake({"/bucket/pic.png": [(200, b"bytes", {"Content-Type": "image/png"})]})
        z = self.fake({"/user_uploads/2/ab/pic.png": [(302, b"", {"Location": s3.url + "/bucket/pic.png"})]})
        c = zulipapi.Client.for_site("https://chat.example.com", z.url, ME, API_KEY)
        self.assertEqual(c.download("/user_uploads/2/ab/pic.png", 1000), (b"bytes", "image/png"))
        self.assertTrue(z.requests[0]["auth"])
        self.assertIsNone(s3.requests[0]["auth"])
        self.assertNotEqual(s3.requests[0]["host"], "chat.example.com")

    def test_download_redirect_same_host_keeps_key(self):
        z = self.fake(
            {
                "/user_uploads/2/ab/pic.png": [(302, b"", {"Location": "/user_uploads/2/ab/real.png"})],
                "/user_uploads/2/ab/real.png": [(200, b"bytes", {"Content-Type": "image/png"})],
            }
        )
        c = zulipapi.Client.for_site("https://chat.example.com", z.url, ME, API_KEY)
        c.download("/user_uploads/2/ab/pic.png", 1000)
        self.assertTrue(z.requests[1]["auth"])
        self.assertEqual(z.requests[1]["host"], "chat.example.com")


class PollLoopTest(unittest.TestCase):
    def test_errors_back_off_then_deliver(self):
        s = FakeZulip(
            {
                "/api/v1/register": [(200, {"result": "success", "queue_id": "q1", "last_event_id": -1})],
                "/api/v1/events": [
                    (500, {"result": "error", "msg": "boom"}),
                    (200, {"result": "success", "events": [{"id": 0, "type": "message", "message": dm()}]}),
                ],
            }
        )
        self.addCleanup(s.close)
        c = zulipapi.Client(s.url, ME, API_KEY)
        got, stop = [], threading.Event()

        def deliver(ev):
            got.append(ev)
            stop.set()

        t = threading.Thread(
            target=zulipapi.run_poll_loop, args=(c, deliver, stop, zulipapi.Backoff(0.01, 0.05))
        )
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual([e["id"] for e in got], [0])
        self.assertEqual(len([r for r in s.requests if r["path"] == "/api/v1/events"]), 2)


class BackoffTest(unittest.TestCase):
    def test_doubles_to_cap_and_resets(self):
        b = zulipapi.Backoff()
        self.assertEqual([b.next() for _ in range(8)], [1, 2, 4, 8, 16, 32, 60, 60])
        b.reset()
        self.assertEqual(b.next(), 1)


if __name__ == "__main__":
    unittest.main()
