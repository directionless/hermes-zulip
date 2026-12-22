"""A small Zulip API client and the message rules for the Hermes Zulip plugin.

Standard library only, and no Hermes imports, so it can be tested on its own.
"""

import base64
import contextlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

TOPIC_MAX = 60
POLL_TIMEOUT = 90  # seconds; Zulip long-polls and sends heartbeats about every 50 s
REQUEST_TIMEOUT = 30
INCOMING_WEBHOOK_BOT = 2  # Zulip's bot_type for a bot that only posts


class ZulipError(Exception):
    """A failed Zulip request. The message never contains the API key."""

    def __init__(self, message, code=None, status=None):
        super().__init__(message)
        self.code = code
        self.status = status


class Backoff:
    """1 s, doubling to a 60 s ceiling; reset() after a success."""

    def __init__(self, start=1, cap=60):
        self.start, self.cap, self._next = start, cap, start

    def next(self):
        delay = self._next
        self._next = min(self._next * 2, self.cap)
        return delay

    def reset(self):
        self._next = self.start


def clip_topic(topic):
    """Zulip topics are at most 60 characters."""
    return (topic or "")[:TOPIC_MAX]


def _mention_re(me_full_name, silent=False):
    # @**Full Name** or @**Full Name|123**; the silent form is @_**Full Name**.
    prefix = "@_" if silent else "@"
    return re.compile(re.escape(prefix) + r"\*\*" + re.escape(me_full_name) + r"(?:\|\d+)?\*\*")


def is_mentioned(content, me_full_name):
    return bool(me_full_name) and bool(_mention_re(me_full_name).search(content or ""))


def strip_mention(content, me_full_name):
    """Remove the bot's @-mentions from a message."""
    if not me_full_name:
        return (content or "").strip()
    return _mention_re(me_full_name).sub("", content or "").strip()


# A Markdown link to a file uploaded to Zulip: [name](/user_uploads/<realm id>/...), or the same path
# under the server's full URL. Raw message content (apply_markdown=false) has these.
_UPLOAD_LINK = re.compile(r"\[([^\]]*)\]\(((?:https?://([^/\s)]+))?(/user_uploads/\d+/[^)\s]+))\)")


def upload_links(content, site):
    """[(name, path)] for each file uploaded to this server and linked in content, once each. Links to
    other servers are left out: they are not ours to fetch with the bot's key."""
    site_host = urllib.parse.urlparse(site or "").netloc.lower()
    links, seen = [], set()
    for m in _UPLOAD_LINK.finditer(content or ""):
        name, host, path = m.group(1), m.group(3), m.group(4)
        if (host and host.lower() != site_host) or path in seen:
            continue
        seen.add(path)
        name = name.strip() or urllib.parse.unquote(path.rsplit("/", 1)[-1])
        links.append((name, path))
    return links


def _same_email(a, b):
    return (a or "").lower() == (b or "").lower()


def should_handle(msg, me_email, me_full_name):
    """DMs to the bot, and channel messages that @-mention it. Never its own messages."""
    if _same_email(msg.get("sender_email"), me_email):
        return False
    if msg.get("type") == "private":
        return True
    if msg.get("type") == "stream":
        return is_mentioned(msg.get("content"), me_full_name)
    return False


def parse_channels(value):
    """Channel names from a comma-separated setting: trimmed, empties dropped, casefolded (Zulip
    compares channel names without case)."""
    return frozenset(n.strip().casefold() for n in (value or "").split(",") if n.strip())


def is_watched(msg, me_email, watched):
    """A channel message in one of the watched channels (casefolded names, see parse_channels).
    Never its own."""
    if _same_email(msg.get("sender_email"), me_email) or msg.get("type") != "stream":
        return False
    return str(msg.get("display_recipient", "")).casefold() in watched


def topic_key(msg):
    """A key for a channel message's topic, to remember it by: the channel's id (it survives a rename)
    and the topic, lowercased as Zulip compares topics. None for a DM."""
    if msg.get("type") != "stream":
        return None
    channel = msg.get("stream_id") or msg.get("display_recipient")
    return f"{channel}:{clip_topic(msg.get('subject', '')).lower()}"


def is_followup(msg, me_email, followed):
    """A channel message without a mention in a topic the bot follows (a topic it was @-mentioned in).
    Never its own. followed is anything that supports `in`."""
    if _same_email(msg.get("sender_email"), me_email):
        return False
    key = topic_key(msg)
    return key is not None and key in followed


def _dm_others(msg, me_email):
    emails = {
        r["email"] for r in msg.get("display_recipient") or [] if not _same_email(r.get("email"), me_email)
    }
    if not emails:  # a note to self
        emails = {msg.get("sender_email")}
    return sorted(e for e in emails if e)


def reply_target(msg, me_email):
    """Where a reply to msg goes: the same topic, or the same DM without the bot."""
    if msg.get("type") == "stream":
        return {
            "type": "stream",
            "channel": msg["display_recipient"],
            "topic": clip_topic(msg.get("subject", "")),
        }
    return {"type": "private", "to": _dm_others(msg, me_email)}


def chat_id_for(msg, me_email):
    """A chat id that send() can turn back into a destination."""
    if msg.get("type") == "stream":
        return "stream:" + msg["display_recipient"]
    return "dm:" + ",".join(_dm_others(msg, me_email))


def parse_chat_id(chat_id):
    """('stream', channel) or ('dm', 'a@x,b@y')."""
    kind, sep, rest = (chat_id or "").partition(":")
    if not sep or kind not in ("stream", "dm") or not rest:
        raise ValueError(f"not a Zulip chat id: {chat_id!r}")
    return kind, rest


class Client:
    def __init__(self, base_url, email, api_key, host_header=None, refresh_min_interval=30):
        # urlopen also takes file: and custom schemes; only ever talk HTTP.
        if urllib.parse.urlparse(base_url).scheme not in ("http", "https"):
            raise ValueError(f"Zulip URL must be http or https: {base_url!r}")
        self.base_url = base_url.rstrip("/")
        self.email = email
        self.host_header = host_header
        self._api_key = api_key
        self._auth = base64.b64encode(f"{email}:{api_key}".encode()).decode()
        self.queue_id = None
        self.last_event_id = -1
        self._users_by_id = {}
        self._users_by_email = {}
        self._users_refreshed = None
        self._refresh_min_interval = refresh_min_interval
        self._lock = threading.Lock()

    @classmethod
    def for_site(cls, site, api_url, email, api_key):
        """site is the public URL; api_url, if set and different, is where to connect, with the
        Host header of the site (for reaching Zulip's in-cluster Service directly)."""
        site = site.rstrip("/")
        api_url = (api_url or "").rstrip("/")
        if api_url and api_url != site:
            return cls(api_url, email, api_key, host_header=urllib.parse.urlparse(site).netloc)
        return cls(site, email, api_key)

    def __repr__(self):
        return f"Client({self.base_url!r}, {self.email!r})"

    def _scrub(self, text):
        text = str(text)
        for secret in (self._api_key, self._auth):
            if secret:
                text = text.replace(secret, "***")
        return text

    def _new_request(self, method, path, data=None):
        req = urllib.request.Request(self.base_url + path, data=data, method=method)  # noqa: S310 - scheme checked in __init__
        req.add_header("Authorization", "Basic " + self._auth)
        req.add_header("User-Agent", "hermes-zulip")
        if self.host_header:
            req.add_header("Host", self.host_header)
        return req

    @contextlib.contextmanager
    def _errors(self, what):
        """Turn urllib's errors into a ZulipError without the key."""
        try:
            yield
        except urllib.error.HTTPError as e:
            code = msg = None
            try:
                # An error page that isn't Zulip's JSON leaves code and msg unset.
                with contextlib.suppress(OSError, ValueError, AttributeError):
                    payload = json.loads(e.read().decode("utf-8", "replace"))
                    code, msg = payload.get("code"), payload.get("msg")
            finally:
                e.close()
            raise ZulipError(
                self._scrub(f"{what}: HTTP {e.code} {msg or e.reason}"), code=code, status=e.code
            ) from None
        except TimeoutError:
            raise ZulipError(f"{what}: timed out", code="TIMEOUT") from None
        except (urllib.error.URLError, OSError) as e:
            raise ZulipError(self._scrub(f"{what}: {getattr(e, 'reason', e)}")) from None

    def _request(self, method, path, params=None, timeout=REQUEST_TIMEOUT):
        query = urllib.parse.urlencode(params or {})
        if method == "GET":
            req = self._new_request(method, path + ("?" + query if query else ""))
        else:
            req = self._new_request(method, path, query.encode())
        what = f"{method} {path}"
        with (
            self._errors(what),
            urllib.request.urlopen(req, timeout=timeout) as resp,  # noqa: S310 - scheme checked in __init__
        ):
            body = resp.read()
        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError:
            raise ZulipError(f"{what}: response was not JSON") from None
        if payload.get("result") != "success":
            raise ZulipError(self._scrub(f"{what}: {payload.get('msg', 'error')}"), code=payload.get("code"))
        return payload

    # --- identity and users ---

    def me(self):
        """The bot's own record: user_id, email, full_name."""
        return self._request("GET", "/api/v1/users/me")

    def refresh_users(self):
        members = self._request("GET", "/api/v1/users")["members"]
        with self._lock:
            self._users_by_id = {m["user_id"]: m for m in members if "user_id" in m}
            self._users_by_email = {m["email"].lower(): m for m in members if m.get("email")}
            self._users_refreshed = time.monotonic()

    def _lookup(self, user_id, email):
        with self._lock:
            if user_id in self._users_by_id:
                return self._users_by_id[user_id]
            return self._users_by_email.get((email or "").lower())

    def is_bot(self, user_id=None, email=None):
        """Whether a sender is a Zulip bot that could be in a loop with the agent. An incoming-webhook
        bot (bot_type 2: Alertmanager, CI) only posts and can't read, so it counts as a person, and a
        burst of its messages doesn't trip Hermes's bot loop guard. Users are cached; an unknown
        sender refreshes the cache (at most once per refresh_min_interval) and is otherwise taken to
        be a person."""
        user = self._lookup(user_id, email)
        if user is None:
            now = time.monotonic()
            if self._users_refreshed is None or now - self._users_refreshed >= self._refresh_min_interval:
                self.refresh_users()
                user = self._lookup(user_id, email)
        return bool(user and user.get("is_bot") and user.get("bot_type") != INCOMING_WEBHOOK_BOT)

    # --- events ---

    def register(self):
        """Register an event queue for messages. Returns (queue_id, last_event_id)."""
        r = self._request(
            "POST",
            "/api/v1/register",
            {
                "event_types": json.dumps(["message"]),
                "apply_markdown": "false",
            },
        )
        self.queue_id, self.last_event_id = r["queue_id"], r["last_event_id"]
        return self.queue_id, self.last_event_id

    def events(self, queue_id, last_event_id):
        """Long-poll for events after last_event_id. If the queue has expired, register a new one
        (events in the gap are lost) and poll that. Updates queue_id and last_event_id."""
        for attempt in (0, 1):
            try:
                r = self._request(
                    "GET",
                    "/api/v1/events",
                    {
                        "queue_id": queue_id,
                        "last_event_id": last_event_id,
                        "dont_block": "false",
                    },
                    timeout=POLL_TIMEOUT,
                )
            except ZulipError as e:
                if e.code == "TIMEOUT":
                    return []
                if e.code == "BAD_EVENT_QUEUE_ID" and attempt == 0:
                    logger.warning("Zulip event queue expired; registering a new one")
                    queue_id, last_event_id = self.register()
                    continue
                raise
            events = r.get("events", [])
            self.queue_id = queue_id
            self.last_event_id = max([last_event_id] + [e["id"] for e in events if "id" in e])
            return events
        return []

    # --- sending ---

    def send_stream(self, channel, topic, content):
        r = self._request(
            "POST",
            "/api/v1/messages",
            {
                "type": "stream",
                "to": channel,
                "topic": clip_topic(topic),
                "content": content,
            },
        )
        return r.get("id")

    def send_direct(self, to, content):
        r = self._request(
            "POST",
            "/api/v1/messages",
            {
                "type": "direct",
                "to": json.dumps(list(to)),
                "content": content,
            },
        )
        return r.get("id")

    # --- uploads ---

    def download(self, path, max_bytes):
        """The bytes and content type of a file uploaded to Zulip, from its /user_uploads/ path, with
        the bot's key. More than max_bytes is a ZulipError with code TOO_LARGE."""
        if not path.startswith("/user_uploads/"):
            raise ValueError(f"not an upload path: {path!r}")
        what = f"GET {path}"
        opener = urllib.request.build_opener(_SameOriginRedirect)
        with self._errors(what), opener.open(self._new_request("GET", path), timeout=REQUEST_TIMEOUT) as resp:
            declared = resp.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise ZulipError(f"{what}: larger than {max_bytes} bytes", code="TOO_LARGE")
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ZulipError(f"{what}: larger than {max_bytes} bytes", code="TOO_LARGE")
            return data, resp.headers.get_content_type()


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect, but send the key (and the Host override) only to the same host and port.
    Zulip's S3 backend redirects an upload to a signed S3 URL, which must not get them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlparse(newurl).scheme not in ("http", "https"):
            raise urllib.error.HTTPError(newurl, code, f"redirect to a non-HTTP URL: {msg}", headers, fp)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        same_host = urllib.parse.urlparse(newurl).netloc == urllib.parse.urlparse(req.full_url).netloc
        if new is not None and not same_host:
            new.remove_header("Authorization")
            new.remove_header("Host")
        return new


def run_poll_loop(client, deliver, stop, backoff=None):
    """Blocking: register if needed, long-poll, call deliver(event) for each message event, until
    stop (a threading.Event) is set. Network and server errors back off 1 s doubling to 60 s."""
    backoff = backoff or Backoff()
    while not stop.is_set():
        try:
            if client.queue_id is None:
                client.register()
            events = client.events(client.queue_id, client.last_event_id)
            backoff.reset()
        except Exception as e:  # ZulipError carries no key; anything else is logged by type only
            delay = backoff.next()
            logger.warning(
                "Zulip poll failed (%s); retrying in %ss",
                e if isinstance(e, ZulipError) else type(e).__name__,
                delay,
            )
            stop.wait(delay)
            continue
        for event in events:
            if stop.is_set():
                return
            if event.get("type") != "message":
                continue
            try:
                deliver(event)
            except Exception as e:
                logger.warning("Zulip event handler failed: %s", type(e).__name__)
