# Invariant Adversarial Review

**Scope:** proactive changes after `092105f`: opportunities, episodes, feedback revision ledger, routing, follow-ups, scoped tool, desktop controls and replay. Reviewed 2026-12-07. The implementer performed this checklist without an independent reviewer; this is not a claim of independent audit.

**Claimed invariants:** one opportunity per unresolved situation; expired, cancelled or superseded intents cannot start a new push; only the current lease owner can publish; event, chat history, budget and candidate state commit together; stronger feedback can replace an inference without removing other events; silent inbox entries never start push transports; explicit persistent opt-outs survive temporary decay.

**Verdict:** CONCERNS. Concrete defects found while developing this change are fixed and covered below. Remaining assumptions are explicit. Passing deterministic cases supports these contracts, not a claim of optimal timing or model quality.

## Broken / Weak Invariants

### Fixed: ended activity was mistaken for present activity

- Attack: an activity callback describes an ended entertainment segment after the user has returned to work; an old reminder is generated for the app they just left.
- Evidence: `main.py` supplies the current segment and input-idle snapshot; `engine.py` refreshes it before deciding and before starting transport. `opportunities.py` withdraws app-specific candidates after leaving the app and rejects a late idle callback after the user returns.
- Missing symmetry: historical observation versus current condition, including after a wait.
- Regressions: leaving-app withdrawal, late idle callback, and context changes during assessment; the generation pass uses fresh context.

### Fixed: elapsed gaps and rest did not define an episode boundary

- Attack: durations separated by hours are added as continuous work, while a sliding duration or new window creates a new reminder for the same work period.
- Evidence: `triggers.py` checks interval continuity, overlap and current unfinished activity. Stable policy scopes and persisted episodes do not depend on title or duration; rest and observation gaps end the prior situation.
- Missing symmetry: new evidence versus genuinely new problem; known continuity versus missing observations.
- Regressions: one-work-episode-one-message, window change and restart, actual rest, current unfinished work, and long unobserved gaps.

### Fixed: inferred timeout could not be superseded safely

- Attack: the user accepts after a timeout; either their response is ignored forever or a naive second settlement adds another threshold effect and leaves the inferred pause intact.
- Evidence: `experience.py` appends observations with revisions. `gate.py` stores per-event effects; a correction only deactivates the superseded revision before applying the new contribution in the same transaction.
- Missing symmetry: explicit decision versus weak inference, single retry versus a stronger new observation, rollback before versus after revocation.
- Regressions: correction keeps another event's rejection and pause, rollback restores the original inference, HTTP retry is idempotent, old revisions cannot overwrite the UI, and unrelated replies lose implicit attribution.

### Fixed: recovery could duplicate work or leave stale follow-ups pending forever

- Attack: one worker loses its lease while awaiting a model and later publishes; a process restarts after event registration and repeats the same external message; an old due task is treated as fresh on every patrol.
- Evidence: claim and final publication use SQLite transactions and lease ownership. A unique candidate-to-event index prevents re-registration. Recovery retains a registered event without replaying uncertain transport. Missed follow-ups expire against original due time.
- Missing symmetry: original versus replacement worker, before versus after durable publication, fresh versus long-missed schedule.
- Regressions: competing workers, lease takeover, old worker denied, registered-event recovery, missed follow-up expiry, explicit task cancellation during generation, and atomic storage failure.

### Fixed: recovered queue entry without a receipt broke the listing API

- Attack: a recovered event was registered but never acquired a desktop delivery; queue serialization looked up a scoped receipt and raised a 500.
- Evidence: `candidate_view` preserves the opportunity while omitting unauthorized feedback controls.
- Regression: real API listing of a recovered uncertain registration succeeds with no feedback identity exposed.

### Fixed: silent inbox entries could take credit for unrelated replies

- Attack: a suggestion is stored without notification; the user says thanks in the proactive conversation for another reason. The stored entry was a pending delivery and could be counted as accepted.
- Evidence: automatic short-reply attribution now requires a pushed event; explicit event controls still work for inbox feedback.
- Regression: the actual engine stores an item, receives a short acknowledgement and leaves its feedback and offsets unchanged.

### Residual: structured evidence references do not prove semantic grounding

- Attack: a model names the valid trigger key but invents an intention or presents a weakly related suggestion.
- Evidence: `OpportunityDecision` validates schema, finite scores, benefit, task and reference keys; `generator.py` instructs grounded proposals. These checks do not prove the natural-language conclusion follows from evidence.
- Required future evidence: human-labeled false alarms, missed help and task usefulness on real user traces, with model/prompt/version fixed. The current helpfulness cutoff is an uncalibrated ranking heuristic.

## Test Theater

- Mechanism tests use the actual engine, SQLite, API routes and dispatcher with explicit synthetic sensors and model outputs. Assertions inspect messages sent, model calls, records and rollback, not success log strings.
- The component, feedback and opportunity JSONL suites are synthetic frozen timelines. A positive due-follow-up case must publish when allowed, so never sending cannot pass all cases.
- Browser checks run real React against an isolated FastAPI and SQLite backend. The preview does not run collectors or a paid model. Production-build inspection checks three widths, errors and overflow; it does not test native Tauri input, real IM delivery or microphone capture.

## Attack Lenses and Symmetry

| Lens | Evidence and boundary |
|---|---|
| A Trust boundaries | Per-channel/recipient feedback; per-chat follow-up tool context; background and external tool mutations denied; a deterministic current-request filter rejects merely mentioning a plan. Local REST still assumes a trusted single-user desktop. |
| B Timing and effects | Fresh snapshots, typing and sustained input vetoes; context revision before generation and transport; explicit cancellation in generation; existing transport requests cannot be recalled. |
| C Lifecycle | Candidate expiry, bounded attempts and hourly budget; leases and process recovery; durable opt-outs with restore; cancellation of a pending task prevents later re-creation. |
| D Dependency semantics | Borrowed task-proposal and retain/defer ideas are documented; no claim of reproducing ProactiveAgent training, a learned reward model, semantic thought retrieval, ProAct idle search or PRIME memory evolution. |
| E Capability honesty | Inbox writes never call push/audio paths, even with upgrades enabled; text is default and upgrades are separate settings; soft follow-ups are explicitly different from exact-time cron. |
| F Testing validity | Positive delivery and negative timing cases; malformed model decisions; unrelated text; durable event/feedback state; UI stale-revision test. Parameter optimality and real model quality remain unverified. |

Empty/non-empty, pre/post-side-effect, create/cancel/expire/recover, declared/enforced, local/external paths and trusted request/model proposal were checked. Explicit unknowns are retained rather than hidden behind one passing case.

## Residuals Accepted Only if Explicit

- A snapshot, visible receipt or low-idle sample is a proxy. There is no automatic meeting detector or proof of reading, engagement, execution or emotion.
- Old pre-ledger feedback cannot be safely inverted and is not arbitrarily corrected. New explicit decisions are idempotent; only bounded weak inference/expiry corrections are supported.
- Episode identity is deterministic by trigger, app or task; it is not arbitrary semantic topic clustering. A long observation gap allows a new work episode because continuity cannot be established.
- Model selection of a valid evidence key does not establish truth. Source quality, helpfulness and optimal waits require real data.
- A committed desktop entry may exist when its transport subsequently becomes unavailable or policy changes before broadcast. It is not retried as an external push; exactly-once delivery is not promised.
- Native Tauri, WeChat, microphone and Tencent remain outside this round's integration checks. Existing production bundles still exceed 500 kB in places.

## Required Before Final Reply

- [x] 98 targeted backend tests pass on the final source.
- [x] 12 component, 8 feedback and 10 opportunity cases pass with frozen snapshots.
- [x] TypeScript and production build pass; real API browser workflow and production inspector evidence are saved. The production inspector reports no findings at 1440/768/390 widths.
- [x] Documentation separates implemented mechanisms from calibration and integration work.
- Publication verification is performed after committing and is reported in the final reply; it is not inferred from a local commit alone.
