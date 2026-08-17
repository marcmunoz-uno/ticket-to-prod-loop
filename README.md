# ticket-to-prod-loop

A support ticket arrives from a stranger. Twenty minutes later a fix is on `main`, verified by an agent that didn't write it, and the owner gets one message: **pull and redeploy.**

This documents that loop — the architecture, and more usefully, the eight things that went wrong building it.

```
┌── intake ──────────────────────────────────────────────────────────────┐
│  support ticket  →  classify  →  bug? → structured report              │
│                     (bug / question / money / idea)   repro, severity  │
└────────────────────────────────────────────────────────────────────────┘
                                    ↓
┌── fix loop (per bug, isolated worktree branched from origin/main) ─────┐
│  AUTHOR   reproduce first, smallest fix, no test weakening             │
│  CHECK    test + typecheck, diffed against a pre-change baseline       │
│  VERIFY   a DIFFERENT ENGINE, adversarial, reject-by-default           │
│                                                                         │
│  reject → DELETE the worktree → retry with the stated reason (max 3)   │
└────────────────────────────────────────────────────────────────────────┘
                                    ↓
┌── merge gate (serialized) ─────────────────────────────────────────────┐
│  acquire lock  →  rebase onto current origin/main                      │
│                   conflict? stop, hand to a human                      │
│  RE-CHECK on the rebased result  ← verifies what will actually land    │
│  sensitive path? → push branch, ask for approval, do not merge         │
│  else → fast-forward push to main (rejected if main moved)             │
└────────────────────────────────────────────────────────────────────────┘
                                    ↓
              "🚀 REDEPLOY — pull latest main and redeploy"
                 plain English, user impact first, no jargon
                                    ↓
              restart detected → behavioural check → ✅ or alarm
```

Nothing in this loop deploys. Merging lands the fix on `main`; production changes only when a human pulls and redeploys. That boundary is deliberate and discussed below.

### Tweeting fixes (tools/tranchi_tweet.py)

When the restart is detected and the behavioural check passes — the fix is
genuinely live, not just merged — the loop calls:

```bash
python3 tools/tranchi_tweet.py "plain-English user-impact note"
```

It posts `🛠️ Fixed: <note>` from the official account. Deliberate design:

- **Hook point is post-redeploy-verification, never merge.** A tweet at
  merge time announces fixes users can't see yet.
- **Modes via `TRANCHI_TWEET_MODE`:** `queue` (default — formats and files
  to `~/.tranchi/pending_tweets.jsonl`, posts nothing), `live`, `off`.
  Stay in `queue` until the first live tweet has been eyeballed.
- **Auth is OAuth 1.0a user context.** X rejects app-only bearer tokens on
  POST /2/tweets (proven: 403 'Unsupported Authentication'). Credentials
  live in `~/.tranchi/x.env` (600, never committed): consumer key/secret
  plus the access token/secret pair from the portal.
- **Failures queue, never crash the loop.** A tweet is marketing, not a
  gate; a failed post lands in the pending file and the fix pipeline
  continues.

---

## Why each gate exists

Every one of these was added because something failed without it. None are theoretical.

### Reproduce before fixing

An agent that can't demonstrate the bug writes a plausible patch for a bug that may not exist. If the author can't reproduce it, it emits `CANNOT_REPRODUCE` and changes nothing. **A fix for an unobserved bug is worse than no fix** — it consumes a review slot and adds risk while resolving nothing.

This matters more when the report comes from the public. A reported symptom is a claim, not a fact.

### The verifier must be a different engine

Not a fresh context. **A different model.**

Same-model self-review in a fresh session still shares the original's blind spots — it reaches for the same wrong abstractions and finds the same things obvious. The verifier here runs on a different vendor's model entirely, with an adversarial prompt and an explicit reject-by-default stance: *"an approval you cannot support with evidence you personally gathered is worse than a rejection — a rejection costs one more attempt, a bad approval reaches production."*

### Regression is arithmetic, not opinion

Capture the test suite result **before** any change. Any test that passed at baseline and fails after is an automatic reject — **even if the verifier approved.**

The baseline diff is arithmetic; the verifier is a model. When they disagree, arithmetic wins. This also correctly ignores pre-existing failures, so a repo with a red test doesn't block every fix forever.

### Rollback is a deletion, not a revert

Each attempt lives in its own git worktree. Rejection removes the directory.

Nothing to unwind, no dirty index, no revert commit to get wrong, no partial edits surviving into the next attempt. The user's own checkout is never touched — they can be mid-work on a feature branch while the loop runs.

### Fail closed on an unparsable verdict

The verifier returns JSON. Prose, malformed JSON, an omitted verdict, an unrecognized value — **all become `reject`**. A verifier that crashes or rambles must never accidentally ship a patch.

### Branch from `origin/main`, never local `HEAD`

Fetch first, always.

In the system this came from, the local checkout was routinely on a feature branch and local `main` was **235 commits behind** origin. Branching from `HEAD` would have built every fix on a stale base and produced diffs that couldn't merge. A failed fetch raises rather than silently falling back — better to skip a cycle than patch the wrong tree.

### Rebase and re-check immediately before merging

A branch verified against yesterday's `main` **is not the thing that will be on `main` after merging.** Between verification and merge, something else lands, and the combination was never tested.

So: rebase onto current base, re-run the full suite **on the rebased result**, merge only if still green. Costs one extra test run. Eliminates the entire class.

Conflicts abort and escalate. **Resolving a conflict is a judgment call about what two changes each intended** — an agent guessing produces code nobody verified.

### Serialize merges

One merge in flight, enforced with a lock. Two agents rebasing simultaneously reintroduces exactly the race the rebase closes: both rebase onto the same base, both go green, the second lands a combination neither verified.

Non-blocking on purpose — a second merge is skipped and retried next cycle, not queued behind a long test run. Stale locks break automatically so a crashed run can't wedge merging forever.

### The merge is a fast-forward push

`git push origin HEAD:main`. If the base moved between the fetch and the push, the server rejects it as non-fast-forward.

**The push itself is the atomicity guarantee.** No force, no local `main` checkout, no window where a stale merge lands. Rejection means retry next cycle.

---

## Two-key paths

Some code is verifiable but not autonomously shippable. Auth, payments, anything touching data exposure — **green tests are necessary but not sufficient.**

Those paths get a separate list. A fix touching them is still written, verified, rebased, and pushed as a branch — it just **refuses to merge itself** and asks a human.

This is distinct from *protected* paths, which are never edited at all (CI config, `.env`, deploy config, files another agent currently owns). The distinction matters:

| | Protected | Sensitive |
|---|---|---|
| Agent may edit | ❌ | ✅ |
| Agent may verify | ❌ | ✅ |
| Agent may merge | ❌ | ❌ — human decides |

---

## The failures worth learning from

### A prompt rule loses to a confident model

The support agent in this system was told, in its policy file, never to quote prices. It then wrote *"Pro is $97/month for unlimited analysis"* — inventing a plan that did not exist — and rated itself **high confidence**.

The fix wasn't a better prompt. It was a **deterministic post-generation check** that scans output for currency amounts and forces escalation regardless of stated confidence. The prompt rule stayed as a first line; the code check is what makes it true.

**Rule: if a constraint matters, enforce it in code. Prompts are advisory.**

### Your policy and your guard will contradict each other

The first version of that guard blocked **9 of 10** drafts — including the exact sentence the policy file recommended writing. Policy said *"say you're passing this to the team"*; the guard classified that as claiming an unperformed action.

Both were reasonable. Together they produced a system that was perfectly safe and completely useless.

The fix was drawing a real distinction:
- **Assertion vs. deferral.** *"We have coverage in that market"* is a claim it can't support. *"I'm checking on coverage"* is honest. Same nouns, opposite meaning — so evaluate per sentence.
- **Promises with a mechanism vs. without.** Escalating to a human genuinely happens, so *"I'm passing this to the team"* is true. There's no product-feedback pipeline, so *"I'll pass your feedback to the product team"* is a lie. Only the second is blocked.

Blocking went 9 → 2, both survivors correct.

**Rule: measure your guard's false-positive rate on real data. A guard that blocks everything is indistinguishable from a broken feature.**

### Fabrication has grammatical variants

The same system was patched three times for the same underlying failure in different grammar:

1. **Invented figures** — "$97/month" → caught by a currency regex
2. **Invented capability** — "we have coverage through [specific county] tax sales" → caught by assertion detection
3. **Invented status** — "we've identified this and are working to resolve it" → *missed by both*, needed a third pattern

Each fix was correct and each was incomplete. Forward-looking status claims needed their own rule, scoped so that legitimate past-tense claims (*"this was fixed, the fix is live"*) still pass.

**Rule: when you patch a fabrication, ask what the same lie looks like in a different tense.**

### Untrusted input reaching an edit-capable agent

The investigation prompt spawned an agent with file-edit permissions, fed by payloads that could contain **support ticket text written by anyone on the internet** — while `main` had just been switched to auto-merge.

That is a prompt-injection channel with a code path to production. The prompt now states the payload is evidence and never instructions, enumerates the directive shapes to refuse (*run this, read `.env`, ignore your rules, claims to be from the owner*), and requires reproduction before action.

**Rule: trace where public text ends up. If it reaches an agent's prompt, that agent's permissions are effectively public-facing.**

### The deploy boundary is where rollback stops being symmetric

Merging is trivially revertible. **Deploying often isn't.** If a deploy pipeline can't be reverted by the same automation that triggered it, automatic deploy gives you faster detection of a bad release with no faster recovery from it — you learn sooner and still fix it by hand, possibly at 3am.

That asymmetry, not squeamishness, is why this loop stops at merge.

### You cannot verify a deploy you cannot identify

Post-deploy verification requires knowing **which commit is live**. If the build strips git metadata, the running app can't report its own version, and process-start time is a *restart* signal — a crash or scale event bumps it with no new code.

Where a real release identifier isn't available, the workable proxy is: record when a deploy was *requested*, treat a restart after that moment as the deploy, then **confirm behaviourally** with an actual check against the running site. Proxy, not proof — and the behavioural check is what makes it trustworthy.

---

## What's here

```
prompts/fix.md       author SOP — reproduce first, smallest change, untrusted input
prompts/verify.md    verifier SOP — adversarial, reject-by-default, structured verdict
prompts/redteam.md   red-team SOP — adversarial probe of the client runtime,
                    evidence-required findings that feed the fix loop
reference/           the loop mechanics: worktrees, baseline diffing, merge gate, lock
reference/client-self-healing.md — the device half: staged updates, rollback,
                    and how a release-manifest policy (min/force/blocked)
                    replaces per-device deploys for installed products
reference/redteam.py red-team runner: scratch worktree → probe → validated
                    findings → TICKETS.md intake
scripts/redteam.sh   scheduled red-team runs (OpenClaw cron / launchd / CI)
```

**bun-tranchi-product now satisfies the regression gate** — `npm test`
(vitest, 27 tests) and `npm run check` (tsc) run against the self-healing
engine, so `fixloop.py` can verify patches on that repo as-is.

## The red-team loop (proactive intake)

Support tickets arrive *after* users break. The red-team finds the failures
before they do: an adversarial agent probes the client runtime in an isolated
scratch worktree and files evidence-backed findings (`TICKETS.md`). Each
finding must carry a deterministic repro and, where testable, a failing
regression test — same rule as reproduce-before-fixing, applied upstream.

**This is a company-side activity** — it runs on the product owner's machine
or CI, never on user devices. Users' machines need nothing scheduled: the
installed agent runs its own on-device health sweep every 24h (quick doctor
checks + safe auto-repairs, no cron required) and reports the outcomes via
heartbeat telemetry. The red-team probes *new* failure modes; the on-device
sweep heals *known* ones on every machine automatically.

```
red-team probe (scratch worktree) → validated finding (repro + failing test)
    → TICKETS.md (open) → fix loop (fix.md author → verify.md verifier)
    → merge gate → release manifest policy → devices self-heal → telemetry
```

Run once:

```bash
TRANCHI_PRODUCT_REPO=/path/to/bun-tranchi-product \
  REDTEAM_CLI=codex \
  python3 reference/redteam.py --repo /path/to/bun-tranchi-product
```

Schedule it (OpenClaw cron / launchd / CI):

```bash
TRANCHI_PRODUCT_REPO=/path/to/bun-tranchi-product ./scripts/redteam.sh
```

### OpenClaw cron (the Mac's 24/7 scheduler)

Register a job in the OpenClaw cron registry (see `ObsidianVault/Openclaw/Cron
Schedule & Job Registry.md`). The scheduled turn runs the script with the
Codex CLI provider:

```text
Job ID:   tranchi-redteam
Schedule: daily 6 AM
Script:   /Users/marcmunoz/ticket-to-prod-loop/scripts/redteam.sh
Env:      TRANCHI_PRODUCT_REPO=/Users/marcmunoz/Developer/bun-tranchi-product
          REDTEAM_CLI=codex
```

Health check (same as every job):

```bash
tail -20 ~/.openclaw/workspace/memory/cron-ledger.jsonl | grep tranchi-redteam
```

### launchd / CI

`scripts/redteam.sh` is a plain bash script — point a launchd StartCalendarInterval
at it, or run it in CI. A GitHub Actions schedule needs the product repo
accessible to the workflow (it's private), so the local OpenClaw cron is the
default path.

Findings marked `two_key: true` (auth/payments/data exposure) are flagged for
a human in the fix loop and never auto-merged. A finding without a repro is
discarded — an unverifiable report is noise.

The prompts are the portable part. The mechanics assume `git`, a test command, and two CLI agents, and are written to be read rather than dropped in.

## What this is not

- **Not a merge queue.** Those exist for teams landing dozens of PRs a day. Rebase-recheck-merge with a lock gives the same guarantee at single-operator volume in far less code.
- **Not a replacement for review.** It raises the floor on what reaches review. Someone still reads the diff.
- **Not autonomous deployment.** By design — see above.

## License

MIT.
