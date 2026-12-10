# roles/hermes_agent

Installs [Hermes Agent](https://github.com/NousResearch/hermes-agent) as a system service: the
conversational agent that sits between the owner and the `aware-reconciler` process tier.

**On trial (owner, 2026-12-09.)** This exists to find out whether Hermes can be that agent at all,
and the question that decides it is whether a conversation can hand a *structured outcome* back to
the reconciler — see "The open question" below. Until that is answered, the AWX job template and
inventory names are deliberately left open: settling a taxonomy for a tool that may not survive the
trial is work spent twice.

The architecture it belongs to is ADR 0012's amendment *a conversation is a channel, not a stage
kind*. In short: the reconciler is a batch tier that records facts and holds no in-flight state,
a conversation is interactive, and the two cannot run at the same cadence. So the agent holds the
conversation and the reconciler awaits its outcome — and the agent, not the reconciler, is who the
owner talks to.

## Why this host and not the cluster

Hermes keeps durable state (memory, webhook subscriptions, MCP tokens, a delivery ledger) under one
home directory. The Kubernetes cluster has **no persistent storage at all** — no StorageClass, no
PVC — which is already on record as why the CraftMyPDF n8n node dies on every pod restart. An agent
whose entire value is remembering things does not belong there.

The second reason is independence: an agent must not depend on what it reports about. On the
cluster, a cluster failure would take out the problem and the notification about it together.

## The thing this role cannot do

**There is no version pin.** Upstream supports exactly one install method — a source installer
fetched over the network — and documents no way to request a specific release. Checked against the
installation and quickstart docs on 2026-12-09: no PyPI distribution, no `uv tool install`, no
pipx. The only lever is `hermes_channel` (`stable` or `main`), and *"a new install lands on the
latest stable release"*.

So this role is the source of truth for **configuration**, not for **version**. Two things follow,
and both are deliberate:

- the install task is guarded by `creates:`, so an ordinary run converges config and **does not**
  move code — an unguarded install would turn every config run into an unannounced upgrade;
- upgrades are opt-in (`-e hermes_update=true`) and are an unpinned jump to whatever the channel
  offers that day.

What the role does instead is **record** what landed: the installer leaves a git checkout, so the
exact revision is read back and printed, and AWX's job history becomes the account of what is
running. That is also the seam if upstream ever makes pinning possible — it would be a
`git checkout <rev>` in that directory.

Piping a remote script into bash inside a governed estate is worth being uncomfortable about. It is
upstream's only supported path, and accepting it was a deliberate decision (owner, 2026-12-09)
rather than something that crept in.

## The service unit is not ours

`hermes gateway install --system` writes `hermes-gateway.service`, and upstream regenerates it on
update. A hand-written unit here would be silently replaced on the first upgrade, so the role calls
their installer and leaves the unit alone. Upstream also warns that an `ExecStopPost` kill drop-in
causes an infinite restart loop — do not add one.

`systemctl reload hermes-gateway` is **not** a config reload: it maps to SIGUSR1, a graceful drain
and exit. The handler restarts.

## Health

The role waits on `http://127.0.0.1:8644/health` → `{"status":"ok","platform":"webhook"}`.

A real endpoint rather than a PID check, and that is this estate's own scar: n8n's workers "sat
broken for weeks" because liveness checked the wrong thing (task `n8n-worker-liveness`), and Hermes
runs s6-overlay supervising several processes, so PID 1 being alive says very little. Note what it
still does not prove: that the model provider works. A gateway with a dead API key is healthy here
and useless in the chat.

## The role does not write `config.yaml`

It did until 2026-12-09, and that was wrong twice over.

**Hermes owns that file.** It carries a `_config_version` — 57 at the time of writing — and
migrates itself between versions. A hand-written one has no version, so Hermes rejects it:
*"This config predates version 12 and can no longer be auto-migrated."*

**And features write to it themselves.** `hermes webapp` sets `webapp.enabled: true` in it. A
templated file would have silently reverted that on the next run, turning off something the tool
had just turned on — the worst kind of drift, because the tool and the playbook each look correct
in isolation.

So the role converges individual KEYS through `hermes config set`, listed in `hermes_config`, and
reads each with `config get` first so a run reports a change only when there is one. `.env` is
still ours to write: it is plain environment variables with no schema to break.

## The unit is not called `hermes-gateway`

Upstream names it after the home. The default `~/.hermes` gets the clean name; anything else gets
`hermes-gateway-<hash>`. This role's install task runs as root with `HOME` pointed at the service
user's home, which Hermes does not treat as default — so on this host the unit is
`hermes-gateway-6d260b40`.

Job 7924 installed the service correctly and then died on `Could not find the requested service
hermes-gateway`, which aborted the play before the firewall and health-check tasks ran. The role
discovers the name and asserts it found one; nothing assumes it.

## The webapp, not the dashboard

`hermes dashboard` is **deprecated** — upstream says so in its own UI. Its replacement is the
Webapp, which the **gateway serves** when `webapp.enabled` is true, so it needs no second process
and inherits the unit's restart behaviour.

Bound to loopback by default and left that way: upstream's `--insecure` is now a no-op, and *"a
public bind always requires an auth provider"*. Reach it through a tunnel:

```bash
ssh -L 9120:127.0.0.1:9120 <host>
ssh <host> 'sudo -u hermes env HOME=/opt/hermes /opt/hermes/.local/bin/hermes webapp --no-open'
```

The second command mints a one-use link valid for 60 seconds. `hermes webapp password` sets a
reusable login instead.

## Secrets

From an AWX credential, injected as environment variables, matching how `roles/alloy` takes
Spacelift context variables:

| variable | what |
| :-- | :-- |
| `HERMES_ANTHROPIC_API_KEY` | model credential; asserted non-empty |
| `HERMES_WEBHOOK_SECRET` | fallback secret for webhook routes; asserted ≥32 chars |
| `HERMES_TELEGRAM_BOT_TOKEN` | Telegram bot token; asserted non-empty when Telegram is on |

Nothing secret is in this repo. `.env` is written `0600` under `no_log`.

## Network

`hermes_webhook_allow_from` has **no default and is asserted non-empty**. This VPS is on the newer
DreamHost cloud, which has no security groups, so ufw is the only network control between the agent
and the internet.

**TLS is not handled here** (owner, 2026-12-09: "TLS later"). The webhook is plain HTTP carrying an
HMAC signature — integrity, not confidentiality. Until a reverse-proxy verb exists, treat the
payloads as readable in transit and keep the allow-list tight.

## The open question

The reconciler is a batch tier: it does not want a return value, it `await`s a *recorded fact*. So
the intended contract is that a conversation ends with the agent calling an **MCP tool** that
records its outcome, which the reconciler finds on its next pass. That dissolves the one gap in
Hermes's documented surface — a webhook caller gets a delivery status, never a structured result.

**It is also inferred rather than documented.** Upstream documents MCP tools and documents
webhooks; it does not document "an agent run triggered by a webhook reliably calls a write tool and
the caller learns about it out of band". If that does not hold, the three-party shape collapses and
the reconciler goes back to posting directly — losing the context that was the whole point.

Test it before building anything on top of it. The rest of the integration is ordinary work; this
one is load-bearing and unproven.

## Telegram

The webhook is how the **reconciler** reaches the agent. Telegram is how the **owner** does. Both
doors, both with an explicit allow-list.

**Activation is the token's presence, and nothing else.** Upstream's
`plugins/platforms/telegram/gateway_env.py` declares
`ENV_ENABLE_CREDENTIALS = ("TELEGRAM_BOT_TOKEN",)`, and the adapter registers with
`required_env=["TELEGRAM_BOT_TOKEN"]`. So the role writes the token into `.env` and writes
**nothing** into `config.yaml` for Telegram. That restraint is deliberate: this role previously
managed a flat `model` key that `config get` echoed back and Hermes never read (see *The role does
not write `config.yaml`*), and `platforms.telegram.*` keys exist in the source without being the
ones the adapter consults. A key added on the strength of a grep is how that bug happened once
already.

| variable | env var | role |
| :-- | :-- | :-- |
| `hermes_telegram_allowed_users` | `TELEGRAM_ALLOWED_USERS` | numeric user ids; **asserted non-empty** |
| `hermes_telegram_home_channel` | `TELEGRAM_HOME_CHANNEL` | where an *unprompted* message goes; empty = replies only |
| `hermes_telegram_group_allowed_chats` | `TELEGRAM_GROUP_ALLOWED_CHATS` | group chats allowed at all; empty = DMs only |

These three are not secrets and live in `.env` anyway, because that is where upstream reads them
(`telegram_live_gates.py` → `platform_gate_env`). Where a value is read beats where it tidily
belongs.

**The allow-list is the whole authorization model.** Upstream's `AUTHZ` map sets
`allowlist_suppresses_pairing: True`, so naming users explicitly removes the `hermes pairing`
flow — in which a stranger's DM becomes a pending request somebody approves by reflex. A bot
username is public and guessable, and what is behind this one is an agent holding an Anthropic key
and MCP write tools into the invoice process. Hence the assert, the same reflex as
`hermes_webhook_allow_from`.

**Group chats default to off.** An invoice conversation carries the day rate, the total and the
client name; a group topic shows all of it to everyone in the group. Turning it on is a decision,
not a default.

### One topic per process

The owner's layout (2026-12-10): **a topic per process, not a chat per process**. Processes run for
days — invoice 12 sat between `approval_requested` and `data_approved` for a week — so a single
flat conversation interleaves replies belonging to different processes with no way to tell them
apart.

**It works because a topic is a session, and that is verified, not assumed.**
`gateway/session.py:build_session_key` composes
`<ns>:<platform>:<chat_type>[:<chat_id>][:<thread_id>][:<user>]` — **`thread_id` is in the key** —
so each forum topic gets its own session, its own history and its own busy guard. Without that,
topics would be visual tidiness over one shared context, which is the opposite of the point.

Telegram supports this two ways and Hermes handles both: forum topics in a **group**
(`is_forum: true`), and topics inside a **private chat** with the bot (Bot API: "for forum
supergroups *and private chats of bots with forum topic mode enabled*"). We use a group, because
the owner already had one whose only two members are them and the bot.

**Enabling topics on the bot has a trap.** The BotFather UI toggle (Bot Settings → Threads
Settings → Threaded Mode, plus leaving "Disallow users to create new threads" off) did **not**
propagate to the Bot API — `getMe` kept reporting `has_topics_enabled: false`, which is
[hermes-agent #115019](https://github.com/NousResearch/hermes-agent/issues/115019). The fix is to
set the flags through the API instead:

```
POST /bot<token>/setMySettings
{"has_topics_enabled": true, "allows_users_to_create_topics": true}
```

Check with `getMe`, not with the UI. In a group the bot must also be an **administrator** — it was
already, with `can_manage_topics` — otherwise Telegram privacy mode (`can_read_all_group_messages:
false`) silently withholds any message that does not mention it, which reads as the agent ignoring
you.

**What we do NOT configure, and why.** Upstream has `platforms.telegram.extra.group_topics`
(and `dm_topics`) to *declare* topics, which pins their names against session-title auto-rename and
allows per-topic skill binding. The role does not set it: `hermes config set` takes a scalar
`key value` pair and cannot write a structured list, and this role must not hand-write
`config.yaml`. Isolation does not depend on it — that comes from the session key — so the cost is
only that a topic name could be auto-renamed. If that happens, the lever is the scalar
`platforms.telegram.extra.disable_topic_auto_rename`, deliberately not set today because the
rename path it guards is documented for DM topics and ours is a group topic.

### The identifiers are not in this repo

`rodis/infra-automation` is **public**. The Telegram user id resolves to a named personal account
and the chat id identifies a private group, so unlike the host address and the k8s node IPs — which
are infrastructure and stay — those are personal data and are passed from the environment into the
AWX job template's extra_vars. They live in the `agent-ops` item beside the bot token, which is
what the task `unattended-build-notifications` specified all along.

### It is checked, not assumed

A token in `.env` proves nothing — Telegram connects by long-polling, so a typo'd or revoked token
yields a gateway that is green in systemd, `ok` on `/health`, and deaf. The role waits for
`platforms.telegram.state == "connected"` in `~/.hermes/gateway_state.json` (re-stamped every 60s)
and fails with upstream's own `error_message` if it never arrives. Same reflex as the webhook
health check, and the same reason: this estate has a scar from liveness that checked the wrong
thing.
