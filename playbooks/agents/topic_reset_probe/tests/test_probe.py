#!/usr/bin/env python3
"""Offline tests for the THROWAWAY topic-reset probe — no Hermes, no host, no network.

Run: python3 playbooks/agents/topic_reset_probe/tests/test_probe.py
     (the playbook half needs ansible-playbook on PATH and is skipped without it)

Three halves:

  1. The plugin, against a fake gateway and session store shaped like what was read in Hermes
     2e0157dd93: it acts on one route only, hands the /new funnel the TOPIC's source and not the
     webhook's, always skips a probe delivery (also when the reset fails), and never raises.
  2. The signing script, against a local server that checks the V2 signature the way Hermes does.
  3. The playbook, against a STUB `hermes` that keeps `config get/set/unset` and
     `plugins enable/remove` in a file: the order of the route writes, the refusals, and that
     `remove` cleans up after a full and after a half-finished install.

What none of this can prove is anything about Hermes itself. That is the proof on the host.
"""
import asyncio, base64, getpass, grp, hashlib, hmac, http.server, importlib.util, json, os, shutil
import logging, subprocess, sys, tempfile, threading

logging.disable(logging.CRITICAL)   # the plugin logs every failure it survives; the checks read its journal

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = os.path.dirname(HERE)
PLUGIN = os.path.join(PROBE, "files", "plugin")
POST = os.path.join(PROBE, "files", "signed_post.py")
BASE = "platforms.webhook.extra.routes."
SECRET = "s" * 64
CHAT = "-1001234567890"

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


def load_plugin(work, settings=None):
    """A private copy of the plugin, so its journal and settings land in a temp directory."""
    target = tempfile.mkdtemp(prefix="plugin-", dir=work)
    for name in ("__init__.py", "plugin.yaml"):
        shutil.copy(os.path.join(PLUGIN, name), target)
    if settings is not None:
        json.dump(settings, open(os.path.join(target, "settings.json"), "w"))
    spec = importlib.util.spec_from_file_location("probe_plugin_%d" % len(os.listdir(work)),
                                                  os.path.join(target, "__init__.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ctx = Ctx()
    module.register(ctx)
    journal = lambda: [json.loads(l) for l in open(os.path.join(target, "journal.jsonl"))]
    return ctx.hooks["pre_gateway_dispatch"], journal


def scene(funnel="ok", route="topic-reset-probe", extra=None, thread="900", with_session=True):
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
    hook, journal = load_plugin(work)
    topic_key = "agent:main:telegram:group:%s:900" % CHAT
    live_key = "agent:main:telegram:group:%s:731" % CHAT

    check("register() leaves a `registered` line with this process id",
          journal()[0]["kind"] == "registered" and journal()[0]["pid"] == os.getpid(), journal())

    # the happy path
    event, gateway, store = scene()
    result = call(hook, event, gateway, store)
    last = journal()[-1]
    check("a probe delivery is skipped", result == {"action": "skip", "reason": "topic-reset-probe"}, result)
    check("the topic's session id changed, through the funnel",
          store._entries[topic_key].session_id == "old-1+" and last["ok"] is True
          and last["sessions"] == [{"key": topic_key.replace(CHAT, "<chat>"), "old": "old-1", "new": "old-1+",
                                    "via": "funnel", "ok": True}], last)
    check("the funnel was handed the TOPIC's source, not the webhook's",
          len(gateway.funnel_sources) == 1 and gateway.funnel_sources[0].platform.value == "telegram"
          and gateway.funnel_sources[0].thread_id == "900", gateway.funnel_sources)
    check("another topic's session is left alone", store._entries[live_key].session_id == "live-1", store.resets)
    check("the journal names the delivery and the thread, and no chat id",
          last["delivery"] == "d1" and last["thread"] == "900" and CHAT not in json.dumps(last), last)

    # everything that must pass through untouched
    event, gateway, store = scene(route="cleaning-hours")
    check("another webhook route passes through", call(hook, event, gateway, store) is None and store.resets == [], store.resets)
    tg = Event(Source("telegram", CHAT, "900"))
    check("a Telegram message passes through", call(hook, tg, gateway, store) is None and store.resets == [])
    legacy = Event(Source("webhook", "webhook:cleaning-hours:abc"))
    check("a legacy-style webhook chat id of another route passes through", call(hook, legacy, gateway, store) is None)
    for name, broken in (("no source", Event(None)), ("a garbage chat id", Event(Source("webhook", "webhook:v2:!!!"))),
                         ("no event", None)):
        try:
            got = asyncio.run(hook(event=broken, gateway=gateway, session_store=store))
        except Exception as exc:
            got = exc
        check("an event with %s passes through and does not raise" % name, got is None, got)

    # the legacy chat id spelling, on the probe route
    event, gateway, store = scene()
    event.source.chat_id = "webhook:topic-reset-probe:d9"
    result = call(hook, event, gateway, store)
    check("the legacy chat id spelling is recognised, thread read from the route's config",
          result is not None and store._entries[topic_key].session_id == "old-1+", journal()[-1])

    # the funnel cannot be used: the store is the fallback
    for mode, via, note in (("raise_before", "store", "before rotating"), ("absent", "store", "no _handle_reset_command"),
                            ("wrong_key", "store", "derives key")):
        event, gateway, store = scene(funnel=mode)
        result, last = call(hook, event, gateway, store), journal()[-1]
        check("funnel %s: falls back to the store, once, and says why" % mode,
              result is not None and last["ok"] is True and last["sessions"][0]["via"] == via
              and store.resets == [topic_key] and note in " ".join(last["sessions"][0].get("notes", [])), last)
    event, gateway, store = scene(funnel="wrong_key")
    call(hook, event, gateway, store)
    check("a funnel that would reset another key is never called", gateway.funnel_sources == [], gateway.funnel_sources)
    event, gateway, store = scene(funnel="raise_after")
    result, last = call(hook, event, gateway, store), journal()[-1]
    check("funnel raising AFTER it rotated: kept, not rotated a second time",
          last["ok"] is True and last["sessions"][0]["via"] == "funnel" and store.resets == [topic_key], last)

    # failures are recorded and still skipped
    event, gateway, store = scene(with_session=False)
    result, last = call(hook, event, gateway, store), journal()[-1]
    check("no stored session for the topic: skipped, not ok, said so",
          result is not None and last["ok"] is False and "no stored session" in last.get("error", ""), last)
    event, gateway, store = scene(extra={"chat_id": int(CHAT)})
    result, last = call(hook, event, gateway, store), journal()[-1]
    check("a route with no thread id: skipped, nothing reset",
          result is not None and last["ok"] is False and store.resets == [] and "thread id" in last.get("error", ""), last)
    event, gateway, store = scene()
    result, last = asyncio.run(hook(event=event, gateway=None, session_store=None)), journal()[-1]
    check("called with no gateway: skipped, not raised", result is not None and last["ok"] is False, last)
    event, gateway, store = scene()
    store.lookup_by_session_key = None   # the store's API is not what was read
    try:
        result = call(hook, event, gateway, store)
    except Exception as exc:
        result = exc
    check("a session store that is not what was read: skipped, recorded, not raised",
          result == {"action": "skip", "reason": "topic-reset-probe"} and journal()[-1]["ok"] is False, (result, journal()[-1]))

    # settings
    hook2, journal2 = load_plugin(work, {"route": "another-probe", "method": "store"})
    event, gateway, store = scene(route="another-probe")
    result, last = call(hook2, event, gateway, store), journal2()[-1]
    check("settings.json names the route and the method",
          result is not None and last["sessions"][0]["via"] == "store" and gateway.funnel_sources == [], last)
    event, gateway, store = scene()
    check("with another route configured, the default route passes through", call(hook2, event, gateway, store) is None)


# --------------------------------------------------------------------------------------------
# 2 and 3 share one local server: /health, and POSTs checked the way Hermes checks them
# --------------------------------------------------------------------------------------------

class Server(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"ok"}')

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        ts = self.headers.get("X-Webhook-Timestamp", "")
        want = hmac.new(SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        ok = hmac.compare_digest(want, self.headers.get("X-Webhook-Signature-V2", ""))
        Server.seen.append({"path": self.path, "ok": ok, "id": self.headers.get("X-Request-ID"), "body": json.loads(body),
                            "v1": self.headers.get("X-Webhook-Signature")})
        self.send_response(202 if ok else 401); self.end_headers()
        self.wfile.write(json.dumps({"status": "accepted" if ok else "bad signature"}).encode())

    def log_message(self, *a):
        pass


def test_post(work, port):
    env = os.path.join(work, "post.env")
    open(env, "w").write("ANTHROPIC_API_KEY=x\n\n# a comment\nWEBHOOK_SECRET=%s\nTELEGRAM_HOME_CHANNEL=%s\n" % (SECRET, CHAT))
    journal = os.path.join(work, "post-journal.jsonl")

    def post(*extra):
        r = subprocess.run([sys.executable, POST, "--url", "http://127.0.0.1:%d/webhooks/topic-reset-probe" % port,
                            "--env-file", env, *extra], capture_output=True, text=True)
        return r.returncode, r.stdout, r.stderr

    Server.seen.clear()
    rc, out, err = post("--body", '{"event_type":"topic_reset_probe"}')
    got = json.loads(out) if out.strip() else {}
    check("a post is signed the way Hermes verifies (V2: timestamp.body), and answered",
          rc == 0 and got.get("status") == 202 and Server.seen[-1]["ok"] and Server.seen[-1]["v1"] is None, (out, err, Server.seen))
    check("the body carries the event type and a nonce",
          Server.seen[-1]["body"].get("event_type") == "topic_reset_probe" and len(Server.seen[-1]["body"].get("nonce", "")) == 8, Server.seen)
    rc, out, err = post()
    check("every post has a fresh delivery id", rc == 0 and Server.seen[-1]["id"] != Server.seen[-2]["id"]
          and Server.seen[-1]["id"] == json.loads(out)["delivery"], Server.seen)
    check("the secret is never printed", SECRET not in out + err)

    rc, out, err = post("--journal", journal, "--journal-wait", "0.2")
    check("no plugin record is reported as null, not as an error", rc == 0 and json.loads(out)["plugin"] is None, out)

    def plugin_writes_later():
        import time
        time.sleep(0.6)
        open(journal, "w").write(json.dumps({"kind": "reset", "delivery": Server.seen[-1]["id"], "ok": True}) + "\n")
    threading.Thread(target=plugin_writes_later, daemon=True).start()
    rc, out, err = post("--journal", journal, "--journal-wait", "5")
    check("the plugin's record of this delivery is read back", rc == 0 and (json.loads(out).get("plugin") or {}).get("ok") is True, out)

    open(env, "w").write("WEBHOOK_SECRET=wrong\n")
    rc, out, err = post()
    check("a refused post is reported with its status, not hidden", rc == 0 and json.loads(out)["status"] == 401, out)
    open(env, "w").write("OTHER=1\n")
    rc, out, err = post()
    check("no secret in the env file: nothing is sent", rc == 2 and "not found" in out, (rc, out))
    open(os.path.join(work, "post.env2"), "w").write("WEBHOOK_SECRET=%s\n" % SECRET)
    r = subprocess.run([sys.executable, POST, "--url", "http://127.0.0.1:9/webhooks/x", "--env-file",
                        os.path.join(work, "post.env2"), "--timeout", "3"], capture_output=True, text=True)
    check("no answer at all exits non-zero", r.returncode == 1 and "error" in json.loads(r.stdout), r.stdout)


# --------------------------------------------------------------------------------------------
# 3. the playbook, against a stub `hermes`
# --------------------------------------------------------------------------------------------

STUB = r'''#!/usr/bin/env python3
import json, os, shutil, sys
home = os.path.join(os.environ["HOME"], ".hermes")
state_file, log_file = os.path.join(home, "state.json"), os.path.join(home, "calls.log")
state = json.load(open(state_file)) if os.path.exists(state_file) else {"keys": {}, "enabled": []}
def coerce(v):
    if os.environ.get("STUB_STRING_BOOL"): return v
    return {"true": True, "false": False}.get(v.lower(), int(v) if v.lstrip("-").isdigit() else v)
def scalar(v):
    if isinstance(v, bool): return "true" if v else "false"
    if isinstance(v, int): return str(v)
    return "'%s'" % str(v).replace("'", "''")
def dump(d, depth=0):
    out = ""
    for k, v in d.items():
        if isinstance(v, dict): out += "  " * depth + k + ":\n" + dump(v, depth + 1)
        else: out += "  " * depth + "%s: %s\n" % (k, scalar(v))
    return out
def save():
    json.dump(state, open(state_file, "w"))
    tree = {}
    for k, v in state["keys"].items():
        node = tree
        parts = k.split(".")
        for p in parts[:-1]: node = node.setdefault(p, {})
        node[parts[-1]] = v
    text = dump(tree) + "plugins:\n  enabled:" + ("".join("\n  - " + n for n in state["enabled"]) if state["enabled"] else " []") + "\n"
    open(os.path.join(home, "config.yaml"), "w").write(text)
open(log_file, "a").write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1] == "config":
    act, key = sys.argv[2], sys.argv[3]
    if act == "set":
        if not key.endswith(os.environ.get("STUB_DROP", "\0")): state["keys"][key] = coerce(sys.argv[4])
    elif act == "unset":
        for k in [k for k in state["keys"] if k == key or k.startswith(key + ".")]: del state["keys"][k]
    save()
elif sys.argv[1] == "plugins":
    act, name = sys.argv[2], sys.argv[3]
    d = os.path.join(home, "plugins", name)
    if not os.path.exists(os.path.join(d, "plugin.yaml")):
        print("Plugin '%s' not found" % name); sys.exit(1)
    if act == "enable":
        if name not in state["enabled"]: state["enabled"].append(name)
        if os.environ.get("STUB_GATEWAY_LOADS"):   # the running gateway loads it and says so
            open(os.path.join(d, "journal.jsonl"), "a").write(json.dumps({"kind": "registered", "pid": int(os.environ["STUB_GATEWAY_LOADS"])}) + "\n")
        open(os.path.join(d, "journal.jsonl"), "a").write(json.dumps({"kind": "registered", "pid": os.getpid()}) + "\n")
    elif act == "remove":
        if os.environ.get("STUB_REMOVE_FAILS"): sys.exit(1)
        shutil.rmtree(d)
        if name in state["enabled"]: state["enabled"].remove(name)
    save()
'''


def test_playbook(work, port):
    if not shutil.which("ansible-playbook"):
        print("SKIP: ansible-playbook not on PATH (the playbook half was not run)")
        return
    home = os.path.join(work, "home"); data = os.path.join(home, ".hermes"); os.makedirs(data)
    stub = os.path.join(work, "hermes"); open(stub, "w").write(STUB); os.chmod(stub, 0o755)
    plugin_dir = os.path.join(data, "plugins", "topic-reset-probe")
    RESET, ASK = BASE + "topic-reset-probe.", BASE + "topic-ask-probe."

    def fresh(keys=None, enabled=None):
        shutil.rmtree(data); os.makedirs(data)
        open(os.path.join(data, ".env"), "w").write("WEBHOOK_SECRET=%s\nTELEGRAM_HOME_CHANNEL=%s\n" % (SECRET, CHAT))
        json.dump({"keys": keys or {}, "enabled": enabled or []}, open(os.path.join(data, "state.json"), "w"))
        subprocess.run([stub, "config", "set", "model.provider", "anthropic"], env={**os.environ, "HOME": home}, check=True)

    def run(action, env=None, **extra):
        log = os.path.join(data, "calls.log")
        if os.path.exists(log): os.remove(log)
        ev = {"probe_action": action, "hermes_home": home, "hermes_cli": stub, "ansible_become": False,
              "hermes_user": getpass.getuser(), "hermes_group": grp.getgrgid(os.getgid()).gr_name,
              "hermes_webhook_port": port, "probe_offline": True, "probe_offline_pid": "4242",
              "probe_loaded_retries": 1, "probe_loaded_delay": 0, "ansible_python_interpreter": sys.executable, **extra}
        r = subprocess.run(["ansible-playbook", "-i", "localhost,", "-c", "local", os.path.join(PROBE, "probe.yml"),
                            "-e", json.dumps(ev)], capture_output=True, text=True,
                           env={**os.environ, "HOME": home, "ANSIBLE_NOCOLOR": "1", **(env or {})})
        calls = [json.loads(l) for l in open(log)] if os.path.exists(log) else []
        state = json.load(open(os.path.join(data, "state.json")))
        return r.returncode, calls, state, r.stdout + r.stderr

    writes = lambda calls: [(c[1], c[2][len(BASE):]) for c in calls if c[0] == "config"]
    LIVE = {BASE + "cleaning-hours.deliver_extra.message_thread_id": 731, BASE + "cleaning-hours.enabled": True,
            BASE + "cleaning-hours.deliver": "telegram"}

    # --- routes ---
    fresh(dict(LIVE))
    rc, calls, state, out = run("routes", probe_thread_id="900")
    keys = state["keys"]
    order = ["enabled", "deliver_extra.message_thread_id", "deliver_extra.chat_id", "mirror_to_session", "prompt",
             "deliver", "deliver_only"]
    want = ([("set", "topic-reset-probe.enabled"), ("set", "topic-ask-probe.enabled")]
            + [("set", "topic-reset-probe." + k) for k in order[1:]] + [("set", "topic-ask-probe." + k) for k in order[1:]]
            + [("set", "topic-reset-probe.enabled"), ("set", "topic-ask-probe.enabled")])
    check("routes: both closed first, thread id before delivery, both opened last", rc == 0 and writes(calls) == want, (writes(calls), out))
    check("the reset route is an agent-run route that delivers to a log",
          keys.get(RESET + "deliver") == "log" and keys.get(RESET + "deliver_only") is False
          and keys.get(RESET + "mirror_to_session") is False and keys.get(RESET + "enabled") is True, keys)
    check("the ask route is a mirrored template into Telegram",
          keys.get(ASK + "deliver") == "telegram" and keys.get(ASK + "deliver_only") is True
          and keys.get(ASK + "mirror_to_session") is True and keys.get(ASK + "enabled") is True, keys)
    check("both carry the throwaway thread and the home channel's chat, read from .env",
          all(keys.get(r + "deliver_extra.message_thread_id") == 900 and keys.get(r + "deliver_extra.chat_id") == int(CHAT)
              for r in (RESET, ASK)), keys)
    check("prompts are one line, do not start like YAML, and no secret is set on a route",
          all("\n" not in keys[r + "prompt"] and keys[r + "prompt"][0] not in "{[-" and "{nonce}" in keys[r + "prompt"]
              for r in (RESET, ASK)) and not any("secret" in k for k in keys), keys)
    check("the live route is untouched", all(keys.get(k) == v for k, v in LIVE.items()), keys)
    check("the chat id is not printed", CHAT not in out, out)

    rc, calls, state, out = run("routes", probe_thread_id="900")
    check("routes: a second run writes nothing", rc == 0 and calls == [], (calls, out))
    rc, calls, state, out = run("routes", probe_thread_id="901")
    check("routes: a changed thread is closed, set, opened",
          rc == 0 and writes(calls) == [("set", "topic-reset-probe.enabled"), ("set", "topic-ask-probe.enabled"),
                                        ("set", "topic-reset-probe.deliver_extra.message_thread_id"),
                                        ("set", "topic-ask-probe.deliver_extra.message_thread_id"),
                                        ("set", "topic-reset-probe.enabled"), ("set", "topic-ask-probe.enabled")], (writes(calls), out))

    for bad, why in (("", "empty"), ("1", "General"), ("abc", "not a number"), ("731", "a live route's topic")):
        fresh(dict(LIVE))
        rc, calls, state, out = run("routes", probe_thread_id=bad)
        check("routes: thread id %r (%s) is refused before anything is written" % (bad, why), rc != 0 and calls == [], (calls, out))
    fresh(dict(LIVE))
    rc, calls, state, out = run("routes", probe_thread_id="900", env={"STUB_STRING_BOOL": "1"})
    check("routes: a boolean stored as text is refused and the routes stay closed",
          rc != 0 and state["keys"].get(ASK + "enabled") == "false" and "did not read back" in out, out)
    fresh(dict(LIVE))
    rc, calls, state, out = run("routes", probe_thread_id="900", env={"STUB_DROP": "topic-reset-probe.deliver"})
    check("routes: a write that does not stick leaves the routes closed",
          rc != 0 and state["keys"].get(RESET + "enabled") is False and state["keys"].get(ASK + "enabled") is False, out)
    rc, calls, state, out = run("")
    check("no action is refused", rc != 0 and calls == [] and "probe_action" in out, out)

    # --- plugin ---
    fresh(dict(LIVE))
    rc, calls, state, out = run("plugin", env={"STUB_GATEWAY_LOADS": "4242"})
    check("plugin: files in place, enabled, and seen loaded by the running gateway",
          rc == 0 and state["enabled"] == ["topic-reset-probe"] and ["plugins", "enable", "topic-reset-probe"] in calls
          and os.path.exists(os.path.join(plugin_dir, "__init__.py")) and os.path.exists(os.path.join(plugin_dir, "plugin.yaml"))
          and json.load(open(os.path.join(plugin_dir, "settings.json"))) == {"route": "topic-reset-probe", "method": "funnel"}
          and "no restart" in out, out)
    rc, calls, state, out = run("plugin", probe_method="store", env={"STUB_GATEWAY_LOADS": "4242"})
    check("plugin: a re-run does not enable twice, and can change the method",
          rc == 0 and calls == [] and json.load(open(os.path.join(plugin_dir, "settings.json")))["method"] == "store", (calls, out))
    fresh(dict(LIVE))
    rc, calls, state, out = run("plugin")
    check("plugin: loaded only by the CLI, not by the gateway, is refused and says a restart was not tried",
          rc != 0 and "No restart was tried" in out, out)
    rc, calls, state, out = run("plugin", probe_method="hammer")
    check("plugin: an unknown method is refused", rc != 0 and calls == [], out)

    # --- post ---
    fresh(dict(LIVE))
    Server.seen.clear()
    rc, calls, state, out = run("post", probe_post="reset")
    check("post reset: one signed POST to the reset route, from a script that is not left behind",
          rc == 0 and len(Server.seen) == 1 and Server.seen[0]["ok"] and Server.seen[0]["path"] == "/webhooks/topic-reset-probe"
          and Server.seen[0]["body"]["event_type"] == "topic_reset_probe" and SECRET not in out, (Server.seen, out))
    rc, calls, state, out = run("post", probe_post="ask")
    check("post ask: goes to the ask route", rc == 0 and Server.seen[-1]["path"] == "/webhooks/topic-ask-probe" and Server.seen[-1]["ok"], (Server.seen, out))
    rc, calls, state, out = run("post")
    check("post: which route must be said", rc != 0 and len(Server.seen) == 2, out)

    # --- install, status, remove ---
    fresh(dict(LIVE))
    rc, calls, state, out = run("install", probe_thread_id="900", env={"STUB_GATEWAY_LOADS": "4242"})
    check("install: routes and plugin in one run", rc == 0 and state["enabled"] == ["topic-reset-probe"]
          and state["keys"].get(RESET + "enabled") is True and state["keys"].get(ASK + "enabled") is True, out)
    rc, calls, state, out = run("status")
    check("status: read-only, and reports both routes and the plugin",
          rc == 0 and calls == [] and "topic-reset-probe: present" in out and "topic-ask-probe: present" in out
          and '"plugin_in_enabled_list": true' in out and CHAT not in out, out)

    def gone(state):
        return (not any(k.startswith(RESET) or k.startswith(ASK) for k in state["keys"]) and state["enabled"] == []
                and not os.path.exists(plugin_dir))

    rc, calls, state, out = run("remove")
    check("remove: routes unset, plugin removed with Hermes's verb, the journal shown first",
          rc == 0 and gone(state) and ["config", "unset", BASE + "topic-reset-probe"] in calls
          and ["config", "unset", BASE + "topic-ask-probe"] in calls and ["plugins", "remove", "topic-reset-probe"] in calls
          and "registered" in out, (calls, out))
    check("remove: the live route is untouched", all(state["keys"].get(k) == v for k, v in LIVE.items()), state)
    rc, calls, state, out = run("remove")
    check("remove: a second run does nothing and passes", rc == 0 and calls == [] and gone(state), (calls, out))

    # half-finished installs
    fresh(dict(LIVE))
    run("routes", probe_thread_id="900", env={"STUB_DROP": "topic-ask-probe.deliver"})   # ends with closed routes
    rc, calls, state, out = run("remove")
    check("remove after routes that never opened", rc == 0 and gone(state), out)
    fresh(dict(LIVE), enabled=["topic-reset-probe"])    # in the enabled list, directory gone
    rc, calls, state, out = run("remove")
    check("remove with the name still enabled and no directory: put back, then removed by Hermes",
          rc == 0 and gone(state) and ["plugins", "remove", "topic-reset-probe"] in calls, (calls, out))
    fresh(dict(LIVE))
    os.makedirs(plugin_dir); open(os.path.join(plugin_dir, "__init__.py"), "w").write("")   # files, never enabled, no manifest
    rc, calls, state, out = run("remove")
    check("remove with a directory Hermes does not know as a plugin: the directory still goes", rc == 0 and gone(state), out)
    fresh(dict(LIVE), enabled=["topic-reset-probe"])
    rc, calls, state, out = run("remove", env={"STUB_REMOVE_FAILS": "1"})
    check("remove that cannot take the name off the enabled list fails and says what is left",
          rc != 0 and "in plugins.enabled: True" in out, out)


def main():
    work = tempfile.mkdtemp(prefix="topic-reset-probe-")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        test_plugin(work)
        test_post(work, srv.server_port)
        test_playbook(work, srv.server_port)
    finally:
        srv.shutdown()
        shutil.rmtree(work, ignore_errors=True)
    print("\n%d failed" % len(failures) if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
