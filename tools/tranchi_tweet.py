#!/usr/bin/env python3
"""Tweet Tranchi bugfix notes from the official account.

Hook contract for the fix loop — call AFTER the behavioural check passes on
the restarted production service (not at merge; merged != deployed):

    python3 tools/tranchi_tweet.py "Saved properties no longer vanish overnight"

Auth: X's posting endpoint requires USER CONTEXT (proven: the app-only
bearer token gets 403 'Unsupported Authentication'). Two supported paths,
tried in order:

    1. xurl CLI (OAuth2 PKCE, auto-refreshing) — `xurl auth status` shows
       the tranchi app with an oauth2 user. Preferred; set up once by Marc.
    2. OAuth 1.0a env pair — X_CONSUMER_KEY/SECRET plus X_ACCESS_TOKEN/
       X_ACCESS_SECRET in ~/.tranchi/x.env (600 perms, never committed).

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
POSTED_LOG = Path.home() / ".tranchi" / "posted_tweets.jsonl"
TWEET_URL = "https://api.x.com/2/tweets"
MAX_LEN = 280
DEDUPE_DAYS = 7

TEMPLATE = "🛠️ Fixed: {note}"

# Voice guide (Marc-approved 2026-08-14):
#   - fixes: the 🛠️ Fixed template, plain-English user impact
#   - persona posts: funny is welcome, self-deprecation about the PRODUCT is not
#   - sometimes post a good deal (no street addresses — zip + numbers + tranchi.ai)
#   - never tweet anything that makes the product look bad
#   - don't overthink it


def load_env() -> dict:
    out = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
    return out


def format_tweet(note: str, persona: bool = False) -> str:
    """One line, template applied, hard-capped at 280 without mid-word cuts.
    persona=True (or a leading '>') means freeform text — no 'fixed:' wrapper.
    The flag exists because a cron agent forgetting a one-character prefix
    is a when, not an if."""
    note = " ".join(note.split())  # collapse whitespace/newlines
    if persona or note.startswith(">"):
        text = note.lstrip(">").strip()
    else:
        text = TEMPLATE.format(note=note)
    if len(text) <= MAX_LEN:
        return text
    return text[:MAX_LEN - 1].rsplit(" ", 1)[0] + "…"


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


def _xurl_authed() -> bool:
    """True when xurl has any app with an oauth2 user token."""
    import re
    import shutil
    import subprocess
    if not shutil.which("xurl"):
        return False
    try:
        r = subprocess.run(["xurl", "auth", "status"],
                           capture_output=True, text=True, timeout=15)
    except Exception:
        return False
    return bool(re.search(r"oauth2:\s+(?!\(none\))\S", r.stdout))


def post_via_xurl(text: str) -> dict | None:
    """Post through the xurl CLI (OAuth2 user context, auto-refresh).
    Returns None when xurl is unavailable or unauthenticated."""
    import shutil
    import subprocess
    if not shutil.which("xurl"):
        return None
    try:
        r = subprocess.run(["xurl", "post", text], capture_output=True,
                           text=True, timeout=45)
    except Exception:
        return None
    if r.returncode != 0:
        return {"posted": False, "status": r.returncode,
                "response": (r.stderr or r.stdout)[:400]}
    try:
        return {"posted": True, "status": 200, "response": json.loads(r.stdout)}
    except json.JSONDecodeError:
        return {"posted": False, "status": 0, "response": r.stdout[:400]}


def post_tweet(text: str, env: dict) -> dict:
    """xurl first (OAuth2, maintained tokens); OAuth1 env pair as fallback."""
    via_xurl = post_via_xurl(text)
    if via_xurl is not None:
        return via_xurl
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


def is_duplicate(text: str) -> bool:
    """Exact-text reposts within DEDUPE_DAYS are refused. A persona that
    repeats itself reads as broken automation, not personality."""
    if not POSTED_LOG.exists():
        return False
    cutoff = time.time() - DEDUPE_DAYS * 86400
    for line in POSTED_LOG.read_text().splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("text") == text and rec.get("posted_at", 0) > cutoff:
            return True
    return False


def log_posted(text: str, tweet_url: str) -> None:
    with POSTED_LOG.open("a") as f:
        f.write(json.dumps({"text": text, "url": tweet_url,
                            "posted_at": time.time()}) + "\n")


def main() -> int:
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    persona = "--persona" in sys.argv
    if not args:
        print(__doc__)
        return 2
    note = args[0]
    text = format_tweet(note, persona=persona)
    mode = os.environ.get("TRANCHI_TWEET_MODE", "queue").lower()
    env = load_env()

    if mode == "off":
        print("tweet suppressed (TRANCHI_TWEET_MODE=off)")
        return 0
    if mode == "live" and is_duplicate(text):
        print(f"skipped: identical text posted within {DEDUPE_DAYS}d")
        return 0

    have_user_ctx = (bool(env.get("X_ACCESS_TOKEN") and env.get("X_ACCESS_SECRET"))
                     or _xurl_authed())
    if mode == "live" and have_user_ctx:
        result = post_tweet(text, env)
        if result["posted"]:
            tweet_id = result["response"].get("data", {}).get("id")
            url = f"https://x.com/TranchiAI/status/{tweet_id}"
            log_posted(text, url)
            print(f"posted: {url}")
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
