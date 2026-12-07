# Recover an unsent plan after Guard feedback changes

The requested playground fix was invoked under the repository's
[authorization-by-use contract](../integration-harness/COMPLETION-CHECKLIST.md#authorization-granted-by-using-this-harness).
The user reported the hosted Dream task `pick orange block & place it on grey plate`
ending with `Robot pose changed after installed trajectory decision; packet refused`.

The native journal recorded `post_decision_pose_drift`, cursor 509, joint delta
0.26228326625351883 degrees, gripper delta 0, `dispatched=false`, and
`executed_waypoints=0`. This is a stale plan before submission, not a model
refusal or an ambiguous movement outcome. The 0.25 degree check correctly
prevented sending it. The early planning check already supported safe recovery,
but the later check after Guard unconditionally ended the run.

Both checks now use the same bounded recovery path. The provider must confirm
discarding the exact unused packet, reset its prediction context, and capture
new input. The controller replans at the same command cursor and requires a new
Guard decision. The two recovery attempts are shared across both checks.

Stop, deadline, provider/session/lease/robot identity, receipt provenance,
settled feedback, timestamps, canonical packet validation, and all motion bounds
remain required. Guard rejection and unknown transport outcomes are terminal.
The existing first-Home exclusion remains in force. No timed-out motion is
replayed. Recovery does not certify universal manipulation success.

## Verification

The [sanitized production fixture](../tests/fixtures/post-guard-pose-drift.json)
retains both measured poses and the final Dream prediction. Its regression uses
the actual adapter, limiter, controller and serializer with an inert transport;
only the source clock is rebased to the test clock.

- [x] Reproduce the exact production delta after Guard with the actual Dream
  adapter, controller and canonical packet validator, using inert SDK/cameras
  and a transport spy. The new regression fails on the previous controller.
- [x] Fresh planning and a second Guard decision are required before one send.
  Both arms and gripper drift are covered.
- [x] Persistent drift and mixed early/late drift exhaust the shared cap with
  zero sends. New Guard rejection does not inherit the previous allow.
- [x] Stop and source replacement during reset prevent another prediction.
  Unsafe/malformed/foreign feedback and ambiguous transport remain terminal.
- [x] Existing hosted API-key tests cover normal queue admission, visitor
  isolation, key replacement/reuse/forgetting and redaction.
- [x] Full local suites: 2,275 Python tests plus 373 subtests passed, 100 optional
  tests skipped; 471 Node tests passed. The added production-packet regression
  also passes separately.
- [ ] Required CI green.
- [ ] Deploy the merged source, verify source hashes, retained evidence and
  ready model runtime on `https://playground.clawmetry.com`.
- [ ] Normal-UI physical verification; retain task, actual outcome and replay.

Run the required suites from the repository root:

```sh
PYTHONPATH=codex-runner/src:codex-runner python -m pytest codex-runner/tests -q
node --test codex-runner/tests/*.cjs
```

## OpenAI access on the hosted playground

The selected OpenAI model already accepts a visitor-owned OpenAI API key through
the normal HTTPS `/api/run` path. Keys remain scoped to that visitor. The UI now
explains the hosted key path beside the input and links to the existing local
subscription instructions. No live paid OpenAI call was made without a supplied
visitor key.

Checked the official docs on 2026-12-07:

- [Codex app-server authentication](https://learn.chatgpt.com/docs/app-server#authentication)
  explicitly excludes commercial or hosted services from the local app-server
  authentication flow.
- [Sign in with ChatGPT for websites](https://developers.openai.com/siwc/website)
  requires an issued OAuth client and exact registered callbacks, and is
  currently available to selected partners in a limited trial.
- [Open-source registration](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
  uses a loopback callback. Its
  [self-hosted VM procedure](https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms)
  is a different deployment model from this public multi-visitor service.

Hosted ChatGPT subscription sign-in is not enabled without the required partner
registration. The existing `./run-codex.sh` launcher uses the user's own browser
login for local subscription runs. No Codex credential cache is copied to the
public host, and no shared owner subscription is exposed to visitors.
