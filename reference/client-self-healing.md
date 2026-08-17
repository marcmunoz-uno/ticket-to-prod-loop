# Client-side self-healing — the device half of the loop

This loop stops at merge because *deploying isn't always reversible*. That
asymmetry disappears when the "deploy" target is a fleet of user devices that
can roll themselves back. This reference documents how a client product
(specifically `bun-tranchi-product`, the local AI agent users install on their
own machines) plugs into the same loop.

## The two halves

| | Server-side (this repo's loop) | Client-side (bun-tranchi-product) |
|---|---|---|
| Symptom source | support ticket / logs | support ticket / heartbeat telemetry |
| Fix | author → independent verifier → merge gate | staged release: checksum → probe → swap → verify |
| Deploy | human pulls + redeploys | devices self-update from the release manifest |
| Safety net | rebase-recheck, serialized merges | `package-prev` + crash-loop rollback |
| Kill switch | revert commit | `blocked` version in the manifest |
| Verify | behavioural check against the running site | post-update version probe + doctor + crash markers |

## The connection point: the release manifest as control plane

`bun-tranchi-product` polls a release manifest (tranchi-downloads.vercel.app /
dl.tranchi.ai) that carries more than an artifact:

```json
{ "version": "0.7.4", "tarball": "https://…/tranchi-0.7.4.tar.gz", "sha256": "<hex>",
  "minSupported": "0.7.2", "forceMin": "0.7.3",
  "blocked": ["0.7.0"], "blockedReason": "…" }
```

- A fix merged through this loop ships as a new version **plus** a policy:
  `forceMin` for "update everyone now", `blocked` for "never run that build".
- Devices apply required updates on next start; optional updates apply when the
  user has auto-update on (the default).
- A device that can't even start the new build records a crash marker; after
  three crashes in a window, the next start rolls back to the previous version
  and reinstalls it. The fleet cannot be wedged on a bad release.

## Fleet telemetry closes the loop

Every heartbeat carries a `heal` payload: crash count, last loop error, backoff
seconds, uptime. That turns "nobody told us it broke" into a detect→ticket→fix
flow:

1. Heartbeat gaps or climbing crash counts (or a user ticket) raise an anomaly.
2. The fix loop runs: reproduce → author → independent verifier → merge gate.
3. `release.sh` publishes the artifact and the policy that protects the fleet.
4. Devices self-heal and report back; the behavioural check is the device's own
   `doctor` + version probe plus resumed healthy heartbeats.

## Guard rails that carried over

- **Prompts are advisory; code is the guard.** The client enforces policy in
  code: checksums, version probes before activation, crash markers, rollback.
- **Fail closed.** A probe that doesn't report the expected version refuses to
  activate. An unparsable manifest is treated as "no update".
- **Rollback is total.** Each update keeps `package-prev`; crash-loop rollback
  restores it and re-points the global entry. No partial states survive.
- **Never delete user data.** Corrupt state files are quarantined (moved aside),
  config is restored from a last-known-good backup that keeps the agent key.

See `bun-tranchi-product/docs/SELF-HEALING.md` for the client-side design.
