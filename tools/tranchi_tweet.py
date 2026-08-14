#!/usr/bin/env python3
"""Tweet Tranchi bugfix notes from the official account.

Hook contract for the fix loop — call AFTER the behavioural check passes on
the restarted production service (not at merge; merged != deployed):

    python3 tools/tranchi_tweet.py "Saved properties no longer vanish overnight"

Auth: X's posting endpoint requires OAuth 1.0a USER CONTEXT (proven: the
app-only bearer token gets 403 'Unsupported Authentication'). Four values
are read from ~/.tranchi/x.env (600 perms, never committed):

    X_CONSUMER_KEY / X_CONSUMER_SECRET     — app keys (already on file)
    X_ACCESS_TOKEN / X_ACCESS_SECRET       — user-context pair; Marc adds
                                             these himself from the dev
                                             portal (Keys and Tokens ->
                                             Access Token and Secret)

Modes (TRANCHI_TWEET_MODE env, default "queue"):
    queue  — format the tweet, append to ~/.tranchi/pending_tweets.jsonl,
             post nothing. Default until the first live tweet is eyeballed.
    live   — actually post.
    off    — no-op (for maintenance windows).

Stdlib only; no third-party deps.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ENV_FILE = Path.home() / ".tranchi" / "x.env"
QUEUE = Path.home() / ".tranchi" / "pending_tweets.jsonl"
TWEET_URL = "https://api.x.com/2/tweets"
MAX_LEN = 280

TEMPLATE = "🛠️ Fixed: {note}"


def load_env() -> dict:
    out = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
    return out


def format_tweet(note: str) -> str:
    """One line, template applied, hard-capped at 280 without mid-word cuts."""
    note = " ".join(note.split())  # collapse whitespace/newlines
    text = TEMPLATE.format(note=note)
    if len(text) <= MAX_LEN:
        return text
    room = MAX_LEN - len(TEMPLATE.format(note="")) - 1  # 1 for the ellipsis
    return TEMPLATE.format(note=note[:room].rsplit(" ", 1)[0] + "…")


def _pct(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")


def oauth1_header(method: str, url: str, body_params: dict, env: dict) -> str:
    """OAuth 1.0a HMAC-SHA1 signature for a JSON POST (body NOT in signature
    base for application/json — only oauth_* params are signed)."""
    oauth = {
        "oauth_consumer_key": env["X_CONSUMER_KEY"],
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": env["X_ACCESS_TOKEN"],
        "oauth_version": "1.0",
    }
    base = "&".join([method.upper(), _pct(url),
                     _pct("&".join(f"{_pct(k)}={_pct(v)}"
                                   for k, v in sorted(oauth.items())))])
    key = f"{_pct(env['X_CONSUMER_SECRET'])}&{_pct(env['X_ACCESS_SECRET'])}"
    oauth["oauth_signature"] = base64.b64encode(
        hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{_pct(k)}="{_pct(v)}"'
                                for k, v in sorted(oauth.items()))


def post_tweet(text: str, env: dict) -> dict:
    body = json.dumps({"text": text}).encode()
    req = urllib.request.Request(
        TWEET_URL, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": oauth1_header("POST", TWEET_URL, {}, env)})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return {"posted": True, "status": r.status,
                    "response": json.loads(r.read())}
    except urllib.error.HTTPError as e:
        return {"posted": False, "status": e.code,
                "response": e.read().decode(errors="replace")[:400]}


def queue(text: str, reason: str) -> None:
    QUEUE.parent.mkdir(parents=True, exist_ok=True)
    with QUEUE.open("a") as f:
        f.write(json.dumps({"text": text, "reason": reason,
                            "queued_at": time.time()}) + "\n")


def main() -> int:
    import sys
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    note = sys.argv[1]
    text = format_tweet(note)
    mode = os.environ.get("TRANCHI_TWEET_MODE", "queue").lower()
    env = load_env()

    if mode == "off":
        print("tweet suppressed (TRANCHI_TWEET_MODE=off)")
        return 0

    have_user_ctx = env.get("X_ACCESS_TOKEN") and env.get("X_ACCESS_SECRET")
    if mode == "live" and have_user_ctx:
        result = post_tweet(text, env)
        if result["posted"]:
            tweet_id = result["response"].get("data", {}).get("id")
            print(f"posted: https://x.com/i/status/{tweet_id}")
            return 0
        queue(text, f"post failed: HTTP {result['status']}")
        print(f"post failed (HTTP {result['status']}); queued instead")
        print(result["response"])
        return 1

    reason = ("mode=queue" if mode != "live"
              else "missing X_ACCESS_TOKEN/X_ACCESS_SECRET in ~/.tranchi/x.env")
    queue(text, reason)
    print(f"queued ({reason}):\n  {text}  [{len(text)} chars]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
