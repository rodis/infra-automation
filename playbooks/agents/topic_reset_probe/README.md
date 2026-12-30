# topic_reset_probe — THROWAWAY

The code for the **host proof** of ticket `agent-topic-context-binding`: can a plugin of our own,
from `pre_gateway_dispatch`, reset the session of a Telegram topic when a webhook route is posted
to, and drop the delivery? It is not the real plugin and not part of `roles/hermes_agent`.

**Delete this whole directory once the proof is recorded.** Nothing outside it refers to it.

| file | what it is |
| :-- | :-- |
| `probe.yml` | the playbook; one action per run (`-e probe_action=...`) |
| `tasks/` | its task files |
| `files/plugin/` | the throwaway plugin (`plugin.yaml`, `__init__.py`) |
| `files/signed_post.py` | the signed POST, run on the host so the secret stays there |
| `tests/test_probe.py` | offline tests: `python3 playbooks/agents/topic_reset_probe/tests/test_probe.py` |

## Actions

| `probe_action` | does | needs |
| :-- | :-- | :-- |
| `routes` | adds `topic-reset-probe` (agent run, `deliver: log`) and `topic-ask-probe` (`deliver_only`, mirrored, a harmless question) | `probe_thread_id` |
| `plugin` | puts the plugin in `~/.hermes/plugins/topic-reset-probe/`, runs `hermes plugins enable`, checks the running gateway loaded it | — |
| `install` | `routes`, then `plugin` | `probe_thread_id` |
| `post` | one signed POST from the host to its own loopback | `probe_post=reset` or `probe_post=ask` |
| `status` | read-only report, with the plugin's journal | — |
| `remove` | unsets both routes, `hermes plugins remove`, checks the name left `plugins.enabled`, restarts the gateway once | — |

Other variables: `probe_chat_id` (default: `TELEGRAM_HOME_CHANNEL` from Hermes's `.env` on the
host), `probe_method=funnel|store` (default `funnel`, the gateway's own `/new` path),
`probe_restart_to_load=true` (restart the gateway once if enabling alone did not load the plugin).

## How to run it

It works both ways the ticket leaves open, and takes no side:

- **From AWX**, once it is on `main` and a job template points at
  `playbooks/agents/topic_reset_probe/probe.yml` with the Hermes inventory: the action and its
  variables are the launch's extra vars. It needs no credential beyond the machine one; the
  webhook secret is read on the host.
- **From a checkout**, with the owner's exception:
  `ansible-playbook -i <inventory> playbooks/agents/topic_reset_probe/probe.yml -e probe_action=status`

Only builtin modules are used and every path is relative to the playbook.

## Run order (from the ticket's Log)

`probe_thread_id` is the **throwaway** topic's id. The play refuses an id another route on the
host already delivers into, because `post reset` resets that topic's session.

1. Owner: make a throwaway topic, write one exchange in it, give its thread id.
2. `routes` — plugin still absent.
3. `post` `probe_post=reset` → the POST is accepted, `plugin` is `null`, **the topic stays
   silent** (step 5 of the proof; the prompt's answer goes to `gateway.log`).
4. `plugin` → reports whether enabling alone loaded it or a restart was needed (step 1).
5. Owner: tell the agent in the topic a made-up word.
6. `post` `probe_post=reset` → `plugin.ok: true`, old and new session id differ, nothing in the
   topic (steps 2 and 3).
7. `post` `probe_post=ask` → the question arrives in the topic. Owner answers it, with nothing
   typed in between (step 4), then asks for the made-up word (step 3).
8. `remove`. **Then** the owner deletes the topic — never before: a route whose topic is gone
   delivers into General.

## Reading a `post` result

| result | meaning |
| :-- | :-- |
| `status: 202`, `plugin.ok: true` | the hook fired, the session id changed (`sessions[].old` → `new`, `via` says how), the delivery was dropped |
| `status: 202`, `plugin: null` | no plugin record: plugin absent, or the hook did not fire. On the reset route the prompt then ran |
| `status: 202`, `plugin.ok: false` | the hook fired and the reset failed; `plugin.error` and `sessions[].notes` say why. The delivery was still dropped |
| `status: 401 / 403 / 404` | bad signature / route closed / route unknown |

`seconds` is how long the POST waited: the reset runs inside it.

## What the plugin does, and what is not proven

It acts on one route (`settings.json`, written by the playbook). It finds the stored session whose
origin is (telegram, the route's chat id, the route's thread id) and resets it: through
`gateway._handle_reset_command`, handed a stand-in event whose source is the **topic's** stored
origin (handed the webhook event, `/new` would reset the webhook's own session); or, if that
cannot be used, through the session store. The reply `/new` would send is dropped. A probe
delivery is always skipped, also when the reset fails, and every failure is written to the
journal (`journal.jsonl` beside the plugin) and the gateway's log.

Written from a read of Hermes `2e0157dd93` and tested only against fakes shaped like that read.
**None of it has run inside a gateway.** The offline tests prove the plugin's own logic, the
signature, and the playbook's order and refusals against a stub `hermes`; whether the hook
fires, the funnel works from inside it, and `plugins enable` / `plugins remove` behave as read is
what the host proof is for.
