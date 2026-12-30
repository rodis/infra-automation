#!/usr/bin/env python3
"""THROWAWAY: one signed POST to a Hermes webhook route, for the topic-reset host proof.

Runs ON THE AGENT HOST (the playbook sends it there and removes it afterwards), so the webhook
secret is read from Hermes's own `.env` and never leaves the machine. It is never printed.

Signature: Hermes's generic V2 scheme, the only generic one the installed version accepts
(`gateway/platforms/webhook.py:_validate_signature`): header `X-Webhook-Timestamp` (unix
seconds) and `X-Webhook-Signature-V2` = hex HMAC-SHA256 of `<timestamp>.<raw body>`.

Every post gets a fresh `X-Request-ID`: Hermes takes it as the delivery id, and a repeated id
is answered "duplicate" without reaching the plugin hook.

Prints one JSON object: the delivery id, the HTTP status, the response, how long the POST took,
and (with --journal) the plugin's own record of that delivery, or null if it wrote none.
Exit status is 0 whenever a response came back, whatever its code: what the code means is the
proof's question, not this script's.
"""
import argparse
import hashlib
import hmac
import json
import sys
import time
import urllib.error
import urllib.request
import uuid


def read_secret(env_file, name):
    with open(env_file, encoding="utf-8") as handle:
        for line in handle:
            key, sep, value = line.strip().partition("=")
            if sep and key == name:
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                    value = value[1:-1]
                return value
    return ""


def sign(secret, timestamp, body):
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def journal_record(path, delivery, wait):
    """The plugin's journal line for this delivery, waiting up to `wait` seconds for it."""
    deadline = time.monotonic() + wait
    while True:
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if record.get("delivery") == delivery:
                        return record
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True, help="http://127.0.0.1:<port>/webhooks/<route>")
    parser.add_argument("--env-file", required=True, help="Hermes's .env, holding the secret")
    parser.add_argument("--secret-name", default="WEBHOOK_SECRET")
    parser.add_argument("--body", default="", help="JSON object; a nonce is added if it has none")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="the reset runs inside the POST and may take 30 s of cleanup")
    parser.add_argument("--journal", default="", help="the plugin's journal.jsonl, to read back")
    parser.add_argument("--journal-wait", type=float, default=5.0)
    args = parser.parse_args(argv)

    payload = json.loads(args.body) if args.body.strip() else {}
    if not isinstance(payload, dict):
        parser.error("--body must be a JSON object")
    payload.setdefault("nonce", uuid.uuid4().hex[:8])
    body = json.dumps(payload, separators=(",", ":")).encode()

    secret = read_secret(args.env_file, args.secret_name)
    if not secret:
        print(json.dumps({"error": "%s not found in the env file" % args.secret_name}))
        return 2

    delivery = "topic-reset-probe-" + uuid.uuid4().hex
    timestamp = str(int(time.time()))
    request = urllib.request.Request(args.url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-Request-ID": delivery,
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Signature-V2": sign(secret, timestamp, body),
    })

    started = time.monotonic()
    out = {"delivery": delivery, "nonce": payload["nonce"]}
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            out["status"], text = response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        out["status"], text = exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # no response at all: refused, timed out
        out.update(error=repr(exc), seconds=round(time.monotonic() - started, 3))
        print(json.dumps(out, sort_keys=True))
        return 1
    out["seconds"] = round(time.monotonic() - started, 3)
    try:
        out["response"] = json.loads(text)
    except ValueError:
        out["response"] = text[:500]
    if args.journal:
        out["plugin"] = journal_record(args.journal, delivery, args.journal_wait)
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
