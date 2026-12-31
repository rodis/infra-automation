#!/usr/bin/env python3
"""Offline tests for the topic-reset plugin and the tasks that install it — no Hermes, no host.

Run: python3 roles/hermes_agent/tests/test_topic_reset.py
     (the task half needs ansible-playbook on PATH and is skipped without it)

Two halves:

  1. files/topic_session_reset/__init__.py against a fake gateway and session store shaped like
     Hermes 2e0157dd93: it acts only on the routes it was told are reset routes, hands the /new
     handler the TOPIC's source and not the webhook's, always skips a reset delivery (also when
     the reset fails), never raises, and keeps what it writes beside itself small.
  2. tasks/topic_reset_plugin.yml and tasks/topic_reset_loaded.yml against a STUB `hermes` and a
     STUB `systemctl`: installed, enabled once, and "loaded" means loaded by the gateway's own
     process, not by a CLI command.

What this cannot prove is anything about Hermes itself. That was the proof on the host
(2026-12-30, with a throwaway copy of the plugin), and one thing it did not see is tested
nowhere: the plugin loading again after a gateway restart. The role's last task checks that on
every run.
"""
import asyncio, base64, getpass, grp, importlib.util, json, logging, os, shutil, subprocess, sys, tempfile

logging.disable(logging.CRITICAL)   # the plugin logs every failure it survives; the checks read its records

HERE = os.path.dirname(os.path.abspath(__file__))
ROLE = os.path.dirname(HERE)
PLUGIN = os.path.join(ROLE, "files", "topic_session_reset")
CHAT = "-1001234567890"
ROUTES = ["cleaning-hours-reset", "cleaning-pay-reset"]
SKIP = {"action": "skip", "reason": "topic-session-reset"}

failures = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failures.append(name)
        print("     " + str(detail)[-2500:])


# --------------------------------------------------------------------------------------------
# 1. the plugin
# --------------------------------------------------------------------------------------------

class P:
    def __init__(self, value):
        self.value = value


class Source:
    def __init__(self, platform, chat_id, thread_id=None, adapter=None):
        self.platform, self.chat_id, self.thread_id = P(platform), chat_id, thread_id
        self._transport_adapter_ref = (lambda: adapter) if adapter is not None else None


class Entry:
    def __init__(self, key, sid, origin):
        self.session_key, self.session_id, self.origin = key, sid, origin


class Store:
    def __init__(self, entries):
        self._entries = {e.session_key: e for e in entries}
        self.resets = []

    def lookup_by_session_key(self, key):
        return self._entries.get(key)

    def reset_session(self, key):
        old = self._entries[key]
        self.resets.append(key)
        self._entries[key] = Entry(key, old.session_id + "+", old.origin)
        return self._entries[key]


class Gateway:
    """`funnel`: ok | raise_before | raise_after | wrong_key | absent."""

    def __init__(self, store, adapter, funnel="ok"):
        self.session_store, self.adapters, self.funnel, self.funnel_sources = store, {P("webhook"): adapter}, funnel, []
        if funnel == "absent":
            self._handle_reset_command = None

    def _session_key_for_source(self, source):
        if self.funnel == "wrong_key":
            return "agent:main:telegram:group:other"
        return "agent:main:telegram:group:%s:%s" % (source.chat_id, source.thread_id)

    async def _handle_reset_command(self, event):
        event.accept_interrupt()
        assert event.get_command_args() == ""
        self.funnel_sources.append(event.source)
        if self.funnel == "raise_before":
            raise RuntimeError("boom before")
        self.session_store.reset_session(self._session_key_for_source(event.source))
        if self.funnel == "raise_after":
            raise RuntimeError("boom after")
        return "Session reset! (this text must never be sent)"


class Adapter:
    def __init__(self, route, extra, per_delivery=True):
        self._routes = {route: {"deliver_extra": extra}}
        self._delivery_info = {}
        self.per_delivery = per_delivery


def webhook_chat_id(route, delivery="d1"):
    token = base64.urlsafe_b64encode(json.dumps(["default", route, delivery], separators=(",", ":")).encode())
    return "webhook:v2:" + token.decode().rstrip("=")


class Event:
    def __init__(self, source, message_id="d1"):
        self.source, self.message_id, self.text, self.raw_message = source, message_id, "prompt", {}


class Ctx:
    def __init__(self):
        self.hooks = {}

    def register_hook(self, name, fn):
        self.hooks[name] = fn


def load_plugin(work, settings={"routes": ROUTES}):
    """A private copy of the plugin, so what it writes beside itself lands in a temp directory."""
    target = tempfile.mkdtemp(prefix="plugin-", dir=work)
    for name in ("__init__.py", "plugin.yaml"):
        shutil.copy(os.path.join(PLUGIN, name), target)
    if settings is not None:
        open(os.path.join(target, "settings.json"), "w").write(settings if isinstance(settings, str) else json.dumps(settings))
    spec = importlib.util.spec_from_file_location("reset_plugin_%d" % len(os.listdir(work)), os.path.join(target, "__init__.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx = Ctx()
    module.register(ctx)

    def resets():
        path = os.path.join(target, "resets.jsonl")
        return [json.loads(l) for l in open(path)] if os.path.exists(path) else []
    return ctx.hooks["pre_gateway_dispatch"], resets, target, module


def scene(funnel="ok", route="cleaning-pay-reset", extra=None, thread="900", with_session=True):
    topic = Source("telegram", CHAT, thread)
    other = Source("telegram", CHAT, "731")
    entries = [Entry("agent:main:telegram:group:%s:731" % CHAT, "live-1", other)]
    if with_session:
        entries.append(Entry("agent:main:telegram:group:%s:%s" % (CHAT, thread), "old-1", topic))
    store = Store(entries)
    adapter = Adapter(route, {"chat_id": int(CHAT), "message_thread_id": int(thread)} if extra is None else extra)
    gateway = Gateway(store, adapter, funnel)
    source = Source("webhook", webhook_chat_id(route), adapter=adapter)
    adapter._delivery_info[source.chat_id] = {"deliver": "log", "deliver_extra": adapter._routes[route]["deliver_extra"]}
    return Event(source), gateway, store


def call(hook, event, gateway, store):
    return asyncio.run(hook(event=event, gateway=gateway, session_store=store))


def test_plugin(work):
    hook, resets, target, module = load_plugin(work)
    topic_key = "agent:main:telegram:group:%s:900" % CHAT
    live_key = "agent:main:telegram:group:%s:731" % CHAT

    registered = json.load(open(os.path.join(target, "registered.json")))
    check("register() notes this process in registered.json", list(registered) == [str(os.getpid())], registered)
    json.dump({"999999999": "then", "abc": "x", str(os.getppid()): "then"}, open(os.path.join(target, "registered.json"), "w"))
    module.register(Ctx())
    registered = json.load(open(os.path.join(target, "registered.json")))
    check("a process that is gone is dropped from registered.json, a live one is kept",
          sorted(registered) == sorted([str(os.getpid()), str(os.getppid())]), registered)

    # the happy path
    event, gateway, store = scene()
    result = call(hook, event, gateway, store)
    last = resets()[-1]
    check("a delivery on a reset route is skipped", result == SKIP, result)
    check("the topic's session id changed, through the /new handler",
          store._entries[topic_key].session_id == "old-1+" and last["ok"] is True
          and last["sessions"] == [{"key": topic_key.replace(CHAT, "<chat>"), "old": "old-1", "new": "old-1+",
                                    "via": "new", "ok": True}], last)
    check("the handler was given the TOPIC's source, not the webhook's",
          len(gateway.funnel_sources) == 1 and gateway.funnel_sources[0].platform.value == "telegram"
          and gateway.funnel_sources[0].thread_id == "900", gateway.funnel_sources)
    check("another topic's session is left alone", store._entries[live_key].session_id == "live-1", store.resets)
    check("the record names the route, the delivery and the thread, and no chat id",
          last["route"] == "cleaning-pay-reset" and last["delivery"] == "d1" and last["thread"] == "900"
          and CHAT not in json.dumps(last), last)
    event, gateway, store = scene(route="cleaning-hours-reset")
    check("the other reset route is acted on too", call(hook, event, gateway, store) == SKIP and store.resets == [topic_key], store.resets)

    # everything that must pass through untouched
    for route in ("cleaning-hours", "cleaning-pay-ask", "invoice-closed", "cleaning-pay-reset-2"):
        event, gateway, store = scene(route=route)
        check("route %s passes through" % route, call(hook, event, gateway, store) is None and store.resets == [], store.resets)
    tg = Event(Source("telegram", CHAT, "900"))
    check("a Telegram message passes through", call(hook, tg, gateway, store) is None and store.resets == [])
    for name, broken in (("no source", Event(None)), ("a garbage chat id", Event(Source("webhook", "webhook:v2:!!!"))),
                         ("no event", None)):
        try:
            got = asyncio.run(hook(event=broken, gateway=gateway, session_store=store))
        except Exception as exc:
            got = exc
        check("an event with %s passes through and does not raise" % name, got is None, got)

    event, gateway, store = scene()
    event.source.chat_id = "webhook:cleaning-pay-reset:d9"
    check("the legacy chat id spelling is recognised, thread read from the route's config",
          call(hook, event, gateway, store) == SKIP and store._entries[topic_key].session_id == "old-1+", resets()[-1])

    # the /new handler cannot be used: the store is the fallback
    for mode, note in (("raise_before", "before rotating"), ("absent", "no _handle_reset_command"), ("wrong_key", "derives key")):
        event, gateway, store = scene(funnel=mode)
        result, last = call(hook, event, gateway, store), resets()[-1]
        check("/new handler %s: falls back to the store, once, and says why" % mode,
              result == SKIP and last["ok"] is True and last["sessions"][0]["via"] == "store"
              and store.resets == [topic_key] and note in " ".join(last["sessions"][0].get("notes", []))
              and CHAT not in json.dumps(last), last)
    event, gateway, store = scene(funnel="wrong_key")
    call(hook, event, gateway, store)
    check("a handler that would reset another key is never called", gateway.funnel_sources == [], gateway.funnel_sources)
    event, gateway, store = scene(funnel="raise_after")
    result, last = call(hook, event, gateway, store), resets()[-1]
    check("handler raising AFTER it rotated: kept, not rotated a second time",
          last["ok"] is True and last["sessions"][0]["via"] == "new" and store.resets == [topic_key], last)

    # failures are recorded and still skipped
    event, gateway, store = scene(with_session=False)
    result, last = call(hook, event, gateway, store), resets()[-1]
    check("no stored session for the topic: skipped, not ok, said so",
          result == SKIP and last["ok"] is False and "no stored session" in last.get("error", ""), last)
    event, gateway, store = scene(extra={"chat_id": int(CHAT)})
    result, last = call(hook, event, gateway, store), resets()[-1]
    check("a route with no thread id: skipped, nothing reset",
          result == SKIP and last["ok"] is False and store.resets == [] and "thread id" in last.get("error", ""), last)
    event, gateway, store = scene()
    result, last = asyncio.run(hook(event=event, gateway=None, session_store=None)), resets()[-1]
    check("called with no gateway: skipped, not raised", result == SKIP and last["ok"] is False, last)
    event, gateway, store = scene()
    store.lookup_by_session_key = None   # the store's API is not what was read: what an upgrade would look like
    try:
        result = call(hook, event, gateway, store)
    except Exception as exc:
        result = exc
    check("a session store that is not what was read: skipped, recorded, not raised",
          result == SKIP and resets()[-1]["ok"] is False and CHAT not in json.dumps(resets()[-1]), (result, resets()[-1]))

    # what it keeps beside itself stays small
    for _ in range(130):
        event, gateway, store = scene()
        call(hook, event, gateway, store)
    check("resets.jsonl keeps the last 100 records", len(resets()) == 100, len(resets()))

    # settings: the list is the only thing that makes a route a reset route
    for name, settings in (("no settings.json", None), ("a broken settings.json", "{not json"),
                           ("an empty list", {"routes": []}), ("routes that is not a list", {"routes": "cleaning-pay-reset"})):
        quiet, quiet_resets, _, _ = load_plugin(work, settings)
        event, gateway, store = scene()
        check("with %s the plugin acts on nothing" % name,
              call(quiet, event, gateway, store) is None and store.resets == [] and quiet_resets() == [], store.resets)
    listed = os.path.join(target, "settings.json")
    json.dump({"routes": ["another-reset"]}, open(listed, "w"))
    event, gateway, store = scene()
    was = call(hook, event, gateway, store)
    event, gateway, store = scene(route="another-reset")
    check("a changed settings.json is honoured without reloading the plugin", was is None and call(hook, event, gateway, store) == SKIP)


# --------------------------------------------------------------------------------------------
# 2. the tasks, against a stub `hermes` and a stub `systemctl`
# --------------------------------------------------------------------------------------------

STUB = r'''#!/usr/bin/env python3
import json, os, sys
home = os.path.join(os.environ["HOME"], ".hermes")
state_file, log_file = os.path.join(home, "state.json"), os.path.join(home, "calls.log")
state = json.load(open(state_file)) if os.path.exists(state_file) else {"enabled": []}
open(log_file, "a").write(json.dumps(sys.argv[1:]) + "\n")
assert sys.argv[1:3] == ["plugins", "enable"], sys.argv
name = sys.argv[3]
d = os.path.join(home, "plugins", name)
if not os.path.exists(os.path.join(d, "plugin.yaml")):
    print("Plugin '%s' not found" % name); sys.exit(1)
if not os.environ.get("STUB_ENABLE_DROPS") and name not in state["enabled"]: state["enabled"].append(name)
json.dump(state, open(state_file, "w"))
text = "model:\n  provider: anthropic\n"
if os.environ.get("STUB_EMPTY_PLUGINS") and not state["enabled"]: text += "plugins:\n"
else: text += "plugins:\n  enabled:" + ("".join("\n  - " + n for n in state["enabled"]) if state["enabled"] else " []") + "\n"
open(os.path.join(home, "config.yaml"), "w").write(text)
# the CLI loads plugins too, and so does the gateway it asks to (when it is told to)
reg = os.path.join(d, "registered.json")
known = json.load(open(reg)) if os.path.exists(reg) else {}
known[str(os.getpid())] = "cli"
if os.environ.get("STUB_GATEWAY_LOADS"): known[os.environ["STUB_GATEWAY_LOADS"]] = "gateway"
json.dump(known, open(reg, "w"))
'''

PLAY = """\
- hosts: localhost
  connection: local
  gather_facts: false
  vars_files: ["{role}/defaults/main.yml"]
  handlers:
    - name: Restart hermes gateway
      ansible.builtin.debug: {{msg: restart}}
  tasks:
    - ansible.builtin.include_tasks: "{role}/tasks/topic_reset_plugin.yml"
      when: hermes_topic_reset_active | bool
    - ansible.builtin.meta: flush_handlers
    - ansible.builtin.include_tasks: "{role}/tasks/topic_reset_loaded.yml"
      when: hermes_topic_reset_active | bool
"""


def test_tasks(work):
    if not shutil.which("ansible-playbook"):
        print("SKIP: ansible-playbook not on PATH (the task half was not run)")
        return
    home = os.path.join(work, "home"); data = os.path.join(home, ".hermes"); os.makedirs(data)
    bindir = os.path.join(work, "bin"); os.makedirs(bindir)
    stub = os.path.join(bindir, "hermes"); open(stub, "w").write(STUB); os.chmod(stub, 0o755)
    systemctl = os.path.join(bindir, "systemctl")
    open(systemctl, "w").write("#!/bin/sh\necho \"$@\" >> %s/systemctl.log\necho 4242\n" % work); os.chmod(systemctl, 0o755)
    play = os.path.join(work, "play.yml"); open(play, "w").write(PLAY.format(role=ROLE))
    plugin_dir = os.path.join(data, "plugins", "topic-session-reset")

    def fresh(enabled=None, empty_plugins=False):
        shutil.rmtree(data); os.makedirs(data)
        text = "model:\n  provider: anthropic\n"
        text += "plugins:\n" if empty_plugins else "plugins:\n  enabled:" + ("".join("\n  - " + n for n in enabled) if enabled else " []") + "\n"
        open(os.path.join(data, "config.yaml"), "w").write(text)
        json.dump({"enabled": enabled or []}, open(os.path.join(data, "state.json"), "w"))

    def run(env=None, hours="731", pay="902", **extra):
        log = os.path.join(data, "calls.log")
        if os.path.exists(log): os.remove(log)
        ev = {"role_path": ROLE, "hermes_home": home, "hermes_cli": stub, "ansible_become": False, "hermes_unit": "hermes-gateway-6d260b40.service",
              "hermes_user": getpass.getuser(), "hermes_group": grp.getgrgid(os.getgid()).gr_name,
              "hermes_telegram_enabled": True, "hermes_telegram_home_channel": CHAT,
              "hermes_telegram_cleaning_thread_id": hours or "", "hermes_webhook_static_routes_enabled": bool(hours),
              "hermes_telegram_cleaning_pay_thread_id": pay or "", "hermes_webhook_pay_routes_enabled": bool(pay),
              "hermes_topic_reset_loaded_retries": 1, "hermes_topic_reset_loaded_delay": 0,
              "ansible_python_interpreter": sys.executable, **extra}
        r = subprocess.run(["ansible-playbook", "-i", "localhost,", play, "-e", json.dumps(ev)], capture_output=True, text=True,
                           env={**os.environ, "HOME": home, "ANSIBLE_NOCOLOR": "1", "PATH": bindir + os.pathsep + os.environ["PATH"], **(env or {})})
        calls = [json.loads(l) for l in open(log)] if os.path.exists(log) else []
        return r.returncode, calls, json.load(open(os.path.join(data, "state.json"))), r.stdout + r.stderr

    settings = lambda: json.load(open(os.path.join(plugin_dir, "settings.json")))
    LOADS = {"STUB_GATEWAY_LOADS": "4242"}

    fresh()
    rc, calls, state, out = run(env=LOADS)
    check("a fresh host: files in place, enabled with Hermes's own verb, seen loaded by the gateway's process",
          rc == 0 and calls == [["plugins", "enable", "topic-session-reset"]] and state["enabled"] == ["topic-session-reset"]
          and open(os.path.join(plugin_dir, "__init__.py")).read() == open(os.path.join(PLUGIN, "__init__.py")).read()
          and os.path.exists(os.path.join(plugin_dir, "plugin.yaml")) and "loaded by the running gateway (pid 4242)" in out, out)
    check("the plugin is told exactly the reset routes, and no other route",
          settings() == {"routes": ["cleaning-hours-reset", "cleaning-pay-reset"]}, settings())
    check("new plugin files ask for the restart, and the loaded check runs after it",
          "restart" in out and out.index("RUNNING HANDLER [Restart hermes gateway]") < out.index("Read the gateway's process id"), out)
    check("the gateway's process id is asked of its own unit",
          "show --property MainPID --value hermes-gateway-6d260b40.service" in open(os.path.join(work, "systemctl.log")).read())
    check("the chat id is not printed", CHAT not in out, out)

    rc, calls, state, out = run(env=LOADS)
    check("a second run enables nothing, changes nothing, restarts nothing",
          rc == 0 and calls == [] and "RUNNING HANDLER" not in out and "changed=0" in out, (calls, out))
    rc, calls, state, out = run(env=LOADS, pay=None)
    check("one topic only: the plugin is told that topic's reset route only",
          rc == 0 and settings() == {"routes": ["cleaning-hours-reset"]} and "RUNNING HANDLER" not in out, (settings(), out))
    open(os.path.join(plugin_dir, "__init__.py"), "a").write("# edited on the host\n")
    rc, calls, state, out = run(env=LOADS)
    check("a plugin file edited on the host is put back, and the gateway restarted to load it",
          rc == 0 and calls == [] and "RUNNING HANDLER [Restart hermes gateway]" in out
          and open(os.path.join(plugin_dir, "__init__.py")).read() == open(os.path.join(PLUGIN, "__init__.py")).read(), out)

    fresh(empty_plugins=True)   # what the proof's cleanup left on the host: `plugins:` with nothing under it
    rc, calls, state, out = run(env={**LOADS, "STUB_EMPTY_PLUGINS": "1"})
    check("an empty `plugins:` section in config.yaml is read as nothing enabled", rc == 0 and state["enabled"] == ["topic-session-reset"], out)
    fresh(enabled=["some-other-plugin"])
    rc, calls, state, out = run(env=LOADS)
    check("another enabled plugin is left in the list", rc == 0 and state["enabled"] == ["some-other-plugin", "topic-session-reset"], state)

    fresh()
    rc, calls, state, out = run()
    check("loaded by the CLI and not by the gateway is refused, and the message says the topic stays silent",
          rc != 0 and "has not loaded it" in out and "delivers to a log" in out, out)
    fresh()
    rc, calls, state, out = run(env={**LOADS, "STUB_ENABLE_DROPS": "1"})
    check("an enable that does not reach plugins.enabled is refused", rc != 0 and "does not list it" in out, out)

    fresh()
    rc, calls, state, out = run(hours=None, pay=None)
    check("no topic switched on: nothing installed, nothing checked", rc == 0 and calls == [] and not os.path.exists(plugin_dir), out)
    rc, calls, state, out = run(hermes_topic_reset_enabled=False)
    check("the plugin switched off: nothing installed, nothing checked", rc == 0 and calls == [] and not os.path.exists(plugin_dir), out)
    rc, calls, state, out = run(hermes_telegram_enabled=False)
    check("Telegram off: nothing installed", rc == 0 and calls == [] and not os.path.exists(plugin_dir), out)


def main():
    work = tempfile.mkdtemp(prefix="hermes-topic-reset-")
    try:
        test_plugin(work)
        test_tasks(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("\n%d failed" % len(failures) if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
