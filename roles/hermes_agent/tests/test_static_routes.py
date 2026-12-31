#!/usr/bin/env python3
"""Offline tests for the topic ("static") webhook routes — no Hermes, no host, no network.

Run: python3 roles/hermes_agent/tests/test_static_routes.py     (needs ansible-playbook on PATH)

The real tasks/webhook_static_routes.yml is run against a STUB `hermes` whose `config
get/set/unset` keep their state in a file and log every call. The stub also keeps a subscription
store behind `webhook list/subscribe/remove`, for the routes that moved from a subscription to a
topic route (tasks/webhook_subscription_moved.yml) and for tasks/webhook_routes.yml. What that can prove is the role's
own logic — above all THE ORDER of the writes, which matters because the real `config set`
applies to the running gateway at once: a route must be closed before it is changed, must know
its topic before it can deliver, and must be opened last. What it cannot prove is anything about
Hermes itself; that was the proof on the host (2026-12-28, v1.0.0).
"""
import http.server, json, os, shutil, subprocess, sys, tempfile, textwrap, threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROLE = os.path.dirname(HERE)
BASE = "platforms.webhook.extra.routes."

STUB = r'''#!/usr/bin/env python3
import json, os, sys
home = os.path.join(os.environ["HOME"], ".hermes")
state_file, log_file = os.path.join(home, "state.json"), os.path.join(home, "calls.log")
state = json.load(open(state_file)) if os.path.exists(state_file) else {}
if sys.argv[1] == "webhook":
    subs_file = os.path.join(home, "webhook_subscriptions.json")
    subs = json.load(open(subs_file)) if os.path.exists(subs_file) else {}
    act = sys.argv[2]
    if act == "list":
        for name, sub in subs.items(): print("  * %s\n    Deliver: %s" % (name, sub.get("deliver", "log")))
        sys.exit(0)
    open(log_file, "a").write(json.dumps(["webhook", act, sys.argv[3]]) + "\n")
    if act == "remove":
        if sys.argv[3] not in subs: print("  No subscription named '%s'." % sys.argv[3])
        elif not os.environ.get("STUB_REMOVE_NOOP"): del subs[sys.argv[3]]
    elif act == "subscribe":
        opt = dict(zip(sys.argv[4::2], sys.argv[5::2]))
        subs[sys.argv[3]] = {"secret": opt.get("--secret"), "deliver": opt.get("--deliver", "log"), "prompt": opt.get("--prompt")}
    json.dump(subs, open(subs_file, "w"))
    sys.exit(0)
assert sys.argv[1] == "config", sys.argv
act, key = sys.argv[2], sys.argv[3]
def coerce(v):
    if os.environ.get("STUB_STRING_BOOL"): return v
    return {"true": True, "false": False}.get(v.lower(), int(v) if v.lstrip("-").isdigit() else v)
def dump(d, depth=0):
    out = ""
    for k, v in d.items():
        if isinstance(v, dict): out += "  " * depth + k + ":\n" + dump(v, depth + 1)
        elif isinstance(v, bool): out += "  " * depth + "%s: %s\n" % (k, "true" if v else "false")
        elif isinstance(v, int): out += "  " * depth + "%s: %d\n" % (k, v)
        else: out += "  " * depth + "%s: '%s'\n" % (k, str(v).replace("'", "''"))
    return out
def save():
    json.dump(state, open(state_file, "w"))
    tree = {}
    for k, v in state.items():
        node = tree
        parts = k.split(".")
        for p in parts[:-1]: node = node.setdefault(p, {})
        node[parts[-1]] = v
    open(os.path.join(home, "config.yaml"), "w").write(dump(tree))
if act == "get":
    under = {k: v for k, v in state.items() if k == key or k.startswith(key + ".")}
    if not under: sys.exit(1)
    print(state[key] if key in state else json.dumps(under))
else:
    open(log_file, "a").write(json.dumps(sys.argv[2:]) + "\n")
    if act == "set":
        if key.endswith(os.environ.get("STUB_DROP", "\0")): sys.exit(0)   # a write that does not stick
        state[key] = coerce(sys.argv[4])
    elif act == "unset":
        for k in [k for k in state if k == key or k.startswith(key + ".")]: del state[k]
    save()
'''

PLAY = textwrap.dedent('''\
    - hosts: localhost
      connection: local
      gather_facts: false
      vars_files: ["{role}/defaults/main.yml"]
      handlers:
        - name: Restart hermes gateway
          ansible.builtin.debug: {{msg: restart}}
      tasks:
        - ansible.builtin.include_tasks: "{role}/tasks/{tasks}"
''')


class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"ok"}')

    def log_message(self, *a):
        pass


def main():
    if not shutil.which("ansible-playbook"):
        print("SKIP: ansible-playbook not on PATH"); return 0
    work = tempfile.mkdtemp(prefix="hermes-static-")
    home = os.path.join(work, "home"); data = os.path.join(home, ".hermes"); os.makedirs(data)
    stub = os.path.join(work, "hermes"); open(stub, "w").write(STUB); os.chmod(stub, 0o755)
    plays = {}
    for tasks in ("webhook_static_routes.yml", "webhook_routes.yml", "webhook_subscription_moved.yml"):
        plays[tasks] = os.path.join(work, "play-" + tasks)
        open(plays[tasks], "w").write(PLAY.format(role=ROLE, tasks=tasks))
    subs_file = os.path.join(data, "webhook_subscriptions.json")

    def subscribed(names=None):
        """Seed the subscription store (names given), or read it."""
        if names is not None:
            json.dump({n: {"secret": "s" * 40, "deliver": "telegram"} for n in names}, open(subs_file, "w"))
        return sorted(json.load(open(subs_file))) if os.path.exists(subs_file) else []
    srv = http.server.HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def reset():
        for f in os.listdir(data):
            os.remove(os.path.join(data, f))

    def run(thread="731", pay=None, env=None, invoice=None, tasks="webhook_static_routes.yml", **extra):
        log = os.path.join(data, "calls.log")
        if os.path.exists(log): os.remove(log)
        ev = {"hermes_home": home, "hermes_cli": stub, "ansible_become": False,
              "hermes_telegram_home_channel": "-1001234567890", "hermes_webhook_port": srv.server_port,
              "hermes_telegram_cleaning_thread_id": thread, "hermes_webhook_static_routes_enabled": thread is not None,
              "hermes_telegram_cleaning_pay_thread_id": pay or "", "hermes_webhook_pay_routes_enabled": pay is not None,
              # the invoice topic is the home channel's: its thread id is the switch
              "hermes_telegram_home_channel_thread_id": invoice or "",
              **extra}
        if thread is None: ev["hermes_telegram_cleaning_thread_id"] = ""
        r = subprocess.run(["ansible-playbook", "-i", "localhost,", plays[tasks], "-e", json.dumps(ev)],
                           capture_output=True, text=True, env={**os.environ, "HOME": home, **(env or {})})
        calls = [json.loads(l) for l in open(log)] if os.path.exists(log) else []
        state = json.load(open(os.path.join(data, "state.json"))) if os.path.exists(os.path.join(data, "state.json")) else {}
        return r.returncode, calls, state, r.stdout + r.stderr

    failures = []

    def check(name, ok, detail=""):
        print(("ok   " if ok else "FAIL ") + name)
        if not ok: failures.append(name); print("     " + str(detail)[-1500:])

    R = BASE + "cleaning-hours."
    keys = lambda calls: [(c[0], c[1][len(BASE):]) for c in calls]
    # the writes to ONE route: "cleaning-hours." must not also match "cleaning-hours-reset."
    of = lambda calls, name: [(a, k) for a, k in keys(calls) if k.startswith(name + ".")]
    X = BASE + "cleaning-hours-reset."

    # 1. a fresh route: closed first, topic before delivery, opened last
    rc, calls, state, out = run()
    want = [("set", "cleaning-hours." + k) for k in ("enabled", "deliver_extra.message_thread_id",
            "deliver_extra.chat_id", "mirror_to_session", "prompt", "deliver", "deliver_only", "enabled")]
    check("fresh route is written in the safe order", rc == 0 and of(calls, "cleaning-hours") == want, (keys(calls), out))
    hours = [c for c in calls if c[1].startswith(R)]
    check("it is closed first and opened last", hours and hours[0][2] == "false" and hours[-1][2] == "true", calls)

    # 1b. its topic's reset route is built in the same run, in the only shape that is safe
    check("the reset route is written in the same safe order",
          of(calls, "cleaning-hours-reset") == [(a, k.replace("cleaning-hours.", "cleaning-hours-reset.")) for a, k in want], keys(calls))
    check("the reset route is an agent-run route that delivers to a log and is not mirrored",
          state.get(X + "deliver") == "log" and state.get(X + "deliver_only") is False
          and state.get(X + "mirror_to_session") is False and state.get(X + "enabled") is True, state)
    check("the reset route carries its topic's thread id and chat, one copy of each",
          state.get(X + "deliver_extra.message_thread_id") == 731 and state.get(X + "deliver_extra.chat_id") == -1001234567890, state)
    check("the reset route's prompt asks for nothing and renders nothing",
          "{" not in state.get(X + "prompt", "{") and "Do not call any tool" in state[X + "prompt"]
          and "do not send any message" in state[X + "prompt"] and "\n" not in state[X + "prompt"], state.get(X + "prompt"))
    check("the mirror check counts only the mirrored routes", "Refuse a mirror flag stored as text" in out and rc == 0, out)
    check("the leaves hold what was asked for", state.get(R + "deliver_extra.message_thread_id") == 731
          and state.get(R + "deliver_extra.chat_id") == -1001234567890 and state.get(R + "mirror_to_session") is True
          and state.get(R + "deliver") == "telegram" and state.get(R + "enabled") is True
          and state.get(R + "deliver_only") is False, state)
    prompt = state.get(R + "prompt", "")
    check("the prompt arrives whole, on one line, with its fields unrendered",
          "{dates}" in prompt and "{count}" in prompt and "\n" not in prompt and prompt.endswith("ask which."), prompt)
    check("the prompt steers away from the invoice tools and reads the sheet first",
          "list_cycles" in prompt and "get_cycle_state" in prompt and "do not call" in prompt
          and prompt.index("get_cleaning_timesheet") < prompt.index("record_cleaning_hours")
          and "{event}" not in prompt, prompt)
    check("no secret is set on the route", not any("secret" in k for k in state), state)

    # 2. nothing differs: nothing is written, so the listener is not restarted
    rc, calls, state, out = run()
    check("a second run writes nothing", rc == 0 and calls == [], (calls, out))

    # 3. one leaf changes: close, that leaf, open
    rc, calls, state, out = run(thread="812")
    check("a changed thread id is closed, set, opened",
          rc == 0 and of(calls, "cleaning-hours") == [("set", "cleaning-hours.enabled"), ("set", "cleaning-hours.deliver_extra.message_thread_id"),
                                      ("set", "cleaning-hours.enabled")] and state[R + "deliver_extra.message_thread_id"] == 812, (calls, out))
    check("the reset route follows its topic's new thread id",
          of(calls, "cleaning-hours-reset") == [("set", "cleaning-hours-reset.enabled"), ("set", "cleaning-hours-reset.deliver_extra.message_thread_id"),
                                                ("set", "cleaning-hours-reset.enabled")] and state[X + "deliver_extra.message_thread_id"] == 812, (calls, out))

    # 4. no thread id: refused before anything is touched
    for bad, why in (("", "empty"), ("1", "General"), ("abc", "not a number"), ("73 1", "has a space")):
        reset()
        rc, calls, state, out = run(thread=bad)
        check("thread id %r (%s) is refused and nothing is written" % (bad, why),
              rc != 0 and calls == [] and state == {} and "would deliver into General" in out, (rc, calls, out))

    # 5. a write that does not stick: the route stays closed
    reset()
    rc, calls, state, out = run(env={"STUB_DROP": "deliver_extra.message_thread_id"})
    check("a leaf that does not read back leaves the route closed",
          rc != 0 and state.get(R + "enabled") is False and "did not read back" in out, (state, out))
    rc, calls, state, out = run()
    check("the next good run completes it and opens it", rc == 0 and state.get(R + "enabled") is True
          and state.get(R + "deliver_extra.message_thread_id") == 731 and calls[-1][2] == "true", (calls, state, out))

    # 6. left closed with every leaf right: only opened
    json.dump({**state, R + "enabled": False}, open(os.path.join(data, "state.json"), "w"))
    rc, calls, state, out = run()
    check("a complete but closed route is only opened", rc == 0 and calls == [["set", R + "enabled", "true"]], (calls, out))

    # 7. the mirror flag stored as text is caught
    reset()
    rc, calls, state, out = run(env={"STUB_STRING_BOOL": "1"})
    check("a mirror flag stored as text fails the run", rc != 0 and "unquoted boolean" in out, out)

    # 8. removal by name
    reset(); run()
    rc, calls, state, out = run(hermes_webhook_static_routes=[],
                                hermes_webhook_static_routes_absent=["cleaning-hours", "cleaning-hours-reset"])
    check("routes declared absent are unset and the gateway restarted",
          rc == 0 and calls == [["unset", BASE + "cleaning-hours"], ["unset", BASE + "cleaning-hours-reset"]]
          and state == {} and "restart" in out, (calls, state, out))

    # 9. a prompt `config set` would parse as YAML is refused
    reset()
    for bad in ("{dates} are missing", "line one\nline two"):
        rc, calls, state, out = run(hermes_webhook_static_routes=[{"name": "x", "thread_id": "731", "prompt": bad}])
        check("prompt %r is refused" % bad[:12], rc != 0 and calls == [], (calls, out))

    # 10. the pay topic: two template-only routes, in their own topic
    reset()
    rc, calls, state, out = run(pay="902")
    P, A = BASE + "cleaning-pay-recap.", BASE + "cleaning-pay-ask."
    check("hours and pay routes are all built", rc == 0 and all(state.get(x + "enabled") is True for x in (R, P, A)), (state, out))
    check("pay routes go to the pay topic, hours to its own",
          state.get(P + "deliver_extra.message_thread_id") == 902 and state.get(A + "deliver_extra.message_thread_id") == 902
          and state.get(R + "deliver_extra.message_thread_id") == 731, state)
    check("pay routes are template-only and mirrored; the hours route still runs the agent",
          state.get(P + "deliver_only") is True and state.get(A + "deliver_only") is True and state.get(R + "deliver_only") is False
          and state.get(P + "mirror_to_session") is True and state.get(A + "mirror_to_session") is True, state)
    recap_calls = [k for a, k in keys(calls) if k.startswith("cleaning-pay-recap.")]
    check("deliver_only is set after deliver, and the route is opened last",
          recap_calls.index("cleaning-pay-recap.deliver") < recap_calls.index("cleaning-pay-recap.deliver_only")
          and recap_calls[0].endswith(".enabled") and recap_calls[-1].endswith(".enabled")
          and recap_calls.index("cleaning-pay-recap.deliver_extra.message_thread_id") < recap_calls.index("cleaning-pay-recap.deliver"),
          recap_calls)
    import re
    fields = lambda t: sorted(set(re.findall(r"\{([a-z_]+)\}", t)))
    check("the recap template carries exactly the body's fields",
          fields(state[P + "prompt"]) == ["amount", "hours", "month", "rate", "unanswered", "year_amount", "year_hours"], state[P + "prompt"])
    check("the pay question carries exactly the body's fields",
          fields(state[A + "prompt"]) == ["amounts", "months"] and "Did you make the payment" in state[A + "prompt"], state[A + "prompt"])
    rc, calls, state, out = run(pay="902")
    check("a second run with both topics writes nothing", rc == 0 and calls == [], (calls, out))

    # 11. the topics arrive separately
    reset()
    rc, calls, state, out = run()
    check("no pay thread id: the hours route is built and no pay route exists",
          rc == 0 and state.get(R + "enabled") is True and not any("cleaning-pay" in k for k in state), (state, out))
    reset()
    rc, calls, state, out = run(thread=None, pay="902")
    check("pay topic alone: pay routes are built and no hours route exists",
          rc == 0 and state.get(P + "enabled") is True and not any("cleaning-hours" in k for k in state), (state, out))

    # 12. refusals for the pay topic
    for bad, why in (("", "empty"), ("1", "General")):
        reset()
        rc, calls, state, out = run(pay=bad, hermes_webhook_pay_routes_enabled=True)
        check("pay thread id %r (%s) is refused and nothing is written" % (bad, why),
              rc != 0 and calls == [] and state == {} and "would deliver into General" in out, (rc, calls, out))
    reset()
    rc, calls, state, out = run(pay="731")
    check("hours and pay in the same topic is refused and nothing is written",
          rc != 0 and calls == [] and "needs its own topic" in out, (calls, out))

    # 13. the pay topic has its own reset route, on the pay topic's thread
    reset()
    rc, calls, state, out = run(pay="902")
    Y = BASE + "cleaning-pay-reset."
    check("each topic's reset route carries that topic's thread id",
          rc == 0 and state.get(X + "deliver_extra.message_thread_id") == 731 and state.get(Y + "deliver_extra.message_thread_id") == 902
          and state.get(Y + "deliver") == "log" and state.get(Y + "mirror_to_session") is False and state.get(Y + "enabled") is True, (state, out))
    reset()
    rc, calls, state, out = run(thread=None, pay="902")
    check("pay topic alone: its reset route exists and the hours one does not",
          rc == 0 and state.get(Y + "enabled") is True and not any("cleaning-hours" in k for k in state), (state, out))

    # 14. a reset route in any other shape is refused before anything is written
    safe = {"name": "x-reset", "thread_id": "731", "reset": True, "deliver": "log", "mirror": False, "prompt": "Reply OK."}
    for why, change in (("delivers to telegram", {"deliver": "telegram"}), ("has no deliver, so telegram", {"deliver": None}),
                        ("is mirrored", {"mirror": True}), ("is deliver_only", {"deliver_only": True}),
                        ("has an empty thread id", {"thread_id": ""}), ("names General", {"thread_id": "1"})):
        reset()
        bad = {k: v for k, v in {**safe, **change}.items() if v is not None}
        rc, calls, state, out = run(hermes_webhook_static_routes=[bad])
        check("a reset route that %s is refused and nothing is written" % why, rc != 0 and calls == [] and state == {}, (calls, out))
    reset()
    rc, calls, state, out = run(hermes_webhook_static_routes=[safe])
    check("the same route in the safe shape is built", rc == 0 and state.get(BASE + "x-reset.enabled") is True, out)
    for why, bad in (("an unknown deliver", {"name": "x", "thread_id": "731", "prompt": "Hello.", "deliver": "slack"}),
                     ("deliver_only to a log", {"name": "x", "thread_id": "731", "prompt": "Hello.", "deliver": "log", "deliver_only": True})):
        reset()
        rc, calls, state, out = run(hermes_webhook_static_routes=[bad])
        check("%s is refused, because it would keep the listener down" % why, rc != 0 and calls == [], (calls, out))


    # 15. the invoice topic: three routes on the home channel's thread
    reset()
    rc, calls, state, out = run(thread=None, invoice="644")
    C, F, D = BASE + "invoice-closed.", BASE + "invoice-figures.", BASE + "invoice-pdf."
    check("the three invoice routes are built, open, on the invoice thread, mirrored",
          rc == 0 and all(state.get(x + "enabled") is True and state.get(x + "deliver_extra.message_thread_id") == 644
                          and state.get(x + "deliver_extra.chat_id") == -1001234567890 and state.get(x + "deliver") == "telegram"
                          and state.get(x + "mirror_to_session") is True for x in (C, F, D)), (state, out))
    check("figures and pdf are template-only; invoice-closed still runs the agent",
          state.get(F + "deliver_only") is True and state.get(D + "deliver_only") is True and state.get(C + "deliver_only") is False, state)
    check("no cleaning route exists when only the invoice topic is on",
          not any("cleaning" in k for k in state), state)
    check("invoice-closed keeps the prompt it had as a subscribed route, with a hyphen for its dash, and is ASCII",
          state[C + "prompt"] == "The reconciler reports {event} for cycle {cycle_key} of process {process}. Call get_cycle_state for "
          "that cycle_key and read what is actually recorded, then tell the owner plainly that the invoice is finished: the period it "
          "covered, the total, and when the payment completed. Use only figures from the tool. Do not invent anything, and do not ask "
          "the owner to confirm anything - this is a notification, not a question." and state[C + "prompt"].isascii(), state[C + "prompt"])
    check("the figures template carries exactly the contract's fields",
          fields(state[F + "prompt"]) == ["cycle_key", "lines", "period", "subtotal"], state[F + "prompt"])
    check("the pdf template carries exactly the contract's fields",
          fields(state[D + "prompt"]) == ["cycle_key", "pdf_url", "period", "total", "unread"], state[D + "prompt"])
    check("the figures message stands alone: names the invoice, says how to answer, and ends on the lines",
          "DreamHost invoice" in state[F + "prompt"] and '"yes"' in state[F + "prompt"] and "plain words" in state[F + "prompt"]
          and "approve these figures" in state[F + "prompt"] and state[F + "prompt"].endswith("{lines}"), state[F + "prompt"])
    check("the pdf message stands alone and keeps the mail's warnings",
          "DreamHost invoice" in state[D + "prompt"] and '"yes"' in state[D + "prompt"] and "approve this invoice" in state[D + "prompt"]
          and "expires 7 days after rendering" in state[D + "prompt"] and "not read: {unread}" in state[D + "prompt"]
          and "void the cycle and re-run" in state[D + "prompt"] and " {pdf_url} " in state[D + "prompt"], state[D + "prompt"])
    check("the two templates are plain ASCII, on one line", all(state[x + "prompt"].isascii() and "\n" not in state[x + "prompt"] for x in (F, D)), state)
    fig = [k for a, k in of(calls, "invoice-figures")]
    check("a template-only invoice route knows its topic before delivery, and deliver_only comes after deliver",
          fig[0].endswith(".enabled") and fig[-1].endswith(".enabled")
          and fig.index("invoice-figures.deliver_extra.message_thread_id") < fig.index("invoice-figures.deliver")
          < fig.index("invoice-figures.deliver_only"), fig)
    check("with no old subscription nothing is removed", not any(c[0] == "webhook" for c in calls) and "already absent" in out, (calls, out))
    rc, calls, state, out = run(thread=None, invoice="644")
    check("a second run of the invoice topic writes nothing", rc == 0 and calls == [], (calls, out))

    # 16. the old subscription goes only after the topic route is open
    reset(); subscribed(["invoice-closed", "invoice-review"])
    rc, calls, state, out = run(thread=None, invoice="644")
    removes = [i for i, c in enumerate(calls) if c[0] == "webhook"]
    opened = max(i for i, c in enumerate(calls) if c == ["set", C + "enabled", "true"])
    last_set = max(i for i, c in enumerate(calls) if c[0] == "set")
    check("the old invoice-closed subscription is removed with `webhook remove`, once",
          rc == 0 and [calls[i] for i in removes] == [["webhook", "remove", "invoice-closed"]] and subscribed() == ["invoice-review"], (calls, out))
    check("it is removed after its topic route is open and after every route was written",
          removes and removes[0] > opened and removes[0] > last_set, calls)
    rc, calls, state, out = run(thread=None, invoice="644")
    check("the removal is idempotent: the next run writes nothing", rc == 0 and calls == [] and subscribed() == ["invoice-review"], (calls, out))

    reset(); subscribed(["invoice-closed"])
    rc, calls, state, out = run(thread=None, invoice="644", env={"STUB_DROP": "deliver_extra.message_thread_id"})
    check("a topic route that does not open keeps the old subscription",
          rc != 0 and state.get(C + "enabled") is False and subscribed() == ["invoice-closed"] and not any(c[0] == "webhook" for c in calls), (calls, out))

    reset(); subscribed(["invoice-closed"])
    rc, calls, state, out = run()
    check("with the invoice topic off, no invoice route is built and the old subscription stays",
          rc == 0 and not any("invoice" in k for k in state) and subscribed() == ["invoice-closed"] and not any(c[0] == "webhook" for c in calls), (calls, state, out))

    reset(); subscribed(["invoice-closed-2"])
    rc, calls, state, out = run(thread=None, invoice="644")
    check("a subscription whose name only contains the route's name is not touched",
          rc == 0 and subscribed() == ["invoice-closed-2"] and not any(c[0] == "webhook" for c in calls), (calls, out))

    reset(); subscribed(["invoice-closed"])
    rc, calls, state, out = run(thread=None, invoice="644", env={"STUB_REMOVE_NOOP": "1"})
    check("a removal that does not take fails the run and says the topic route still wins",
          rc != 0 and "still shows it" in out and state.get(C + "enabled") is True, (calls, out))

    # 16b. the removal's own guard, on its own: it does not trust the run that came before it
    good = {C + "enabled": True, C + "deliver_extra.message_thread_id": 644, C + "deliver": "telegram"}
    for why, change in (("closed", {C + "enabled": False}), ("on another thread", {C + "deliver_extra.message_thread_id": 1}),
                        ("delivering to a log", {C + "deliver": "log"}), ("missing", None)):
        reset(); subscribed(["invoice-closed"])
        if change is not None: json.dump({**good, **change}, open(os.path.join(data, "state.json"), "w"))
        rc, calls, state, out = run(thread=None, invoice="644", tasks="webhook_subscription_moved.yml", hermes_moved="invoice-closed")
        check("the subscription is not removed while its topic route is %s" % why,
              rc != 0 and calls == [] and subscribed() == ["invoice-closed"] and "left in place" in out, (calls, out))
    reset(); subscribed(["invoice-closed"])
    json.dump(good, open(os.path.join(data, "state.json"), "w"))
    rc, calls, state, out = run(thread=None, invoice="644", tasks="webhook_subscription_moved.yml", hermes_moved="invoice-closed")
    check("and it is removed once the route reads back open on its thread",
          rc == 0 and calls == [["webhook", "remove", "invoice-closed"]] and subscribed() == [], (calls, out))

    # 17. the invoice topic differs from both cleaning topics
    reset()
    rc, calls, state, out = run(pay="902", invoice="644")
    check("three topics, three thread ids: every route is built on its own",
          rc == 0 and state.get(R + "deliver_extra.message_thread_id") == 731 and state.get(P + "deliver_extra.message_thread_id") == 902
          and state.get(F + "deliver_extra.message_thread_id") == 644 and len([k for k in state if k.endswith(".enabled")]) == 8
          and all(v is True for k, v in state.items() if k.endswith(".enabled")), (state, out))
    rc, calls, state, out = run(pay="902", invoice="644")
    check("a second run with all three topics writes nothing", rc == 0 and calls == [], (calls, out))
    for why, kw in (("the hours topic", {"invoice": "731"}), ("the pay topic", {"pay": "902", "invoice": "902"})):
        reset()
        rc, calls, state, out = run(**kw)
        check("the invoice in %s is refused and nothing is written" % why,
              rc != 0 and calls == [] and state == {} and "needs its own topic" in out, (calls, out))
    reset()
    rc, calls, state, out = run(thread=None, invoice="731")
    check("the same id is fine when the other topic is off", rc == 0 and state.get(C + "deliver_extra.message_thread_id") == 731, (state, out))
    for bad, why in (("1", "General"), ("abc", "not a number")):
        reset()
        rc, calls, state, out = run(thread=None, invoice=bad)
        check("invoice thread id %r (%s) is refused and nothing is written" % (bad, why),
              rc != 0 and calls == [] and state == {} and "would deliver into General" in out, (rc, calls, out))
    reset()
    rc, calls, state, out = run(invoice="644", hermes_webhook_routes=[{"name": "invoice-closed", "description": "d", "prompt": "p"}])
    check("a name that is both subscribed and a topic route is refused", rc != 0 and calls == [], (calls, out))

    # 18. tasks/webhook_routes.yml: the subscribed list is empty, and the file passes
    reset()
    rc, calls, state, out = run(invoice="644", tasks="webhook_routes.yml", hermes_webhook_secret="k" * 64)
    check("an empty subscribed list passes on a host with no store, and subscribes nothing",
          rc == 0 and calls == [] and subscribed() == [] and "none declared" in out, (calls, out))
    reset(); subscribed(["invoice-review"]); json.dump({"invoice-review": {"secret": "x", "deliver": "log"}}, open(subs_file, "w"))
    rc, calls, state, out = run(invoice="644", tasks="webhook_routes.yml", hermes_webhook_secret="k" * 64)
    check("an empty subscribed list passes when nothing subscribed delivers to Telegram",
          rc == 0 and calls == [] and subscribed() == ["invoice-review"], (calls, out))
    reset()
    rc, calls, state, out = run(invoice="644", tasks="webhook_routes.yml", hermes_webhook_secret="k" * 64,
                                hermes_webhook_routes=[{"name": "general-note", "description": "d", "prompt": "Say {what}."}])
    check("a declared subscribed route is still subscribed, pinned to the shared secret",
          rc == 0 and calls == [["webhook", "subscribe", "general-note"]]
          and json.load(open(subs_file))["general-note"] == {"secret": "k" * 64, "deliver": "telegram", "prompt": "Say {what}."}
          and "General topic" in out, (calls, out))
    defaults = open(os.path.join(ROLE, "defaults", "main.yml")).read()
    check("the role's own subscribed list is empty", "\nhermes_webhook_routes: []\n" in defaults, "")

    shutil.rmtree(work, ignore_errors=True)
    print("\n%d failed" % len(failures) if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
