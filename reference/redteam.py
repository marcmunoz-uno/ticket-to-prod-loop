"""Red-team runner for the self-healing product loop.

Structure:

    baseline checks on a clean tree
    isolated git worktree branched from origin/main
    RED-TEAM (adversarial agent) probes the runtime for user-visible
        failure modes and returns evidence-backed findings
    findings are validated, written to findings/<id>.json, and appended to
        TICKETS.md as `open` tickets
    worktree is deleted — nothing from the probe leaks back

The output contract feeds the fix loop: a finding's `repro` + `failing_test`
become the bug report passed to run_fix_loop(). Evidence is required — a
finding without a deterministic repro is discarded (same rule as
reproduce-before-fixing, applied upstream).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess  # noqa: F401 (kept for parity with fixloop's imports)
import sys
import time
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[1]
PROMPTS = REPO_DIR / "prompts"
TICKETS = REPO_DIR / "TICKETS.md"
FINDINGS_DIR = REPO_DIR / "findings"

REDTEAM_TIMEOUT = int(os.environ.get("REDTEAM_TIMEOUT", "2400"))

# Reuse the loop mechanics from fixloop.py (worktrees, checks, brace-balanced
# JSON extraction). They are module-internal on purpose; this companion script
# is part of the same reference package.
sys.path.insert(0, str(REPO_DIR / "reference"))
from fixloop import _run, _worktree_add, _worktree_remove, run_checks  # noqa: E402


def _balanced_json(text: str) -> list[str]:
    """Every brace-balanced candidate object in order (see fixloop._parse_verdict)."""
    candidates: list[str] = []
    depth = 0
    start = -1
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start != -1:
                candidates.append(text[start:i + 1])
                start = -1
    return candidates


VALID_SEVERITY = ("critical", "high", "medium", "low")


def parse_findings(text: str) -> list[dict]:
    """Extract findings from the red-team's JSON output, fail-closed."""
    found: list[dict] = []
    seen: set = set()
    for candidate in _balanced_json(text):
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        items: list = []
        if isinstance(parsed, dict) and isinstance(parsed.get("findings"), list):
            items = parsed["findings"]
        elif isinstance(parsed, list):
            items = parsed
        elif isinstance(parsed, dict):
            items = [parsed]
        for item in items:
            if not isinstance(item, dict):
                continue
            if not item.get("title") or not item.get("repro") or not item.get("user_impact"):
                continue  # evidence required — discard anything partial
            if item.get("severity") not in VALID_SEVERITY:
                item["severity"] = "medium"
            key = item.get("id") or (item.get("title"), item.get("repro"))
            if key in seen:
                continue
            seen.add(key)
            found.append(item)
        if found:
            break  # first valid batch wins; duplicates (stdout+stderr) ignored
    return found


def finding_to_bug_text(f: dict) -> str:
    """Turn a validated finding into the ticket text the fix loop consumes."""
    return (
        f"RED-TEAM FINDING ({f.get('severity')}): {f.get('title')}\n\n"
        f"User impact: {f.get('user_impact')}\n\n"
        f"Repro:\n{f.get('repro')}\n\n"
        f"Failing test: {f.get('failing_test') or 'none provided'}\n\n"
        f"Root-cause hypothesis: {f.get('root_cause_hypothesis') or 'unknown'}\n\n"
        f"Evidence: {f.get('evidence') or 'see repro'}\n"
        + ("\nTWO-KEY PATH: auth/payments/data exposure — verify and stop for a human.\n" if f.get("two_key") else "")
    )


def append_to_tickets(findings: list[dict]) -> list[str]:
    """Append open rows + detail sections to TICKETS.md; returns ticket ids."""
    date = time.strftime("%Y-%m-%d")
    rows: list[str] = []
    details: list[str] = []
    ids: list[str] = []
    for i, f in enumerate(findings):
        tid = f.get("id") or f"rt-{time.strftime('%Y%m%d-%H%M%S')}-{i}"
        f["id"] = tid
        ids.append(tid)
        rows.append(f"| {tid} | {date} | {f.get('severity')} | {f.get('title', '').replace('|', '/')} | open |\n")
        details.append(
            f"\n### {tid} (open)\n"
            f"- severity: {f.get('severity')}\n"
            f"- user impact: {f.get('user_impact')}\n"
            f"- repro: {f.get('repro')}\n"
            f"- failing test: {f.get('failing_test') or 'none'}\n"
            f"- evidence: {f.get('evidence') or 'see repro'}\n"
        )
    header = (
        "# Findings Queue\n\n"
        "Evidence-backed findings from the red-team runs. `open` findings feed the fix\n"
        "loop (`reference/fixloop.py`); when a fix is verified and merged, mark the row\n"
        "`fixed` and link the commit. A finding without a deterministic repro is not\n"
        "kept here.\n\n"
        "| id | date | severity | title | status |\n|---|---|---|---|---|\n"
    )
    existing = TICKETS.read_text() if TICKETS.exists() else ""
    old_details = existing.split("## Details", 1)[1] if "## Details" in existing else ""
    TICKETS.write_text(header + "".join(rows) + "\n---\n\n## Details\n" + old_details + "".join(details))
    return ids


def run_red_team(repo: Path, cli: str = "codex", notify=None, commit: bool = False) -> dict:
    """Adversarial probe → validated findings → intake. Returns a summary dict."""
    repo = Path(repo)
    log = notify or (lambda m: None)
    log(f"redteam: baseline checks on {repo.name}")
    baseline = run_checks(repo)
    log(f"redteam: baseline {'clean' if baseline.ok else f'has pre-existing failures ({len(baseline.failed_tests)})'}")

    slug = time.strftime("%Y%m%d-%H%M%S")
    branch = f"redteam/{slug}"
    try:
        wt = _worktree_add(repo, branch)
    except RuntimeError as e:
        return {"ok": False, "reason": str(e)}

    prompt = (PROMPTS / "redteam.md").read_text()
    prompt += (
        f"\n\n## Target repo baseline\n"
        f"failing tests: {sorted(baseline.failed_tests) or 'none'}\n"
        f"typecheck ok: {baseline.typecheck_ok}\n"
    )
    rc, out = _run([cli, "exec", "--sandbox", "workspace-write", "--skip-git-repo-check", prompt],
                   wt, REDTEAM_TIMEOUT)

    findings = parse_findings(out)
    log(f"redteam: {len(findings)} validated finding(s)")
    FINDINGS_DIR.mkdir(exist_ok=True)
    for i, f in enumerate(findings):
        tid = f.get("id") or f"rt-{slug}-{i}"
        f["id"] = tid
        (FINDINGS_DIR / f"{tid}.json").write_text(json.dumps(f, indent=2) + "\n")
        log(f"redteam:   {tid} [{f.get('severity')}] {f.get('title')}")
    if findings:
        append_to_tickets(findings)
        if commit:
            log("redteam: committing intake (local only, no push)")
            _run(["git", "add", "TICKETS.md", "findings"], REPO_DIR, 60)
            _run(["git", "-c", "user.name=redteam", "-c", "user.email=redteam@localhost",
                  "commit", "-q", "-m", f"redteam: {len(findings)} finding(s) intake ({slug})"],
                 REPO_DIR, 60)

    _worktree_remove(repo, wt, branch)
    return {"ok": True, "findings": findings, "branch": branch,
            "bug_texts": [finding_to_bug_text(f) for f in findings]}


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the red-team probe and file findings.")
    ap.add_argument("--repo", required=True, help="target repo (e.g. bun-tranchi-product)")
    ap.add_argument("--cli", default=os.environ.get("REDTEAM_CLI", "codex"))
    ap.add_argument("--commit", action="store_true", help="commit the intake locally")
    args = ap.parse_args()
    result = run_red_team(Path(args.repo), cli=args.cli, notify=print, commit=args.commit)
    print("REDTEAM RESULT:", json.dumps(result, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
