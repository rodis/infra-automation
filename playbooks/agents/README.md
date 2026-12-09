# playbooks/agents

Agent-tier playbooks: the long-running agents that talk to the owner, as opposed to the
infrastructure they talk *about*.

| playbook | what it does | mutates |
| :-- | :-- | :-- |
| `install_hermes.yml` | installs Hermes Agent as a system service and opens its webhook to named addresses | yes — packages, a system user, upstream's installer, config, a systemd unit, one ufw rule |

## Why this is its own directory

`playbooks/machines` is explicitly "everything that acts on an instance as a *machine*, before
anything cares what it is going to be". This is the opposite end: it cares a great deal what the
host is for, and nothing about the host as a machine. `playbooks/observability` already draws the
same line for collectors.

## Why these hosts are not in a cluster

An agent must not depend on what it reports about. If it ran on the Kubernetes cluster, a cluster
failure would take out both the problem and the notification about it — the same reasoning that
moved the scheduled checks to a VPS (task `agent-vps-scheduled-checks`). The second reason is
storage: the cluster has no StorageClass and no PVCs, and every agent here keeps durable state.

## Order

Nothing here depends on anything else here yet. `install_hermes.yml` expects a host that already
answers SSH with the machine credential on the job template — i.e. the machine-tier work is done.
