# hermes-zulip

> [!NOTE]
> This project, code and documentation alike, was generated with an LLM.
> It has been tested only as far as the status note below says.
> Caveat emptor: check it yourself before you rely on it.

A [Zulip](https://zulip.com) platform plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent).
It connects a Zulip bot to the Hermes gateway: the agent answers direct messages and @-mentions, and
replies in the same topic.

This is an independent project. It is not affiliated with, endorsed by, or supported by Nous Research
or Zulip.

It uses only the Python standard library, so it needs nothing installed beyond Hermes. It was written
against Hermes v1.0.4.

## Install

The plugin is the `zulip/` directory. Hermes installs a plugin from a git subdirectory, so either form works:

```sh
hermes plugins install directionless/hermes-zulip/zulip
hermes plugins install directionless/hermes-zulip#zulip
```

Then enable it, with `hermes plugins enable zulip` or by listing it in `config.yaml`:

```yaml
plugins:
  enabled: [zulip]
```

Hermes loads user-installed platform plugins only when they are enabled.

### As an image

Each release is also published as a `FROM scratch` image whose root is the plugin folder:
`ghcr.io/directionless/hermes-zulip:<version>`. Mount it as a Kubernetes
[image volume](https://kubernetes.io/docs/tasks/configure-pod-container/image-volumes/) at
`$HERMES_HOME/plugins/zulip`, read-only:

```yaml
volumes:
  - name: zulip-plugin
    image:
      reference: ghcr.io/directionless/hermes-zulip:0.1.0
      pullPolicy: IfNotPresent
containers:
  - name: hermes
    volumeMounts:
      - name: zulip-plugin
        mountPath: /data/hermes/plugins/zulip   # $HERMES_HOME/plugins/zulip
        readOnly: true
```

Pin by digest if you can. You still need `plugins.enabled: [zulip]`.

## Configuration

Create a bot in Zulip (a generic bot is fine), subscribe it to the channels it should answer in, and set:

| Variable | |
| --- | --- |
| `ZULIP_SITE` | Required. The server's URL, for example `https://chat.example.com`. |
| `ZULIP_EMAIL` | Required. The bot's email address. |
| `ZULIP_API_KEY` | Required. The bot's API key. |
| `ZULIP_API_URL` | Optional. Where to connect, if not `ZULIP_SITE`. When it differs, every request carries `Host:` set to `ZULIP_SITE`'s host, so a client can reach Zulip through an internal address (for example a Kubernetes Service) while Zulip still sees its public name. |
| `ZULIP_WATCH_CHANNELS` | Optional. Comma-separated channel names (case doesn't matter). Every message in these reaches the agent, not just mentions. Subscribe the bot to them. |

## Behaviour

- It answers direct messages sent to the bot, and channel messages that @-mention it
  (`@**Bot Name**`). It ignores its own messages. A silent mention (`@_**Bot Name**`) and
  `@**all**` do not count.
- Once it is @-mentioned in a topic, it follows that topic: later messages there reach it without a
  mention, as in Hermes's Discord and Slack adapters. Their text starts with
  `(not addressed to you)`. That includes other bots' messages: agents may talk as long as they like.
- The agent may stay silent, by replying with exactly `[SILENT]`, on a follow-up and on any message
  from another bot: these are marked `reply_expected=False`, and the platform hint tells the agent.
  So each agent decides when a conversation with another agent is done. When a person @-mentions or
  DMs it, silence gets Hermes's fallback notice instead. Hermes's own bot loop guard
  (`gateway.bot_loop_guard` in `config.yaml`) still applies on top; its defaults end agent
  conversations after one exchange (`bot_replies_expect_reply: false`) or four hops (`max_hops`). Followed topics
  are kept in `$HERMES_HOME/zulip_threads.json` (the most recent 500), keyed by channel id and topic.
  Other messages without a mention, in channels it doesn't watch, are ignored.
- Every message in a watched channel (`ZULIP_WATCH_CHANNELS`) reaches the agent without a mention and
  without the `(not addressed to you)` prefix: an alerts channel, say. It may stay silent on them
  (`reply_expected=False`), and its own messages there are ignored, so its replies don't loop back.
- A reply goes to the same topic, or to the same direct message conversation. Topics are clipped to
  Zulip's 60 characters, and long replies are split into several messages.
- Each channel topic is one shared conversation (chat `stream:<channel>`, `thread_id` the topic). A
  direct message conversation is chat `dm:<emails>`.
- The sender's name and email go to the agent with each message.
- Files uploaded to the Zulip server and linked in a message (`/user_uploads/...`) are downloaded
  with the bot's key into Hermes's media cache. They reach the agent as attachments, so images go to
  vision; the agent couldn't open the links itself without logging in. As in Hermes's Mattermost
  adapter, this happens only when the gateway explicitly authorizes the sender, and Hermes's inbound
  media size cap applies. A file that isn't downloaded (too big, or the request failed) gets a note
  in the message text. Links to other servers are left alone. If Zulip redirects the download to
  another host (its S3 backend does), the key is not sent there.
- Senders that are Zulip bots are marked `is_bot`, so Hermes's bot loop guard applies when two agents
  talk to each other. Incoming-webhook bots (Alertmanager, CI) are not: they only post and can't
  read, so they can't be in a loop, and a burst of alerts mustn't trip the guard. Post alerts with an
  incoming-webhook bot for that reason; a generic bot's burst is rate-limited like any agent's. The plugin reads each user's `is_bot` from `GET /users`, caches it, and refreshes
  when it sees an unknown sender.
- Network errors back off from 1 s doubling to 60 s. If the event queue expires, a new one is registered;
  messages sent during the gap are not replayed. The API key never appears in logs or error messages.

## Authorization

The plugin does not register `allowed_users_env` or `allow_all_env`. Who may talk to the agent is
decided by Hermes's `GATEWAY_*` settings, such as `GATEWAY_ALLOWED_USERS`. By default the gateway
denies everyone. `GATEWAY_ALLOW_ALL_USERS=true` lets everyone on the Zulip server, including other
bots, talk to the agent: use it only when that is what you want, for example on a private server.

## Development

`make help` lists the targets. Once per clone, turn on the git hooks, which run `make lint workflows guard` on
commit and `make test vuln` on push:

```sh
make hooks
make check   # what CI runs: ruff, the guard, the tests, and pip-audit once there are dependencies
```

The checks need `brew install ruff actionlint zizmor`. The plugin imports only the
standard library and Hermes's `gateway`; `scripts/check_imports.py` fails on anything else.

To release, run `make release-patch` (or `-minor`, `-major`) on an up-to-date `main`. It writes the
version into `zulip/plugin.yaml`, commits, tags, and pushes both; the tag's workflow pushes the image and
publishes the GitHub release.

`zulip/zulipapi.py` holds all the Zulip logic and does not import Hermes. `zulip/adapter.py` is the
glue to Hermes's `BasePlatformAdapter`; its test runs against stand-ins for Hermes's gateway modules.

## License

MIT. See [LICENSE](LICENSE).
