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

## Not configured yet

Telegram. The bot credential is blocked on the task `unattended-build-notifications`; the gateway
runs headless until it clears. `hermes_telegram_enabled` exists so turning it on is a variable
rather than a rewrite.
