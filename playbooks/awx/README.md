# playbooks/awx

Playbooks about AWX itself, rather than about the estate AWX manages.

| playbook | what it does | mutates |
| :-- | :-- | :-- |
| `canary.yml` | proves AWX can execute a job end to end, touching no machine | no — read-only |
| `configure_hermes.yml` | creates the inventory, host, group, credentials and job template for the Hermes agent host | yes — AWX's own configuration |

## Why AWX config lives here at all

`infra-objectives/CLAUDE.md` rule 1: mutate only by invoking a named, pre-existing verb, and when
one does not exist, stop and author it rather than hand-roll the change. AWX's own configuration
had no verb — no terraform for it, nothing but `canary.yml` here — so registering an inventory or a
template meant clicking through the UI or POSTing at the API. Neither leaves anything reviewable
behind, and neither can be re-run to correct drift.

Anything that configures AWX belongs here for the same reason, not just Hermes.

## The bootstrap

A playbook that configures AWX cannot assume AWX can already run it: on a first run there is no
credential pointing at the controller. It does not need one. `awx.awx` reads `CONTROLLER_HOST` and
`CONTROLLER_OAUTH_TOKEN` from the environment, which is exactly what `infra-objectives/agent/run.sh`
injects, so the first run is local:

```bash
cd infra-objectives
./agent/run.sh ansible-playbook ../infra-automation/playbooks/awx/configure_hermes.yml
```

That is still a named verb — the verb is the committed file, not the invocation. Once an AAP
credential exists, later runs can go through AWX like anything else.

## Renaming

Every object name in `configure_hermes.yml` is a variable, because the AWX environment taxonomy is
unsettled (`General` currently means "both clusters", which a standalone VPS is not) and Hermes is
on trial. **Changing a name creates a second object rather than renaming the first** — these
modules take a `new_name` parameter for that, or delete the old one by hand. Do not assume a re-run
with a different name is a rename.

## What `configure_hermes.yml` deliberately does not do

**Install the public half of the SSH key on the target host.** It needs existing access to
bootstrap new access, and it is a mutation on a machine rather than on AWX. Do it knowingly:

```bash
ssh-keygen -t ed25519 -C hermes-awx -f ./hermes-awx          # private half -> agent-ops
ssh-copy-id -i ./hermes-awx.pub vm2592                       # or append to authorized_keys
```

Then put the private half in `agent-ops` and expose it as `HERMES_VM_SSH_KEY`. Do not reuse a
personal key for an unattended service: the playbook asserts the variable is set but cannot tell
whose key it is.
