#!/usr/bin/env python3
"""Read-only status sweep of the estate. One invocation, no mutations.

  ./agent/run.sh python3 agent/estate-status.py

Written because "give the estate a look" was costing a dozen improvised queries and the answer
depended on which ones I happened to think of. This asks the same questions in the same order
every time, so a quiet day and a day I forgot to check something look different.

Three rules it tries hard to honour, all of them learned the hard way in this repo:

  * COLLECTOR LIVENESS COMES FIRST. If the agents are not reporting, every number below is stale
    and reassuring. That section is printed before anything else for that reason.
  * "no data" IS NOT "zero". A query returning nothing means the question could not be answered,
    which is a different fact from the answer being zero, and conflating them is how a healthy
    machine gets rebuilt (rule 8).
  * IT SAYS WHAT IT CANNOT SEE. A status report that only lists what it checked invites the reader
    to assume it checked everything.
"""
import json, os, sys, time, urllib.error, urllib.parse, urllib.request

import metrics   # VictoriaMetrics, behind vmauth on the watcher VPS
import logs      # VictoriaLogs, behind the same vmauth (2026-10-09)

AWX     = (os.environ.get("CONTROLLER_HOST") or "").rstrip("/")
AWXTOK  = os.environ.get("CONTROLLER_OAUTH_TOKEN") or ""

# TARGETS. One sweep per cluster: `estate-status.py` is south (the default, as it always was);
# `estate-status.py production` is the production cluster (2026-09-28). Every cluster-level or
# aggregate query is scoped to the target, because several clusters share one metrics store and an
# unscoped query returns all of them — a scalar() of that is whichever came first.
#
# expected: hosts that must be reporting. Hardcoded on purpose — the point is to notice ABSENCE, and
#   a list derived from what is currently present can never do that. Change it when the estate does.
# nodes: Kubernetes nodes that must be Ready (production: 7 hosts, but k8s-east-etcd-1 is a dedicated
#   etcd member, not a node — see CLAUDE.md, "Production's shape").
# namespaces: where pods, deployments and restarts are graded. None = all (south). Production: the
#   platform only, until application checks exist — its app namespaces carry long-standing app
#   failures that would keep a cluster sweep permanently red (PROPOSED 2026-09-28, owner to approve).
TARGETS = {
    # south became THREE control-plane nodes and no workers on 2026-10-15/16 (task vault:
    # south-three-masters). Until then this listed k8s-south-node-1 and -2, which no longer exist:
    # the sweep raised two alarms for destroyed machines while being blind to master-2 and master-3,
    # which is the exact failure this list is supposed to prevent. `control_plane` is 3 now; it is
    # only read by the apiserver section, which south does not yet enable, but a wrong number that
    # happens to be unused is a trap for whoever enables it.
    "south": dict(
        expected=["k8s-south-master-1", "k8s-south-master-2", "k8s-south-master-3",
                  "k8s-south-postgresql"],
        ksm="k8s-south", hosts="k8s-south-.*", nodes=3, control_plane=3, namespaces=None,
        sections={"alerts", "etcd", "postgres", "awx"}),
    "production": dict(
        expected=["k8s-east-etcd-1", "k8s-east-master-1", "k8s-east-master-2", "k8s-east-node-1",
                  "k8s-north-master-1", "k8s-north-node-1", "k8s-north-node-2"],
        ksm="k8s-production", hosts="k8s-(east|north)-.*", nodes=6, control_plane=3,
        # aware-reconciler added 2026-12-20: the operator runs here and its pods were outside every
        # namespace this graded, so a crash-looping reconciler would not have shown up above.
        namespaces="kube-system|traefik|cert-manager|doppler-operator-system|monitoring|aware-reconciler|n8n",
        sections={"apiserver", "reconciler"}),
}
TARGET = sys.argv[1] if len(sys.argv) > 1 else "south"
if TARGET not in TARGETS:
    # exit 2, not 1. In this file 1 means "reds were found" and 2 means "could not be answered"
    # (see the two sys.exit(2) below and the final line). A bare sys.exit("...") exits 1, so an
    # unknown target — a typo in a DAG's argument — used to be indistinguishable from production
    # having real findings. check-platform-status.py already exits 2 here.
    print(f"usage: {sys.argv[0]} [{'|'.join(TARGETS)}]", file=sys.stderr); sys.exit(2)
T_ = TARGETS[TARGET]
EXPECTED = T_["expected"]

# AWX task pods, one awx_instance_capacity series each. Mirrors `task_replicas` in
# helm-override-files/awx/awx.yml -- 6 until 2cb6911 (2026-09-02) bounded it to 4. Hardcoded for
# the same reason as EXPECTED; change both together or the sweep flags a healthy AWX.
AWX_TASK_REPLICAS = 4

# SCOPE, from the target.
KSM_SEL  = f'instance="{T_["ksm"]}"'           # kube-state-metrics labels series with the CLUSTER
HOST_SEL = f'instance=~"{T_["hosts"]}"'        # host series and every log stream carry the host
NS_SEL   = f',namespace=~"{T_["namespaces"]}"' if T_["namespaces"] else ""
PG_HOST  = 'instance="k8s-south-postgresql"'   # south only

findings = []          # (severity, text) -- severity in {"RED", "AMBER"}
NODATA = object()


def promq(expr):
    """Instant query. Returns list of (labels, float) or NODATA. Never returns 0 for 'unanswerable'."""
    try:
        d = metrics.get("/query", {"query": expr})
    except Exception as e:
        return ("ERROR", str(e)[:80])
    res = (d.get("data") or {}).get("result") or []
    if not res:
        return NODATA
    out = []
    for s in res:
        try:
            out.append((s.get("metric", {}), float(s["value"][1])))
        except (KeyError, ValueError):
            pass
    return out or NODATA


def scalar(expr):
    r = promq(expr)
    if r is NODATA or (isinstance(r, tuple) and r[0] == "ERROR"):
        return r
    return r[0][1]


def logq(stream, line_re, window):
    """Matching lines over `window` from the logs backend (logs.py). 0 = none; a failure is ERROR."""
    try:
        return logs.count(stream, line_re, window)
    except Exception as e:
        return ("ERROR", str(e)[:80])


def fmt(v, unit="", nd=2):
    if v is NODATA:
        return "no data"
    if isinstance(v, tuple) and v[0] == "ERROR":
        return f"QUERY FAILED: {v[1]}"
    return f"{v:.{nd}f}{unit}".rstrip("0").rstrip(".") + ("" if unit else "") if nd else f"{v}{unit}"


def line(label, value, note=""):
    print(f"   {label:<34} {value:>14}   {note}")


def check(label, value, red=None, amber=None, unit="", nd=2, higher_is_worse=True, note=""):
    """Print a value and record a finding. 'no data' is itself a finding, never a pass."""
    if value is NODATA:
        line(label, "no data", "<- unanswerable, not zero")
        findings.append(("AMBER", f"{label}: no data"))
        return
    if isinstance(value, tuple) and value[0] == "ERROR":
        line(label, "QUERY FAILED", value[1])
        findings.append(("RED", f"{label}: query failed"))
        return
    v = f"{value:,.{nd}f}".rstrip("0").rstrip(".") if nd else f"{value:,.0f}"
    mark = ""
    # STRICT on the higher-is-better side. With <= a threshold of 1 fires on the value 1, so
    # `has leader = 1`, `pg_up = 1` and `up = 1` were all reported RED on a healthy estate the
    # first time this ran. A status tool that flags healthy readings is worse than no tool: it
    # trains you to skim the verdict, and the one time it is right you will skim that too.
    if red is not None and ((value >= red) if higher_is_worse else (value < red)):
        mark = "RED"; findings.append(("RED", f"{label} = {v}{unit}"))
    elif amber is not None and ((value >= amber) if higher_is_worse else (value < amber)):
        mark = "amber"; findings.append(("AMBER", f"{label} = {v}{unit}"))
    line(label, v + unit, (mark + "  " if mark else "") + note)


def check_counter(label, selector, red=None, amber=None, recent="15m", long="24h", note="", agg="sum"):
    """A COUNTER graded on the recent window, with the long window as context.

    Same reasoning as the log checks, and added for the same reason: `proposals failed = 55` and
    `container restarts = 10` were both reported RED when every one of those events happened
    around a restart we performed hours earlier. A counter summed over 24h cannot distinguish
    "happening" from "happened", so it makes every deliberate change look like an incident until
    the window rolls past it -- which is precisely how a status tool teaches you to ignore it.
    """
    # `selector` is a raw series selector and the aggregation happens OUTSIDE increase(): a range like
    # [24h] is only valid on a selector. The old form, increase(sum(...)[24h]), is invalid PromQL —
    # Grafana Cloud rejected it, and the rejection below became 0, i.e. "quiet". So "container
    # restarts" read quiet whatever happened; VictoriaMetrics, whose dialect accepts the form, showed
    # 4 restarts in 24h that both backends' raw data agreed on (2026-10-06). `agg` is "sum" for a
    # count across pods, "max" for a counter every etcd member reports for the same event.
    now = scalar(f"{agg}(increase({selector}[{recent}]))")
    day = scalar(f"{agg}(increase({selector}[{long}]))")
    # A failed query or no data is reported as such — check() makes them RED/AMBER — never as zero.
    for v in (now, day):
        if v is NODATA or isinstance(v, tuple):
            check(label, v, red=red, amber=amber, nd=0, note=note)
            return
    if now > 0:
        state, graded = f"{day:,.0f} in {long} - HAPPENING NOW", now
    elif day > 0:
        state, graded = f"{day:,.0f} in {long}, none in last {recent} - historical", 0.0
    else:
        state, graded = "quiet", 0.0
    check(label, graded, red=red, amber=amber, nd=0, note=(note + "  " if note else "") + state)


def section(title):
    print(f"\n\033[1m{title}\033[0m" if sys.stdout.isatty() else f"\n{title}")
    print("   " + "-" * 62)


# ---------------------------------------------------------------- preflight --
# Gate on what this actually reads. Until 2026-10-17 it demanded GRAFANA_URL / GRAFANA_TOKEN, long
# after it had stopped querying Grafana for anything — so an expired Grafana token would have
# stopped the whole sweep with a message naming a system it no longer uses.
for _mod, _name in ((metrics, "metrics"), (logs, "logs")):
    _ok, _missing = _mod.configured()
    if not _ok:
        # Also 2: a missing credential is the monitoring path failing, not the estate being
        # unhealthy. Exiting 1 here would have alerted "findings" the moment a token expired.
        print(f"{_name}: {_missing} not resolved - run me through agent/run.sh", file=sys.stderr)
        sys.exit(2)

print("=" * 70)
print(f"  ESTATE STATUS: {TARGET}  (read-only; mutates nothing)")
print(f"  metrics from: {metrics.describe()}")
print(f"  logs from:    {logs.describe()}")
print("=" * 70)

# ------------------------------------------------- 1. can we see at all? -----
section("1. COLLECTORS  -- read this first; everything below depends on it")
targets = promq(f'up{{{HOST_SEL}}} or up{{{KSM_SEL}}}' + (' or up{job="awx"}' if 'awx' in T_['sections'] else ''))
if isinstance(targets, tuple) and targets[0] == "ERROR":
    print("   CANNOT REACH VICTORIAMETRICS. Nothing below can be trusted.")
    print(f"   query failed: {targets[1]}")
    print("   That is itself the finding: the monitoring path is broken, or the")
    print("   credential is wrong. Check by hand before concluding the estate is fine.")
    sys.exit(2)
if targets is NODATA:
    # The store answered; nothing of this target's is in it. A different fact from an unreachable
    # store, and the message must say which, or the reader goes looking in the wrong place.
    print(f"   NOTHING FROM {TARGET.upper()} IS REPORTING. VictoriaMetrics answered, but no target of this")
    print("   cluster has any series: its collectors are not shipping, or were never installed.")
    print("   Nothing below can be graded.")
    sys.exit(2)

seen, down = {}, []
for m, v in targets:
    inst, job = m.get("instance", "?"), m.get("job", "?")
    seen.setdefault(inst, []).append((job, v))
    if v != 1:
        down.append(f"{job}/{inst}")
line("targets reporting", f"{sum(1 for _, v in targets if v == 1)}/{len(targets)}")
for host in EXPECTED:
    if host not in seen:
        line(f"  {host}", "MISSING", "<- expected host is not reporting at all")
        findings.append(("RED", f"{host} is not reporting"))
for d in down:
    line(f"  {d}", "DOWN")
    findings.append(("RED", f"target down: {d}"))
if not down and all(h in seen for h in EXPECTED):
    line("all expected hosts present", "ok")

# ------------------------------------------------------- 2. thresholds -----
# Until 2026-10-08 this section read Grafana Cloud's alert-rule STATES. Metrics left Grafana Cloud that
# day, its rules lost their data, and three of them (noDataState=Alerting) fired permanently — so this
# report raised "FIRING" every hour about rules that no longer saw anything. The four rules
# (infra-automation playbooks/grafana/alerts/management-plane.json) are evaluated here instead, against
# the metrics backend, with the same thresholds; "for N minutes" becomes the worst value over the
# window. Ranges over expressions use subqueries WITH a step: Prometheus/Mimir reject them without one.
if "alerts" in T_["sections"]:
    section("2. THRESHOLDS  -- the former Grafana Cloud rules, evaluated here")
    rules = [
        ("host not reporting (5m)",       f'max_over_time(up{{{HOST_SEL}}}[5m]) < 1'),
        ("root filesystem < 10% free (15m)",
         f'max_over_time((node_filesystem_avail_bytes{{mountpoint="/",{HOST_SEL}}} / node_filesystem_size_bytes{{mountpoint="/",{HOST_SEL}}})[15m:1m]) < 0.1'),
        ("memory < 10% available (15m)",
         f'max_over_time((node_memory_MemAvailable_bytes{{{HOST_SEL}}} / node_memory_MemTotal_bytes{{{HOST_SEL}}})[15m:1m]) < 0.1'),
        ("CPU steal > 5% (10m)",
         f'min_over_time((sum by (instance) (rate(node_cpu_seconds_total{{mode="steal",{HOST_SEL}}}[5m])))[10m:1m]) > 0.05'),
    ]
    for label, expr in rules:
        r = promq(expr)
        if isinstance(r, tuple) and r[0] == "ERROR":
            line(label, "QUERY FAILED", r[1][:40]); findings.append(("RED", f"{label}: query failed"))
        elif r is NODATA:
            # The comparison filters: no series means no host breaches. Hosts that are not reporting at
            # all are the collectors section's job, which runs first and gates everything below it.
            line(label, "none")
        else:
            hosts = sorted({m.get("instance", "?") for m, _ in r})
            line(label, ", ".join(hosts), "RED")
            findings.append(("RED", f"{label}: {', '.join(hosts)}"))

# ------------------------------------------------------------- 3. hosts -----
section("3. HOSTS")
for h in EXPECTED:
    mem  = scalar(f'100 * node_memory_MemAvailable_bytes{{instance="{h}"}} / node_memory_MemTotal_bytes{{instance="{h}"}}')
    disk = scalar(f'100 * node_filesystem_avail_bytes{{instance="{h}",mountpoint="/"}} / node_filesystem_size_bytes{{instance="{h}",mountpoint="/"}}')
    steal= scalar(f'100 * sum(rate(node_cpu_seconds_total{{instance="{h}",mode="steal"}}[15m]))')
    load = scalar(f'node_load1{{instance="{h}"}}')
    print(f"   {h:<24}", end="")
    for nm, v, red, hib in (("mem free%", mem, 10, False), ("disk free%", disk, 10, False),
                            ("steal%", steal, 5, True), ("load1", load, None, True)):
        if v is NODATA or isinstance(v, tuple):
            print(f" {nm}=?", end=""); findings.append(("AMBER", f"{h} {nm}: no data")); continue
        bad = red is not None and ((v >= red) if hib else (v <= red))
        if bad: findings.append(("RED", f"{h} {nm} = {v:.1f}"))
        print(f" {nm}={v:.1f}{'!' if bad else ''}", end="")
    print()

# -------------------------------------------------------- 4. kubernetes -----
section(f"4. KUBERNETES ({TARGET})")
check("nodes Ready", scalar(f'count(kube_node_status_condition{{{KSM_SEL},condition="Ready",status="true"}} == 1)'),
      red=T_["nodes"], higher_is_worse=False, nd=0, note=f"expected {T_['nodes']}; any node down is worth knowing")
# `or vector(0)` alone is a FALSE GREEN, found on production's first run (2026-12-19): with no
# kube-state-metrics in the cluster at all, count() over nothing fell through to 0 and the row read
# a healthy "0" for a question that could not be asked. `nodes Ready` above has no fallback and
# correctly said "no data" beside it, which is what exposed the difference. The fallback is still
# wanted when KSM IS reporting and there genuinely are no bad pods, so gate it on KSM reporting:
# no KSM series -> the `and on()` yields nothing -> NODATA -> "no data", not 0.
KSM_UP = f'(count(kube_pod_status_phase{{{KSM_SEL}}}) > 0)'
check("pods not Running/Succeeded",
      scalar(f'count(kube_pod_status_phase{{{KSM_SEL}{NS_SEL},phase!="Running",phase!="Succeeded"}} == 1)'
             f' or (vector(0) and on() {KSM_UP})'),
      red=3, amber=1, nd=0)
check_counter("container restarts", f"kube_pod_container_status_restarts_total{{{KSM_SEL}{NS_SEL}}}",
              red=5, amber=1)
check("deployments below desired",
      scalar(f'count(kube_deployment_status_replicas_available{{{KSM_SEL}{NS_SEL}}} < kube_deployment_spec_replicas{{{KSM_SEL}{NS_SEL}}})'
             f' or (vector(0) and on() {KSM_UP})'),
      red=1, nd=0)

# -------------------------------------------------------------- 5. etcd -----
if "etcd" in T_["sections"]:
    section("5. ETCD  -- slow fsync here is CHRONIC (network storage), not news")
    check("has leader", scalar(f'etcd_server_has_leader{{{HOST_SEL}}}'), red=1, higher_is_worse=False, nd=0)
    check_counter("leader changes", "etcd_server_leader_changes_seen_total", red=2, amber=1, agg="max")
    check_counter("proposals failed", "etcd_server_proposals_failed_total", red=20, amber=1, agg="max")
    # Thresholds raised deliberately after the 2026-08-24 batching change. --backend-batch-interval
    # went 100ms -> 500ms, so each commit now carries roughly 8x the work: the DURATION of a commit is
    # expected to be high, and p99 of a per-operation metric is the wrong lens on a change that makes
    # operations bigger and rarer on purpose. Judging it at the old threshold would flag RED forever.
    # What actually improved is below it -- commits/sec collapsed, and apiserver timeouts went to zero.
    check("backend commit p99", scalar(f'histogram_quantile(0.99, sum by (le) (rate(etcd_disk_backend_commit_duration_seconds_bucket{{{HOST_SEL}}}[30m])))'),
          red=2.0, amber=1.0, unit="s", nd=3, note="high BY DESIGN since batching; watch the rate below")
    check("backend commits/sec", scalar(f'rate(etcd_disk_backend_commit_duration_seconds_count{{{HOST_SEL}}}[15m])'),
          red=8, amber=4, nd=2, note="was ~10 before batching, ~1.2 after")
    check("commit load (sec/sec)", scalar(f'rate(etcd_disk_backend_commit_duration_seconds_sum{{{HOST_SEL}}}[15m])'),
          red=0.5, amber=0.25, nd=3, note="fraction of wall time spent committing")
    check("WAL fsync p99", scalar(f'histogram_quantile(0.99, sum by (le) (rate(etcd_disk_wal_fsync_duration_seconds_bucket{{{HOST_SEL}}}[30m])))'),
          unit="s", nd=3, note="chronic ~0.4-0.6s; alert on apiserver timeouts instead")

# ---------------------------------------------------- 5b. api server ------
if "apiserver" in T_["sections"]:
    section("5. API SERVER  -- /readyz includes etcd; production's single etcd member is graded here")
    check("control planes ready (/readyz)",
          scalar(f'count(probe_success{{job="apiserver",{HOST_SEL}}} == 1)'),
          red=T_["control_plane"], higher_is_worse=False, nd=0,
          note=f"expected {T_['control_plane']}; /readyz fails when that control plane cannot reach etcd")

# -------------------------------------------------------- 6. postgresql -----
if "postgres" in T_["sections"]:
    section("6. POSTGRESQL")
    check("pg_up", scalar(f'pg_up{{{PG_HOST}}}'), red=1, higher_is_worse=False, nd=0)
    check("connection headroom",
          scalar(f'sum(pg_settings_max_connections{{{PG_HOST}}}) - sum(pg_settings_superuser_reserved_connections{{{PG_HOST}}}) - sum(pg_stat_database_numbackends{{{PG_HOST}}})'),
          red=10, amber=30, higher_is_worse=False, nd=0)
    check("utilisation",
          scalar(f'100 * sum(pg_stat_database_numbackends{{{PG_HOST}}}) / (sum(pg_settings_max_connections{{{PG_HOST}}}) - sum(pg_settings_superuser_reserved_connections{{{PG_HOST}}}))'),
          red=90, amber=80, unit="%", nd=1)
    check("cache hit ratio",
          scalar(f'100 * sum(pg_stat_database_blks_hit{{{PG_HOST}}}) / clamp_min(sum(pg_stat_database_blks_hit{{{PG_HOST}}}) + sum(pg_stat_database_blks_read{{{PG_HOST}}}), 1)'),
          red=90, amber=98, higher_is_worse=False, unit="%", nd=2)

# --------------------------------------------------------------- 7. awx -----
if "awx" in T_["sections"]:
    section("7. AWX  -- the hands: if this is down, nothing can be repaired")
    check("up", scalar('up{job="awx"}'), red=1, higher_is_worse=False, nd=0)
    check("instances reporting", scalar('count(awx_instance_capacity)'), red=1, amber=AWX_TASK_REPLICAS,
          higher_is_worse=False, nd=0, note=f"expected {AWX_TASK_REPLICAS}")
    check("capacity remaining", scalar('sum(awx_instance_remaining_capacity)'), red=1, amber=30, higher_is_worse=False, nd=0)
    if AWX and AWXTOK:
        try:
            req = urllib.request.Request(f"{AWX}/api/v2/ping/", headers={"Authorization": f"Bearer {AWXTOK}"})
            with urllib.request.urlopen(req, timeout=20) as r:
                line("API answering", f"HTTP {r.status}")
        except Exception as e:
            line("API answering", "FAILED", str(e)[:40]); findings.append(("RED", "AWX API not answering"))

# -------------------------------------------------------------- 8. logs -----
# ------------------------------------------------------- 7b. reconciler -----
# The operator states its health in the status block of its own objects, and that is what is graded
# here. "The pod is Running" is NOT the question: the failure mode that matters is a live operator
# whose timers have stopped, which looks identical to a quiet one from the outside -- the sweep
# reports nothing to do either way. So the signal is the AGE of the last pass.
#
# Thresholds are first cut (2026-12-20) from the timers as configured -- sweep every 5m, the other
# two slower -- set wide enough that one missed tick is not an alarm. Tighten them once there is a
# week of data; a threshold guessed once and never revisited is how a check stops meaning anything.
if "reconciler" in T_["sections"]:
    section("7b. RECONCILER  -- its own objects, and n8n, without which it cannot work")
    for kind, metric, red_h, amber_h in (("task sweep",   "tasksweep_last_sweep",   1.0,  0.5),
                                         ("process",      "process_last_pass",      6.0,  3.0),
                                         ("sender purge", "senderpurge_last_pass",  6.0,  3.0)):
        check(f"{kind}: hours since last pass",
              scalar(f'(time() - max(kube_customresource_{metric}{{{KSM_SEL}}})) / 3600'),
              red=red_h, amber=amber_h, unit="h", nd=2,
              note="the operator is live but idle if this climbs")
    # Phase, graded only where the series exists: if the CRD's phase strings ever differ from the
    # list in the ksm role, this reads "no data" rather than quietly reporting a healthy 0.
    for kind, metric, healthy in (("task sweep",   "tasksweep_phase",   "InSync"),
                                  ("process",      "process_phase",     "Idle"),
                                  ("sender purge", "senderpurge_phase", "Clean")):
        check(f"{kind}: phase {healthy}",
              scalar(f'max(kube_customresource_{metric}{{{KSM_SEL},phase="{healthy}"}})'),
              red=1, higher_is_worse=False, nd=0,
              note=f"0 means the object left {healthy}")
    check("sender purge: refused last pass",
          scalar(f'max(kube_customresource_senderpurge_refused{{{KSM_SEL}}})'),
          red=1, amber=None, nd=0, note="mail the purge would not touch; investigate rather than ignore")

    # n8n is graded HERE, not in a section of its own, because for the reconciler it is not a
    # neighbouring service -- every Gmail search, trash and label call it makes is an n8n webhook.
    # Both sides can be perfectly healthy while the path between them is not, and the only symptom
    # would be a sweep that quietly stops closing tasks. The probe runs from a control plane against
    # the public URL the reconciler itself uses, so DNS, TLS, traefik and the pod are all inside the
    # one answer. A health path, never a webhook: a GET to a webhook runs the workflow behind it.
    check("n8n reachable (the reconciler's dependency)",
          scalar('max(probe_success{job="dependency",instance="n8n"})'),
          red=1, higher_is_worse=False, nd=0,
          note="0 means the reconciler cannot reach Gmail at all")
    check("n8n probe latency",
          scalar('max(probe_duration_seconds{job="dependency",instance="n8n"})'),
          red=5, amber=2, unit="s", nd=2, note="whole path: DNS, TLS, ingress, pod")

section("8. LOGS  -- graded on the last 5m; longer windows are context only")
# Each of these is asked over 6h AND over 30m. The long window says whether it happened; the
# short one says whether it is STILL happening, and only the second is actionable. Without the
# pair, every deliberate change -- a restart, a fix that stopped an error -- reads as a fresh
# problem for hours afterwards, which is exactly how a status report trains you to ignore it.
#
# Each query is DATA — stream matchers plus an optional line regex — rendered by logs.py rather than
# written out at the call site. That existed so the LogQL and LogsQL forms could not drift while both
# were live; they were compared on both backends on 2026-10-09 before switching (task victorialogs),
# and only LogsQL remains.
HOSTS = ("instance", "=~", T_["hosts"])
PGI   = ("instance", "=", "k8s-south-postgresql")
LOG_CHECKS = [
    ("kernel lockups / OOM", [("job", "=", "journal"), HOSTS], "(?i)watchdog|soft lockup|hard lockup|oom-kill|blocked for more than", 1, None),
    *([("postgres FATAL/PANIC", [("job", "=", "postgresql"), PGI, ("level", "=~", "FATAL|PANIC")], None, 100, 1),
    ("postgres rejected logins", [("job", "=", "postgresql"), PGI], "no pg_hba.conf entry", None, 1)] if "postgres" in T_["sections"] else []),
    ("apiserver etcd timeouts", [("job", "=", "pods"), HOSTS, ("container", "=", "kube-apiserver")], "etcdserver: request timed out", 50, 5),
    *([("AWX db errors", [("job", "=", "pods"), HOSTS, ("namespace", "=", "awx")], "OperationalError|remaining connection", 20, 1)] if "awx" in T_["sections"] else []),
]
for label, stream, line_re, red, amber in LOG_CHECKS:
    six, half, now = (logq(stream, line_re, w) for w in ("6h", "30m", "5m"))
    # A failed query is not a quiet log (rule 8). This used to read as 0 — "quiet" — on any error.
    failed = next((v for v in (now, half, six) if isinstance(v, tuple)), None)
    if failed:
        check(label, failed)
        continue

    # Three windows, because two were not enough. Grading on 30m called a 19-SECOND burst
    # "ONGOING" half an hour after it ended -- that was the PostgreSQL restart on 2026-08-24
    # dropping 62 connections, which is a thing that happened, not a thing that is happening.
    # A status report that cannot tell those apart makes every deliberate change look like an
    # incident for the rest of the day.
    if now > 0:
        state, graded = "HAPPENING NOW", now
    elif half > 0:
        state, graded = f"burst in last 30m, stopped ({half:,.0f})", 0.0
    elif six > 0:
        state, graded = f"{six:,.0f} in 6h, none since - historical", 0.0
    else:
        state, graded = "quiet", 0.0
    check(label, graded, red=red, amber=amber, nd=0,
          note=(f"{six:,.0f} in 6h - {state}" if now > 0 else state))

# ------------------------------------------------------------- verdict ------
section("VERDICT")
reds   = [f for s, f in findings if s == "RED"]
ambers = [f for s, f in findings if s == "AMBER"]
if not reds and not ambers:
    print("   Nothing needs attention.")
elif not reds:
    print(f"   Nothing urgent. {len(ambers)} thing(s) worth a look:")
    for f in ambers: print(f"     - {f}")
else:
    print(f"   {len(reds)} thing(s) need attention:")
    for f in reds: print(f"     ! {f}")
    for f in ambers: print(f"     - {f}")

print(f"""
   WHAT THIS CANNOT TELL YOU
     - Thresholds between hourly runs. Section 2 evaluates the former alert rules
       when this runs, not continuously; that is vmalert's job, once it exists.
     - Whether the monitoring itself died. Every number here comes from the metrics backend;
       if ingestion stopped, this reports the last known values as if current.
       That gap needs a dead-man's switch outside the estate.
     - Anything outside this target. This is {TARGET} only.
     - Pod CPU/memory USED. kube-state-metrics reports what the API says is
       desired, not what is consumed; a pod at its limit looks healthy until it
       is OOMKilled.""")
sys.exit(1 if reds else 0)
