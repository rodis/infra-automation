#!/usr/bin/env python3
"""Offline tests for the topic ("static") webhook routes — no Hermes, no host, no network.

Run: python3 roles/hermes_agent/tests/test_static_routes.py     (needs ansible-playbook on PATH)

The real tasks/webhook_static_routes.yml is run against a STUB `hermes` whose `config
get/set/unset` keep their state in a file and log every call. What that can prove is the role's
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
        - ansible.builtin.include_tasks: "{role}/tasks/webhook_static_routes.yml"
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
    play = os.path.join(work, "play.yml"); open(play, "w").write(PLAY.format(role=ROLE))
    srv = http.server.HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def reset():
        for f in os.listdir(data):
            os.remove(os.path.join(data, f))

    def run(thread="731", pay=None, env=None, **extra):
        log = os.path.join(data, "calls.log")
        if os.path.exists(log): os.remove(log)
        ev = {"hermes_home": home, "hermes_cli": stub, "ansible_become": False,
              "hermes_telegram_home_channel": "-1001234567890", "hermes_webhook_port": srv.server_port,
              "hermes_telegram_cleaning_thread_id": thread, "hermes_webhook_static_routes_enabled": thread is not None,
              "hermes_telegram_cleaning_pay_thread_id": pay or "", "hermes_webhook_pay_routes_enabled": pay is not None,
              **extra}
        if thread is None: ev["hermes_telegram_cleaning_thread_id"] = ""
        r = subprocess.run(["ansible-playbook", "-i", "localhost,", play, "-e", json.dumps(ev)],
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

    # 1. a fresh route: closed first, topic before delivery, opened last
    rc, calls, state, out = run()
    want = [("set", "cleaning-hours." + k) for k in ("enabled", "deliver_extra.message_thread_id",
            "deliver_extra.chat_id", "mirror_to_session", "prompt", "deliver", "deliver_only", "enabled")]
    check("fresh route is written in the safe order", rc == 0 and keys(calls) == want, (keys(calls), out))
    check("it is closed first and opened last", calls and calls[0][2] == "false" and calls[-1][2] == "true", calls)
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
          rc == 0 and keys(calls) == [("set", "cleaning-hours.enabled"), ("set", "cleaning-hours.deliver_extra.message_thread_id"),
                                      ("set", "cleaning-hours.enabled")] and state[R + "deliver_extra.message_thread_id"] == 812, (calls, out))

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
    rc, calls, state, out = run(hermes_webhook_static_routes=[], hermes_webhook_static_routes_absent=["cleaning-hours"])
    check("a route declared absent is unset and the gateway restarted",
          rc == 0 and calls == [["unset", BASE + "cleaning-hours"]] and state == {} and "restart" in out, (calls, state, out))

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
          rc != 0 and calls == [] and "need two topics" in out, (calls, out))

    shutil.rmtree(work, ignore_errors=True)
    print("\n%d failed" % len(failures) if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
