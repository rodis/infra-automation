#!/usr/bin/env python3
"""Offline tests for the webhook allow-list — no host, no real ufw.

Run: python3 roles/hermes_agent/tests/test_firewall_prune.py     (needs ansible-playbook on PATH)

The role's own allow task (copied out of tasks/main.yml by name, so a change there is tested
here) and the real tasks/webhook_firewall_prune.yml are run against a STUB `ufw` that keeps its
rules in a file and prints them the way `ufw show added` does. That proves the role's logic:
what it removes, what it leaves, and that it removes nothing when it cannot read the rules. It
proves nothing about the real ufw's output; the form the stub prints was written from memory of
ufw, not captured on the host.
"""
import json, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROLE = os.path.dirname(HERE)

STUB = r'''#!/usr/bin/env python3
import json, os, sys
f = os.environ["UFW_STATE"]; rules = json.load(open(f)) if os.path.exists(f) else []
a = sys.argv[1:]
if a == ["show", "added"]:
    print("Added user rules (see 'ufw status' for running firewall):")
    for r in rules: print(os.environ.get("UFW_PREFIX", "ufw ") + r)
    sys.exit(0)
open(f + ".log", "a").write(" ".join(a) + "\n")
if a[0] == "delete":
    r = " ".join(a[1:])
    if r in rules and not os.environ.get("UFW_KEEP"): rules.remove(r); print("Rule deleted")
    else: print("Could not delete non-existent rule")
else:
    r = " ".join(a)
    if r in rules: print("Skipping adding existing rule")
    else: rules.append(r); print("Rule added")
json.dump(rules, open(f, "w"))
'''


def rule(addr, port=8644):
    return "allow from %s to any port %s proto tcp" % (addr, port)


def main():
    if not shutil.which("ansible-playbook"):
        print("SKIP: ansible-playbook not on PATH"); return 0
    import yaml
    work = tempfile.mkdtemp(prefix="hermes-ufw-")
    bind = os.path.join(work, "bin"); os.makedirs(bind)
    stub = os.path.join(bind, "ufw"); open(stub, "w").write(STUB); os.chmod(stub, 0o755)
    state = os.path.join(work, "rules.json")

    tasks = yaml.safe_load(open(os.path.join(ROLE, "tasks", "main.yml")))
    wanted = ["Allow the webhook port from the reconciler only",
              "Remove webhook rules for addresses that left the list"]
    picked = [t for t in tasks if t.get("name") in wanted]
    assert [t["name"] for t in picked] == wanted, "main.yml no longer has the two tasks, in this order"
    picked[1]["ansible.builtin.include_tasks"] = os.path.join(ROLE, "tasks", "webhook_firewall_prune.yml")
    play = os.path.join(work, "play.yml")
    yaml.safe_dump([{"hosts": "localhost", "connection": "local", "gather_facts": False,
                     "vars_files": [os.path.join(ROLE, "defaults", "main.yml")], "tasks": picked}],
                   open(play, "w"))

    def run(allow, before, env=None):
        json.dump(list(before), open(state, "w"))
        if os.path.exists(state + ".log"): os.remove(state + ".log")
        ev = {"hermes_webhook_allow_from": allow, "ansible_become": False}
        r = subprocess.run(["ansible-playbook", "-i", "localhost,", play, "-e", json.dumps(ev)],
                           capture_output=True, text=True,
                           env={**os.environ, "PATH": bind + os.pathsep + os.environ["PATH"],
                                "UFW_STATE": state, **(env or {})})
        log = open(state + ".log").read().splitlines() if os.path.exists(state + ".log") else []
        return r.returncode, json.load(open(state)), log, r.stdout + r.stderr

    failures = []

    def check(name, ok, detail=""):
        print(("ok   " if ok else "FAIL ") + name)
        if not ok: failures.append(name); print("     " + str(detail)[-1500:])

    NEW, OLD, N1, N2 = "208.113.130.122", "208.113.130.111", "208.113.133.205", "208.113.130.204"
    LIST = [NEW, N1, N2]
    other = ["allow 22/tcp", "deny 9119/tcp comment 'Hermes Webapp: tunnel only, never from the network'",
             rule("10.9.9.9", 5432), "allow from 10.8.8.8"]

    # 1. the defect itself: the host as it is today, the list as corrected
    rc, rules, log, out = run(LIST, other + [rule(OLD), rule(N1), rule(N2)])
    check("the new address is added and the old one's rule removed",
          rc == 0 and rule(NEW) in rules and rule(OLD) not in rules, out)
    check("the two unchanged workers keep their rules", rule(N1) in rules and rule(N2) in rules, rules)
    check("rules for other ports, and rules with no port, are untouched", all(r in rules for r in other), rules)
    check("exactly one delete was issued", [l for l in log if l.startswith("delete")] == ["delete " + rule(OLD)], log)

    # 2. a second run changes nothing
    rc, rules2, log, out = run(LIST, rules)
    check("a second run deletes nothing and leaves the rules as they were",
          rc == 0 and rules2 == rules and not [l for l in log if l.startswith("delete")], out)
    check("a second run reports no change", "changed=0" in out, out[-600:])

    # 3. several stale addresses, one written with /32
    rc, rules, log, out = run(LIST, [rule(OLD), rule("198.51.100.7"), rule(N1 + "/32")])
    check("every address not in the list loses its rule",
          rc == 0 and rule(OLD) not in rules and rule("198.51.100.7") not in rules, out)

    # 4. output it cannot read: nothing is removed, and the run fails
    rc, rules, log, out = run(LIST, [rule(OLD)], env={"UFW_PREFIX": "[ 1] "})
    check("rules it cannot read: the run fails", rc != 0 and "Nothing was removed" in out, out[-800:])
    check("rules it cannot read: no delete was issued",
          not [l for l in log if l.startswith("delete")] and rule(OLD) in rules, log)

    # 5. a delete that does not take is a failed run, not a green one
    rc, rules, log, out = run(LIST, [rule(OLD)], env={"UFW_KEEP": "1"})
    check("a rule that survives its delete fails the run", rc != 0 and "Remove it by hand" in out, out[-800:])

    # 6. a fresh host
    rc, rules, log, out = run(LIST, ["allow 22/tcp"])
    check("a fresh host gets the three rules and no delete",
          rc == 0 and sorted(rules) == sorted(["allow 22/tcp"] + [rule(a) for a in LIST])
          and not [l for l in log if l.startswith("delete")], out)

    shutil.rmtree(work, ignore_errors=True)
    print("\n%d failed" % len(failures) if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
