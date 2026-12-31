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

**And the logs are not in journald.** `journalctl -u hermes-gateway-<hash>` carries the unit's
lifecycle and almost nothing else; the gateway writes its own files under
`/opt/hermes/.hermes/logs/` (`hermes_data_dir`) — `gateway.log` (requests, routes, delivery), `agent.log` (model
calls and tool executions, which is where an MCP read shows up) and `errors.log`. Measured
2026-12-11 while confirming a webhook delivery: the run was invisible to journalctl and fully
recorded in those two files.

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
| `HERMES_WEBHOOK_SECRET` | the secret every webhook route is pinned to, and the gateway's fallback; asserted ≥32 chars. Not just a fallback: `subscribe` generates a per-route secret when `--secret` is omitted, and the verifier prefers it |
| `HERMES_TELEGRAM_BOT_TOKEN` | Telegram bot token; asserted non-empty when Telegram is on |
| `AGENT_TOOLS_TOKEN` | bearer token for the agent-tools service; asserted ≥32 chars when `hermes_mcp_agent_tools_enabled` |

Nothing secret is in this repo. `.env` is written `0600` under `no_log`.

## Network

`hermes_webhook_allow_from` has **no default and is asserted non-empty**. This VPS is on the newer
DreamHost cloud, which has no security groups, so ufw is the only network control between the agent
and the internet.

**The list is the whole truth about that port.** The role adds a rule for each address in it and
removes any other rule that admits an address to the webhook port over tcp
(`tasks/webhook_firewall_prune.yml`), whoever added it. Before 2026-12-29 it only added: a worker
was rebuilt with a new address, the list in `playbooks/awx/configure_hermes.yml` still named the
old one, and the controller's posts were dropped while the old address stayed admitted. The
addresses are typed by hand there and nothing ties them to the cluster, so **a rebuilt worker
means editing that list**. A test that posts from the host itself goes over loopback and proves
nothing about this.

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

**The isolation holds in both directions, and the outbound half took two tries.** A message the
owner sends in a topic gets that topic's session, because `thread_id` is in the session key. A
message *Hermes* sends through a webhook route reaches a topic only if the route is declared in
Hermes's **config**: `hermes webhook subscribe` has `--deliver` and `--deliver-chat-id` and no
thread flag (measured on 2026-12-10; still true of the installed v1.0.0 and of upstream v1.1.2 on
2026-12-31), and a subscribed route therefore delivers into the group's **General** topic.

On 2026-12-10 that was taken for "upstream cannot do it", and the reconciler's `invoice-closed`
announcement landed in General for three weeks, outside the process it is about. The conclusion
was wrong; the next section is how. Since 2026-12-31 every route this role declares is a topic
route, `hermes_webhook_routes` (the subscribed list) is empty, and the old `invoice-closed`
subscription is removed from the host with `hermes webhook remove` — still never by editing
`~/.hermes/webhook_subscriptions.json`, which upstream owns and which holds the routes' HMAC
secrets (owner, 2026-12-10). Task vault: `hermes-webhook-topic-delivery`.

### Routes that ask a question go into their own topic

A question cannot land in General, and the owner found out why on 2026-12-28:
the cleaning question arrived in General, the answer was typed there, and the agent took it for an
answer about the invoice. General is one shared session; with more than one service it cannot tell
whose answer it is holding. So a route that asks is delivered into its service's topic, **and if it
cannot be, it is not created** — General is not a fallback.

The way in is the one the 2026-12-10 investigation did not look at. Hermes reads routes from two
places: the subscriptions file `webhook subscribe` writes, and **`platforms.webhook.extra.routes`
in its config** ("static" routes, which win). A static route can carry
`deliver_extra.message_thread_id`, which the runtime does pass to the Telegram send, and
`mirror_to_session: true`, which copies the delivered message into the topic's own session, so the
session that receives the answer has seen the question. Proven on this host with a throwaway route
on 2026-12-28 (Hermes v1.0.0, `2e0157dd93`): keys accepted, message in the topic and not in
General, `{dates}` rendered, the owner's plain reply understood.

This is not the hand edit of `webhook_subscriptions.json` the owner declined, and it is not
hand-writing `config.yaml` either: each leaf is one scalar set with `hermes config set`
(`tasks/webhook_static_routes.yml`, `hermes_webhook_static_routes`). No secret is set on the
route; it falls back to `WEBHOOK_SECRET`.

| what | where it comes from |
| :-- | :-- |
| the route, its prompt | `hermes_webhook_static_routes` in defaults — edited in git |
| the chat | `hermes_telegram_home_channel` |
| the topic | `hermes_telegram_cleaning_thread_id`, from AWX — **never this repo** |

**Things that are true of it and easy to trip on:**

- **`config set` is live.** Each call is applied to the running gateway at once and restarts the
  webhook listener, so a route exists half-built. The role closes it first (`enabled: false`, which
  upstream answers with 403), sets the thread id before `deliver`, reads every leaf back, and opens
  it last. While it is closed, or during a listener restart, the reconciler is *refused* — its pass
  ends `Failed`, nothing is recorded as asked, and the next pass retries. A run in which nothing
  differs writes nothing. That `enabled: false` is honoured was read from upstream, not seen here;
  the thread-id-before-`deliver` order is what holds if it is not.
- **A route with no thread id is refused by an assert**, digits only and not `1`. It would not be a
  broken route. It would be a working one that asks in General.
- **A deleted or renumbered topic falls back to General** with only a warning in `gateway.log`.
  Nothing in the role can see that.
- **The mirror needs a session to write into.** The owner creates the topic by hand (Hermes only
  creates topics in private chats) and must have written in it once. Only once: a session that
  was reset has a successor at once, and the next mirrored question lands in it with nothing
  typed (see "A topic's session ends with the instance it served").
- **`mirror_to_session` must be a boolean.** Upstream tests `is True`; the text `true` reads back
  the same and means no mirror. The role looks at how it was stored.
- **One bad route stops the whole listener.** Routes are validated when it starts. The way out is
  `hermes_webhook_static_routes_absent`.
- **The agent will reach for the invoice tools unless told not to.** In the proof it called
  `list_cycles` and offered an invoice. The cleaning prompt names those tools as off limits.
- **Hermes's event type is not the body's `event`.** It reads `event_type` or `type`, and logs
  `event=unknown` otherwise. Prompts here use `{dates}` and `{count}`.

**The rule for the next service:** one topic, its question routes and its reset route in one list
beside `hermes_webhook_static_routes`, its thread id from AWX.

### The Invoice topic: the invoice talks to the owner here, not by mail

Until 2026-12-31 the invoice reached the owner by mail four times a cycle and through Hermes once.
Now it starts its conversations in its own topic (owner, 2026-12-31), through three routes in
`hermes_webhook_invoice_routes`, all mirrored into the topic's session:

| route | what it is | body fields (from `aware-reconciler`) |
| :-- | :-- | :-- |
| `invoice-figures` | `deliver_only`: the first proposal, lines and subtotal as computed | `cycle_key`, `period`, `lines`, `subtotal` |
| `invoice-pdf` | `deliver_only`: the rendered PDF's link and the total | `cycle_key`, `period`, `total`, `pdf_url`, `unread` |
| `invoice-closed` | agent run: the closing notice, its old prompt with a hyphen for the dash | `event`, `cycle_key`, `process` |

- **The thread id is the home channel's** (`hermes_telegram_invoice_thread_id`, which defaults to
  `hermes_telegram_home_channel_thread_id`). No new AWX or 1Password value. The switch
  (`hermes_webhook_invoice_routes_enabled`) is on exactly when that id is present, so an install
  run is all it takes. The id must differ from both cleaning topics; the role refuses otherwise.
- **The first proposal is a template, and everything after it is the agent's.** The figures are
  formatted by the reconciler and no model runs: an amount the system computed is never composed
  by the agent. The owner then answers in plain words ("add the train, 45.20", "yes") and the
  topic's agent acts through the invoice tools of the agent-tools service.
- **Each template stands alone.** The mirrored text is all the answering session has seen. So
  each names the invoice, shows the `cycle_key`, says how to answer, and says what a "yes"
  approves — two gates share the topic.
- **`{lines}` is last in the figures message.** A prompt is one line, so nothing can follow the
  rows on a line of its own. Whether line breaks inside a body field render as lines in Telegram
  was not verified when this was written.
- **The PDF arrives as a link**, as the mail carried it, and it expires 7 days after rendering. A
  route delivery is plain text: it cannot attach a file or carry a button.
- **The old subscription is removed last** (`tasks/webhook_subscription_moved.yml`,
  `hermes_webhook_subscriptions_moved`): only for a name among this run's topic routes, only
  after that route reads back open on its thread, and only if `hermes webhook list` still shows
  it. A config route wins over a subscribed one of the same name, so nothing depends on the
  removal; it keeps the list honest and stops General coming back if the config route is ever
  removed. With no thread id nothing is built and nothing is removed.
- **The topic's session is not reset between cycles.** There is no `invoice-reset` route yet.
- **A topic opened before new tools were deployed does not see them** until `/new`: Hermes stores
  the tool list per conversation.

### The Pay topic: templates, not agent runs

The cleaning service is two conversations and they do not share a topic (owner, 2026-12-28): the
daily hours question, and — in a second topic — one recap when a month is complete, then "Did you
make the payment?" once a day until the owner says yes.

The two pay routes (`cleaning-pay-recap`, `cleaning-pay-ask`, in `hermes_webhook_pay_routes`) are
**`deliver_only`**: the rendered template is the message and no model runs. They carry money, and
**an amount is never composed by the agent** — sheet → controller → template → Telegram. The
wording is in defaults, in git. They are mirrored, so the Pay topic's session has seen the
question when the owner answers "yes" and calls `record_cleaning_payment`.

- **Its own thread id and its own switch** (`hermes_telegram_cleaning_pay_thread_id`, from AWX).
  Either topic can exist without the other; the same id for both is refused.
- **`deliver_only` is set after `deliver`.** Upstream rejects `deliver_only` on a route that
  delivers to a log, which is what a route without `deliver` does, and a rejected route stops the
  listener.
- **A template cannot leave a sentence out.** `{unanswered}` is usually empty, so that sentence is
  last. A field the body does not carry stays in the message as its literal `{name}`.

### A topic's session ends with the instance it served

A topic lives for years; the Pay topic spans every month's payment. Its Hermes session would too,
and the agent would answer this month's question with every earlier month in front of it. So when
one instance of the work is finished (a month paid, the asked-about days all answered) the
reconciler's **last step** for that instance is one more POST, to that topic's **reset route**,
and the topic's session is replaced by a fresh one (owner, 2026-12-30). The topic and its
messages in Telegram stay.

Nothing in Hermes does this. `/new` is a command a person types and a bot does not receive its
own messages; core resets a session on its own only after `/stop`. It is done by a plugin of
ours, `files/topic_session_reset/`, which the role installs into
`~/.hermes/plugins/topic-session-reset/` and enables with `hermes plugins enable`
(`tasks/topic_reset_plugin.yml`). In `pre_gateway_dispatch` it sees the delivery, resets the
session of (telegram, the route's chat, the route's thread) through the gateway's own `/new`
path, and **drops the delivery**: no model run, no message.

Proven on this host on 2026-12-30 (Hermes `2e0157dd93`) with a throwaway topic, route and copy of
the plugin: the plugin loaded on `plugins enable` with no restart; the hook fired on a signed
POST; the session was replaced in 0.3 s and the agent no longer knew a word it had been told; a
mirrored question after the reset, with nothing typed in between, was the first row of the new
session and its answer was understood; and with the plugin absent the topic stayed silent.

| route | resets | declared in |
| :-- | :-- | :-- |
| `cleaning-hours-reset` | the Cleaning hours topic | `hermes_webhook_static_routes` |
| `cleaning-pay-reset` | the Cleaning pay topic | `hermes_webhook_pay_routes` |

A reset route sits in its topic's list and takes that topic's thread id and switch, so the id
keeps one copy and the reconciler names a route and nothing else.

- **A reset route is an agent-run route that delivers to a log and is not mirrored**
  (`hermes_webhook_reset_route_defaults`), and the role refuses one marked `reset` in any other
  shape. Agent-run, because a `deliver_only` delivery never reaches the hook. `deliver: log`,
  because **if the plugin is missing, broken or not loaded the delivery is not dropped and the
  route's prompt runs**: its answer then goes to `gateway.log` and the topic stays silent. The
  cost of a broken plugin is one unseen model run per reset and a session that is not reset.
- **The plugin acts only on the routes in `settings.json` beside it**, which the role writes from
  the routes marked `reset`. It is read on every delivery; a missing or broken file means no
  route.
- **The role checks that the running gateway loaded the plugin, after its own restart.** The
  handlers are run before the last tasks for this (`tasks/topic_reset_loaded.yml`): the plugin
  writes its process id into `registered.json`, and the gateway's own id must be there. The
  `hermes` CLI loads plugins too, which is why "enabled" and "a process loaded it" are not enough.
  That a plugin loads again after a restart was not seen in the proof; this check is where it is.
- **The role does not check that a reset still works**, and the reconciler cannot tell either:
  the POST is answered 202 whether the plugin acted or not. The plugin reaches into the gateway
  (`_handle_reset_command`, the session store's entries) without importing anything, so an
  upgrade that renames those leaves it loaded and failing. Each reset writes one line to
  `resets.jsonl` beside the plugin (the last 100, chat id masked) and to the gateway's log;
  `"ok": false` there is the only sign. Accepted by the owner (2026-12-30): Hermes is never
  updated by hand, so an upgrade is a deliberate event, and the thing to do after one is to look
  at the next reset. If the `/new` path fails, the plugin falls back to the session store's own
  reset and says so in that line (`"via": "store"`); that path was never seen on the gateway.
- **What a reset does not clear.** Hermes's memory (`MEMORY.md`, `USER.md`) is one pair for every
  topic and survives it, and `session_search` lets a topic's agent search every stored
  conversation, old ones included. A reset shortens the log the agent is handed each turn. It
  does not make the old conversations unreachable.
- **A topic nobody has written in has no session**, and a reset of it is recorded as
  `"ok": false`, "no stored session". Nothing is wrong.
- **Not tested:** a reset while a turn is running in that topic. The reconciler posts it in a
  pass after the owner's answer was recorded, never in the same request as a question.
- **Resetting a topic by hand** is still `/new` typed in it. The reset routes exist for the
  reconciler; there is no verb here that posts to one.
- **To take the plugin off a host:** `hermes plugins remove topic-session-reset` as the service
  user, and `hermes_topic_reset_enabled: false` so the role does not put it back. The role has no
  task for this.

## The agent-tools service: what the agent can change

The read tool below runs on this host. The tools through which the agent *acts* do not: they run
in Kubernetes, in `aware-reconciler`'s `aware-agent-tools` Deployment, and every later service
registers its tools there. Today they are `get_cleaning_timesheet`, `record_cleaning_hours` — which
writes one number into one **empty** hours cell of an expected work day and refuses everything
else — and `record_cleaning_payment`, which stamps today's date in one month's empty `paid` cell
and takes no amount.

What this role leaves on the host is one registration and one bearer token
(`tasks/mcp_agent_tools.yml`): `hermes mcp add agent-tools --url … --auth header`, with the token
in `.env` under the name Hermes derives from the server name (`MCP_AGENT_TOOLS_API_KEY`) and only a
`${…}` reference in `config.yaml`. The role checks both, and that the tools in
`hermes_mcp_agent_tools_expect` are listed.

- **Off by default, and not inferred from the token** (`hermes_mcp_agent_tools_enabled`). The
  plan keeps the token in place with the tools unregistered; turning them on is an explicit re-run
  of `configure_hermes.yml` with `-e hermes_mcp_agent_tools_enabled=true`.
- **A green run proves the service and the token, not the spreadsheet.** Tools list even when
  their own secrets are missing.
- **The service must be deployed first**: `mcp add` connects before it saves anything.
- **A conversation that is already open does not get the new tools.** Seen in the live test on
  2026-12-28: Hermes stores the tool list with each conversation, so after a tool is added, removed
  or changed, a topic whose conversation was open before the run goes on with the old list. The job
  is green, the role's own check lists the tools, and the agent in that topic still cannot call
  them. Nothing in the role can see or fix this. A new session writes its tool list fresh on its
  first turn (seen 2026-12-30), so the topic catches up when its session is next reset: by the
  reconciler at the end of the instance it is serving (see "A topic's session ends with the
  instance it served"), or at once if the owner sends **`/new`** in the topic. After a tool change
  that cannot wait for the instance to finish, send `/new` in each affected topic; today those are
  Cleaning hours and Cleaning pay. That a *changed* list is picked up by the new session is read
  from that behaviour, not seen: the tools were the same on both sides of the reset that was
  watched.

## The reconciler's read tool

Without it the agent holds a conversation and cannot answer one question about a process. The fit
test faked this with a hand-written server whose state was a Python dict — it answered fluently
and went stale the same day, still reporting `waiting_on: invoice_approved` a day after the owner
had approved. **A confident wrong answer is worse than an error**, which is why the real one
exists and why this role replaces the fixture under the same name (`reconciler`), converging the
registration rather than leaving two servers claiming it.

**One git checkout serves three purposes**, which is why this clones rather than pip-installing
from a URL: the code, `processes/*.yml` (the definitions the reader walks to derive what a cycle
is waiting on) and `deploy/kustomize/base/reconciler/mysql-ca.pem` — required, because
`adapters.mysql_dsn` refuses a CA-less connection rather than falling back to silently plaintext.

**The DSN is in a 0600 file, not in `config.yaml`.** `hermes mcp add` does take
`--env KEY=VALUE`, and what it writes lands in `config.yaml`, which this role keeps for settings
precisely because it is not a secrets file. One launcher script buys the same split `.env`
already keeps.

**`RECONCILER_PROCESSES_DIR` is set explicitly** even though the package has a default, because
that default resolves relative to the module's own file — so an editable install happens to work
and a normal one does not. A difference that works by accident and breaks silently is worth one
line to remove.

### Read-only is a property of the credential, not of the code

ADR 0012's second amendment makes the agent a counterparty, never a second writer. The server
imports only `MysqlMilestones`, and a test in that repo parses its AST to keep it so — but that
is a property of a file an edit can undo. The DSN naming a SELECT-only user is a property the
agent cannot touch, so **the role asserts the DSN names `hermes_mcp_reconciler_expect_user`** and
refuses to install otherwise.

The account is `rods_recon_ro`, and the name is not a style choice: **DreamHost caps a MySQL
username at 16 characters**, and `rods_reconciler` already spends 15.

### MySQL users here cannot be automated, and that is settled

`prod-mysql.rods.me` is `sql20384.dreamhostps.com`, a DreamHost-**managed** MySQL VPS: no root,
no global `CREATE USER`. And DreamHost's public API now offers only the `dns-*` commands —
account, domain, mail, **database and users were all removed** (see the task
`dns-api-access`, which records this with its source). The `mysql-add_user` /
`mysql-add_hostname` commands that older third-party wrappers advertise no longer exist.

So **creating a MySQL user, or editing its allowable hosts, is a panel action**. There is no verb
to write, and a playbook claiming to do it would pass syntax check and fail on first run. Record
the procedure, do not automate it.

One thing that is *not* a blocker, recorded because it was briefly mistaken for one: **vm2592 can
already reach the database.** Its reverse DNS is `vm2592.dreamhost.com`, which matches DreamHost's
default allowable-host pattern `%.dreamhost.com`. A laptop refused with MySQL 1130 proves nothing
about the server — probe from the host that matters.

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
