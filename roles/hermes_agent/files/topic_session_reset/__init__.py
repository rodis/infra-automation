"""Reset a Telegram topic's session when the reconciler says an instance of its work finished.

Installed by roles/hermes_agent (infra-automation) into ~/.hermes/plugins/topic-session-reset/.
DO NOT EDIT ON THE HOST: the role overwrites this file on every run.

In `pre_gateway_dispatch` it looks at webhook deliveries on the routes named in `settings.json`
beside this file (the role writes it from the routes marked `reset: true`). Such a delivery
resets the session of the Telegram topic the route's `deliver_extra` names, and is then dropped
(`{"action": "skip"}`): no admission, no model run, nothing sent. Any other delivery, and any
Telegram message, returns None and passes untouched.

Proven on the agent host on 2026-12-30 against Hermes 2e0157dd93 (v1.0.0), as a throwaway copy
of this code: the hook fires on a signed POST to an agent-run route, the topic's session is
replaced through the gateway's own `/new` path in 0.3 s, nothing appears in the topic, and the
next mirrored question lands in the new session.

Rules it keeps:

  * A delivery on a reset route is ALWAYS skipped, also when the reset fails. An exception out
    of this hook is swallowed upstream and the delivery falls through to a model run.
  * `gateway._handle_reset_command(event)` resets the session of `event.source`. Handed the
    webhook event as it is, it would reset the webhook delivery's own session. So it is handed a
    stand-in whose source is the topic's own stored origin.
  * The reply `/new` would send is that handler's RETURN value. It is dropped here.
  * If that handler cannot be used, the session store's own reset is the fallback. It rotates
    the session and leaves the gateway's cached state for that topic behind. Never seen needed.
  * No Hermes module is imported. Everything is reached through the objects the hook is given,
    so an internal renamed by an upgrade shows up as a recorded failure, not as a plugin that
    fails to load. Upstream pins no version; this is what an upgrade breaks first.

What it leaves beside itself, both small and bounded:

  * `registered.json`: process id -> time, for every LIVE process that loaded this plugin. The
    `hermes` CLI loads plugins too, so the role tells "loaded by the running gateway" from
    "loaded by a command" by looking for the gateway's own process id here.
  * `resets.jsonl`: one line per reset delivery, the last 100. The POST is answered 202 whether
    or not the reset worked, so this and the gateway's log are where a failed reset shows.
    A session key carries the group's chat id; it is masked here.
"""

from __future__ import annotations

import base64
import copy
import inspect
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("topic_session_reset")

_HERE = Path(__file__).resolve().parent
_SETTINGS = _HERE / "settings.json"
_REGISTERED = _HERE / "registered.json"
_RESETS = _HERE / "resets.jsonl"
_RESETS_KEEP = 100
_SKIP = {"action": "skip", "reason": "topic-session-reset"}


def _reset_routes() -> List[str]:
    """The routes this plugin acts on, read on every webhook delivery so the role can change
    them without a restart. A missing or broken file means NO route: the plugin then does
    nothing at all, which is the safe reading of a file it cannot trust."""
    try:
        routes = json.loads(_SETTINGS.read_text(encoding="utf-8")).get("routes")
        return [r.strip() for r in routes if isinstance(r, str) and r.strip()] if isinstance(routes, list) else []
    except Exception:
        return []


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except Exception:
        return True   # exists, not ours to signal
    return True


def _note_registered() -> None:
    """Add this process to registered.json and drop the ones that are gone. Under a lock: a
    `hermes` command and the gateway can load the plugin at the same moment, and an entry lost
    to that race would make the role report a loaded plugin as missing."""
    try:
        import fcntl
        with open(str(_REGISTERED) + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                known = json.loads(_REGISTERED.read_text(encoding="utf-8"))
            except Exception:
                known = {}
            live = {pid: at for pid, at in known.items() if str(pid).isdigit() and _alive(int(pid))}
            live[str(os.getpid())] = _now()
            tmp = Path(str(_REGISTERED) + ".tmp")
            tmp.write_text(json.dumps(live, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(str(tmp), str(_REGISTERED))
    except Exception:
        logger.warning("topic-session-reset: could not write %s", _REGISTERED, exc_info=True)


def _record(record: Dict[str, Any]) -> None:
    line = json.dumps({"at": _now(), "pid": os.getpid(), **record}, sort_keys=True, default=str)
    logger.info("topic-session-reset: %s", line)
    try:
        try:
            lines = _RESETS.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        lines = (lines + [line])[-_RESETS_KEEP:]
        tmp = Path(str(_RESETS) + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(_RESETS))
    except Exception:
        logger.warning("topic-session-reset: could not write %s", _RESETS, exc_info=True)


def _platform_name(platform: Any) -> str:
    return str(getattr(platform, "value", platform) or "").lower()


def _webhook_route(event: Any) -> Optional[str]:
    """The route a webhook delivery arrived on, or None for anything that is not one.

    The webhook adapter encodes (profile, route, delivery id) in `source.chat_id` as
    `webhook:v2:<urlsafe base64 of a JSON list>`; older admissions carry `webhook:<route>:<id>`.
    """
    try:
        source = getattr(event, "source", None)
        if source is None or _platform_name(getattr(source, "platform", None)) != "webhook":
            return None
        chat_id = str(getattr(source, "chat_id", "") or "")
        prefix = "webhook:v2:"
        if chat_id.startswith(prefix):
            token = chat_id[len(prefix):]
            decoded = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
            return str(decoded[1])
        parts = chat_id.split(":", 2)
        return parts[1] if len(parts) == 3 and parts[0] == "webhook" else None
    except Exception:
        return None


def _webhook_adapter(gateway: Any, source: Any) -> Any:
    ref = getattr(source, "_transport_adapter_ref", None)
    adapter = ref() if callable(ref) else None
    if adapter is not None:
        return adapter
    for platform, candidate in (getattr(gateway, "adapters", None) or {}).items():
        if _platform_name(platform) == "webhook":
            return candidate
    return None


def _topic_of(gateway: Any, source: Any, route: str) -> Tuple[str, str]:
    """(chat id, thread id) of the route's topic, as text. Read from what the adapter kept for
    this delivery, else from the route's own config. Both are there with `deliver: log` too."""
    adapter = _webhook_adapter(gateway, source)
    if adapter is None:
        raise RuntimeError("no webhook adapter reachable from the hook")
    info = (getattr(adapter, "_delivery_info", None) or {}).get(str(getattr(source, "chat_id", "")))
    extra = (info or {}).get("deliver_extra")
    if not extra:
        extra = ((getattr(adapter, "_routes", None) or {}).get(route) or {}).get("deliver_extra")
    extra = extra or {}
    chat = str(extra.get("chat_id") or "").strip()
    thread = str(extra.get("message_thread_id") or extra.get("thread_id") or "").strip()
    if not chat or not thread:
        raise RuntimeError("route %s carries no chat id or no thread id in deliver_extra" % route)
    return chat, thread


def _topic_entries(session_store: Any, chat: str, thread: str) -> List[Any]:
    """Every stored session whose origin is (telegram, chat, thread). Matched on the stored
    origin, which is what `gateway/mirror.py` matches on, so the session reset here is the one a
    mirrored question lands in. A topic is one shared session, so this is normally one entry."""
    entries = getattr(session_store, "_entries", None)
    if not isinstance(entries, dict):
        raise RuntimeError("session store exposes no _entries mapping")
    found = []
    for entry in list(entries.values()):
        origin = getattr(entry, "origin", None)
        if origin is None or _platform_name(getattr(origin, "platform", None)) != "telegram":
            continue
        if str(getattr(origin, "chat_id", "")) != chat:
            continue
        if str(getattr(origin, "thread_id", None) or "") != thread:
            continue
        found.append(entry)
    return found


def _current_id(session_store: Any, key: str) -> Optional[str]:
    entry = session_store.lookup_by_session_key(key)
    return getattr(entry, "session_id", None) if entry is not None else None


class _ResetEvent:
    """What `/new`'s handler reads from its event: the source, no command arguments (they would
    become the new session's title), and the interrupt acknowledgement it calls first."""

    def __init__(self, source: Any) -> None:
        self.source = source
        self.text = ""

    def get_command_args(self) -> str:
        return ""

    def accept_interrupt(self) -> None:
        return None


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


async def _reset_by_store(gateway: Any, session_store: Any, key: str) -> None:
    store = getattr(gateway, "async_session_store", None)
    reset = getattr(store, "reset_session", None) if store is not None else None
    await _maybe_await((reset or session_store.reset_session)(key))


def _masked(text: Any, chat: str) -> str:
    return str(text).replace(chat, "<chat>") if chat else str(text)


async def _reset_entry(gateway: Any, session_store: Any, entry: Any, chat: str) -> Dict[str, Any]:
    key = str(getattr(entry, "session_key", ""))
    old = getattr(entry, "session_id", None)
    out: Dict[str, Any] = {"key": _masked(key, chat), "old": old, "new": None, "via": None, "ok": False}
    notes: List[str] = []

    funnel = getattr(gateway, "_handle_reset_command", None)
    key_of = getattr(gateway, "_session_key_for_source", None)
    origin = getattr(entry, "origin", None)
    try:
        source = copy.copy(origin)
    except Exception:
        source = origin
    if not callable(funnel) or not callable(key_of):
        notes.append("gateway has no _handle_reset_command or _session_key_for_source")
    elif str(key_of(source)) != key:
        # The handler resets the key it derives from the source. If that is not this entry's
        # key it would reset some other session, so it is not called at all.
        notes.append("origin derives key %s, not this entry's" % _masked(key_of(source), chat))
    else:
        try:
            await _maybe_await(funnel(_ResetEvent(source)))
            out["via"] = "new"
        except Exception as exc:
            if _current_id(session_store, key) not in (None, old):
                out["via"] = "new"
                notes.append("/new handler raised after rotating: %s" % _masked(repr(exc), chat))
            else:
                notes.append("/new handler raised before rotating: %s" % _masked(repr(exc), chat))

    if out["via"] is None:
        await _reset_by_store(gateway, session_store, key)
        out["via"] = "store"

    out["new"] = _current_id(session_store, key)
    out["ok"] = bool(out["new"]) and out["new"] != old
    if notes:
        out["notes"] = notes
    return out


async def _on_pre_gateway_dispatch(event: Any = None, gateway: Any = None,
                                   session_store: Any = None, **_extra: Any) -> Optional[Dict[str, str]]:
    route = _webhook_route(event)
    if route is None or route not in _reset_routes():
        return None

    started = time.monotonic()
    record: Dict[str, Any] = {"route": route, "delivery": str(getattr(event, "message_id", "") or ""),
                              "sessions": [], "ok": False}
    chat = ""
    try:
        if gateway is None or session_store is None:
            raise RuntimeError("hook was called without gateway or session_store")
        chat, thread = _topic_of(gateway, event.source, route)
        record["thread"] = thread
        entries = _topic_entries(session_store, chat, thread)
        if not entries:
            # Not a failure of the reset: a topic nobody has written in has no log to shorten.
            record["error"] = "no stored session for this topic; nothing to reset"
        for entry in entries:
            try:
                record["sessions"].append(await _reset_entry(gateway, session_store, entry, chat))
            except Exception as exc:
                record["sessions"].append({
                    "key": _masked(getattr(entry, "session_key", ""), chat), "ok": False,
                    "old": getattr(entry, "session_id", None), "error": _masked(repr(exc), chat)})
        record["ok"] = bool(record["sessions"]) and all(s.get("ok") for s in record["sessions"])
    except Exception as exc:
        record["error"] = _masked(repr(exc), chat)
        logger.warning("topic-session-reset: reset failed on route %s", route, exc_info=True)
    record["seconds"] = round(time.monotonic() - started, 3)
    _record(record)
    return dict(_SKIP)


def register(ctx: Any) -> None:
    ctx.register_hook("pre_gateway_dispatch", _on_pre_gateway_dispatch)
    _note_registered()
    logger.info("topic-session-reset: registered in pid %d for routes %s", os.getpid(), _reset_routes())
