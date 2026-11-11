# Atlas optimizer experiment ledger

This ledger prevents rejected, neutral, and inconclusive optimizer ideas from
being rediscovered and retested without new evidence. Consult it before
implementing any optimizer behavior change.

The ledger is deliberately separate from the revision registry. A revision can
remain executable for historical reproducibility even when its experiment is
not approved for promotion.

## Decision meanings

- **Accepted checkpoint**: approved behavior that later experiments may use as
  a control.
- **Exclude**: tested and not worthwhile under the recorded evidence. Do not
  retry without satisfying the entry's revisit condition.
- **Inconclusive**: the experiment did not isolate causality. It may be revisited
  only with a design that removes the recorded ambiguity.

For every new experiment, record the stable control, candidate revision, scoring
revision, source/configuration digest, seeds, work or runtime limit, Fresh Fill
and continuation evidence when applicable, component scores, efficiency, and
the final decision.

## Current accepted lineage

The current accepted lineage is:

1. `v2.availability.1`
2. `v2.multistart-freshfill.1`
3. `v2.multistart-circadian-reconstruction.1`
4. `v2.multistart-circadian-weekend-spread.1`
5. `v2.multistart-circadian-weekend-spread-zero-stop.1`
6. `v2.multistart-circadian-weekend-spread-dynamic-portfolio.1`

Scoring changes are not part of this lineage. The comparison scoring revision
for the experiments below is `score.2026-10-17.1` unless stated otherwise.

## Quick rejection index

| ID | Experiment | Decision | Primary reason |
| --- | --- | --- | --- |
| EXP-001 | Temporal plateau escalation and ranked targeting | Exclude | Repeatable post-plateau quality regression under equal work |
| EXP-002 | Combined circadian plus Balanced Weekend Exchange | Exclude | Worse Fresh Fill and continuation results than the accepted checkpoint |
| EXP-003 | Interleaved focused temporal reconstruction | Exclude | Same-seed Fresh Fill regression on both controls |
| EXP-004 | Terminal-only temporal reconstruction | Exclude | Feature produced no attributable accepted reduction |
| EXP-005 | Expand Fresh Fill constructor race from 6 to 12 | Exclude | Repeatedly selected starts with worse 120-minute outcomes |
| EXP-006 | Component-aware constructor challenger selection | Exclude | Pilot challengers did not reliably beat the six-candidate incumbent |
| EXP-007 | Always-on coordinated/coupled shift repair | Exclude | One material regression and no repeatable pairwise benefit |
| EXP-008 | Coupled shift repair as fallback only | Exclude | Failed to preserve accepted same-seed Fresh Fill performance |
| EXP-009 | Reuse authoritative validation results | Exclude | Same-seed quality and efficiency benefit did not repeat |
| EXP-010 | Aggregate-dominant structural targeting | Exclude | Controlled plateau pilot did not establish repeatable improvement |
| EXP-011 | Spread-guided diversification | Exclude | Mixed same-seed results; no generalizable quality advantage |
| EXP-012 | Cache selected-physician fallback scoring context | Exclude | Micro-optimization did not improve complete production-path efficiency |
| EXP-013 | Deterministic structural CP-SAT search | Exclude | Reproducibility suppressed useful structural diversification |
| EXP-014 | Explicit lexicographic structural diversification | Exclude | Added objective cost without changing effective diversification |
| EXP-015 | Compatible improving-swap batches | Exclude | 33–50% slower with no repeatable endpoint benefit |

## Detailed records

### EXP-001: Temporal plateau escalation and ranked targeting

- **Purpose:** escape post-plateau local optima by escalating temporal repairs
  and then ranking temporal targets.
- **Candidate boundary:** `v2.temporal-escalation.1`, followed by
  `v2.temporal-targeting.1`.
- **Control:** `v2.weekend-exchange.1` / `v2.temporal.1`, depending on the
  boundary comparison.
- **Evidence:** rollback-only equal-work comparisons from common saved sources.
  On Run 201, 500 neighborhoods with the same seed produced 920,200 for
  Temporal, 995,200 for Weekend Exchange, and 1,075,200 for Targeting. On Run
  203, Weekend Exchange reached 832,100 while Temporal Escalation reached
  896,100. All retained zero hard penalties and comparable work.
- **Decision:** **Exclude.** The first repeatably regressive boundary was the
  Temporal Plateau Escalation behavior; ranked targeting did not recover it.
- **Revisit only if:** the escalation activation and acceptance mechanism is
  redesigned and proves an improvement on at least two different sources under
  equal work before any full Fresh Fill runs.

### EXP-002: Combined circadian plus Balanced Weekend Exchange

- **Purpose:** add Balanced Weekend Exchange to the accepted multistart and
  circadian-reconstruction search.
- **Candidate:** `v2.multistart-circadian-weekend-exchange.1`.
- **Control:** `v2.multistart-circadian-reconstruction.1`.
- **Evidence:** candidate Fresh Fill Runs 237-238 finished at 873,100 and
  1,077,100. Accepted controls Runs 233-234 finished at 755,100 and 757,200.
  Candidate continuations Runs 239-240 improved the same parent schedules only
  to 743,200 and 691,100, compared with accepted continuation Runs 236 and 235
  at 639,200 and 601,100.
- **Decision:** **Exclude.** Both Fresh Fill and mature-schedule behavior were
  materially weaker.
- **Revisit only if:** a new implementation is isolated from the accepted main
  search and first wins an equal-work plateau comparison on multiple sources.

### EXP-003: Interleaved focused temporal reconstruction

- **Purpose:** focus temporal reconstruction on the currently dominant temporal
  violation family during the main search.
- **Candidate:** `v2.multistart-circadian-focused-reconstruction.1`.
- **Control:** `v2.multistart-circadian-reconstruction.1`.
- **Evidence:** same-seed candidate Runs 241-242 finished at 1,106,100 and
  819,100. Same-seed controls Runs 233-234 finished at 755,100 and 757,200.
  Initial schedules matched their corresponding controls.
- **Decision:** **Exclude.** Interleaving the focused repair displaced more
  productive main-search work and regressed both seeds.
- **Revisit only if:** the repair can run without changing the accepted search
  trajectory before a bounded, separately measured activation point.

### EXP-004: Terminal-only temporal reconstruction

- **Purpose:** preserve the accepted main search and apply temporal repair only
  in a terminal window.
- **Candidate:** `v2.multistart-circadian-terminal-reconstruction.1`.
- **Control:** `v2.multistart-circadian-reconstruction.1`.
- **Evidence:** same-seed Runs 243-244 finished at 738,000 and 735,200 versus
  controls 233-234 at 755,100 and 757,200. Telemetry showed no attributable
  accepted penalty reduction from the terminal feature; the final differences
  were ordinary search-path variation rather than demonstrated feature value.
- **Decision:** **Exclude.** A feature that did not activate successfully or
  contribute an accepted reduction adds complexity without evidence of benefit.
- **Revisit only if:** a rollback-only diagnostic demonstrates accepted,
  authoritative reductions on more than one mature source before full runs.

### EXP-005: Expand the Fresh Fill constructor race from 6 to 12

- **Purpose:** improve the starting schedule by evaluating twice as many
  deterministic constructors.
- **Candidate:** `v2.multistart12-circadian-reconstruction.1`.
- **Control:** the accepted six-candidate multistart constructor.
- **Evidence:** for seed 5295643857808957442, expanded Runs 245 and 247 finished
  at 926,100 and 997,100 versus six-candidate Runs 233 and 243 at 755,100 and
  738,000. For seed 6850662364164158955, expanded Runs 246 and 248 finished at
  795,100 and 919,000 versus Runs 234 and 244 at 757,200 and 735,200. Repeated
  expanded runs selected the same initial candidate but did not recover the
  outcome gap.
- **Decision:** **Exclude.** More constructors are not harmful by definition,
  but selecting the lowest initial total from 12 was a poor predictor of the
  best 120-minute endpoint and added about 50 seconds of setup.
- **Revisit only if:** candidate selection uses a prospectively validated
  predictor of post-search quality rather than initial total alone.

### EXP-006: Component-aware constructor challenger selection

- **Purpose:** select a constructor using the composition and persistence of
  penalty families instead of only the lowest initial total.
- **Candidate:** rollback-only candidate-selection pilots, including the
  candidate-7 and candidate-10 component-aware challengers.
- **Control:** the incumbent selected from the first six constructors.
- **Evidence:** 60-transition screening and 700-transition challenger pilots
  did not reliably identify a challenger that beat the six-candidate incumbent
  across both established seeds. Penalty-component persistence was informative
  diagnostically but was not a reliable selection rule.
- **Decision:** **Exclude.** Do not implement the pilot heuristic.
- **Revisit only if:** a predictor is trained or derived from a broader set of
  schedule blocks and validated out-of-sample before it controls selection.

### EXP-007: Always-on coordinated/coupled shift repair

- **Purpose:** solve interacting penalty families through coordinated
  multi-assignment repair rather than independent moves.
- **Candidate:** the first
  `v2.multistart-circadian-weekend-spread-coupled.1` placement.
- **Control:** `v2.multistart-circadian-weekend-spread.1`.
- **Evidence:** same-seed candidate Runs 255-256 finished at 838,300 and 632,100
  versus accepted Runs 249-250 at 650,300 and 639,100. The first seed regressed
  by 188,000 and the second improved by only 7,000.
- **Decision:** **Exclude.** The benefit did not repeat and the regression was
  material.
- **Revisit only if:** coordinated repair is proven first in rollback-only
  equal-work tests and cannot displace the accepted structural repair path.

### EXP-008: Coupled shift repair as fallback only

- **Purpose:** preserve the normal structural repair first and invoke the
  coordinated repair only after an unaccepted normal repair.
- **Candidate:** fallback-only placement under the coupled revision.
- **Control:** `v2.multistart-circadian-weekend-spread.1`.
- **Evidence:** same-seed Runs 257-258 finished at 844,300 and 692,200 versus
  accepted Runs 249-250 at 650,300 and 639,100.
- **Decision:** **Exclude.** Fallback placement still failed to preserve the
  accepted Fresh Fill trajectory on either seed.
- **Revisit only if:** the fallback is observational only until it demonstrates
  an authoritative improvement, without consuming or changing the main search.

### EXP-009: Reuse authoritative validation results

- **Purpose:** remove duplicate authoritative reporting/validation work without
  changing scoring.
- **Candidate:**
  `v2.multistart-circadian-weekend-spread-validation-reuse.1`.
- **Control:** `v2.multistart-circadian-weekend-spread.1`.
- **Evidence:** same-seed candidate Runs 259-260 finished at 712,000 and 857,200;
  controls Runs 261-262 finished at 802,000 and 716,300. One seed improved and
  one materially regressed. Controlled telemetry did not establish a repeatable
  end-to-end throughput or quality benefit.
- **Decision:** **Exclude.** Local duplicate-work reduction did not translate
  into reliable complete-run value.
- **Revisit only if:** exact path parity is maintained and end-to-end savings
  repeat across multiple same-seed sources.

### EXP-010: Aggregate-dominant structural targeting

- **Purpose:** choose structural repair targets from the largest aggregate
  remaining penalty family.
- **Candidate:** rollback-only dominant-focus pilot.
- **Control:** accepted weekend-spread checkpoint.
- **Evidence:** equal-work plateau diagnostics did not establish a repeatable
  improvement. Activation was either absent or failed to improve the controlled
  endpoint sufficiently to justify full Fresh Fill testing.
- **Decision:** **Exclude.** The targeting rule was too dependent on the current
  block's penalty composition.
- **Revisit only if:** the rule is based on normalized opportunity and expected
  reduction rather than raw aggregate penalty, and wins on dissimilar blocks.

### EXP-011: Spread-guided diversification

- **Purpose:** permit bounded score-neutral or temporarily worse diversification
  moves that improve weekend-spread priority and may unlock later reductions.
- **Candidate:**
  `v2.multistart-circadian-weekend-spread-guided-diversification.1`.
- **Control:** `v2.multistart-circadian-weekend-spread.1`.
- **Evidence:** same-seed candidate Runs 265-266 finished at 661,300 and 608,100
  versus accepted Runs 249-250 at 650,300 and 639,100. One seed regressed by
  11,000 and one improved by 31,000. The result was mixed and the policy was
  narrowly tied to the tested block's weekend composition.
- **Decision:** **Exclude.** No repeatable, generalizable advantage was shown.
- **Revisit only if:** the diversification objective is schedule-agnostic and
  repeats on multiple organizations or constraint profiles.

### EXP-012: Cache selected-physician fallback scoring context

- **Purpose:** avoid rebuilding invariant instance lookup, total night/weekend
  counts, and repeated current-state selected-physician scores for exact
  fallback candidates.
- **Candidate:**
  `v2.multistart-circadian-weekend-spread-fallback-score-context.1`.
- **Control:**
  `v2.multistart-circadian-weekend-spread-dynamic-portfolio.1`.
- **Correctness evidence:** all 671 scheduling tests passed. Deterministic
  samples preserved exact scores, evaluations, accepted transitions,
  fingerprints, and operation-chain digests. The targeted scoring function was
  about 22% faster in direct profiling.
- **Production-path evidence:** two order-balanced 60-transition Run 249 pairs
  showed the candidate about 2.6% faster with identical 650,300 endpoints and
  chains. Two Run 250 pairs followed nondeterministic structural paths; their
  candidate mean was about 4.1% slower. Across all four mature production-path
  comparisons, the candidate was approximately 0.5% slower overall. The Fresh
  Fill opening smoke was also slower and produced no score difference. Run 250
  controls produced both 639,100 and 625,100, while both candidates produced
  639,100; structural nondeterminism prevents causal attribution but supplies no
  candidate quality benefit.
- **Decision:** **Exclude.** The local micro-optimization did not produce a
  repeatable end-to-end efficiency or penalty improvement.
- **Revisit only if:** profiling on a future architecture again shows this
  fallback scorer is a dominant cost and an end-to-end, order-balanced test
  demonstrates at least a 3% complete-run gain without quality regression.

### EXP-013: Deterministic structural CP-SAT search

- **Purpose:** make same-source, same-seed optimizer replays reproducible after
  structural reconstruction activates.
- **Candidate:**
  `v2.multistart-circadian-weekend-spread-deterministic.1`, tested first with
  one CP-SAT worker and then with OR-Tools deterministic interleaved parallel
  search using eight workers.
- **Control:**
  `v2.multistart-circadian-weekend-spread-dynamic-portfolio.1`.
- **Causal evidence:** two rollback-only 40-transition controls from Run 250
  reached the identical structural input fingerprint
  `3e93fec3d3aaecd1347157eb5ee43d21`, selected the same night-family violation,
  and used the same random seed, but the eight-worker, wall-clock-bounded
  CP-SAT solve returned different feasible patches with assignment distances
  23 and 24. This explains the previously observed same-seed operation-chain
  and endpoint divergence: parallel workers race to different feasible
  solutions before the time limit.
- **Candidate evidence:** one-worker search was reproducible but returned the
  unchanged schedule within the existing budget. Two eight-worker deterministic
  interleaved replays were exactly reproducible (identical chain digest
  `f16cd44042ab1b68518bef5f56f52f91eb886e2bdfa28ea268788d5f23030d82`,
  evaluations, and 639,100 endpoint), but both again returned assignment
  distance 0. Increasing the structural allowance from 8 to 20 seconds still
  returned the same no-op and endpoint while increasing elapsed work.
- **Decision:** **Exclude.** Determinism was achieved only by suppressing the
  useful structural diversification produced by the accepted solver. It did
  not improve score or efficiency and therefore fails the inclusion gate.
- **Revisit only if:** a future OR-Tools version or a deterministic
  solution-selection layer can preserve multiple-worker structural patch
  quality within the current budget, demonstrated by exact replay parity and
  no fixed-work score or throughput regression on multiple schedule types.

### EXP-014: Explicit lexicographic structural diversification

- **Purpose:** encode structural diversification directly by preserving the
  modeled scheduling penalty as the primary CP-SAT objective and maximizing
  assignment distance only among equal-primary solutions, instead of relying
  on small random signed tie weights and parallel-worker timing.
- **Candidate:**
  `v2.multistart-circadian-weekend-spread-lexdiv.1`.
- **Control:**
  `v2.multistart-circadian-weekend-spread-dynamic-portfolio.1`.
- **Correctness evidence:** focused tests proved that the candidate selects the
  maximum bounded reassignment on an equal-score two-user neighborhood while
  preserving the official score, and that the candidate revision inherits the
  accepted checkpoint features.
- **Production-path evidence:** rollback-only, same-source, same-seed,
  60-transition comparisons were run from mature Lowcountry Runs 249 and 250.
  Every candidate and control completed 111,953,056 evaluations, accepted 58
  transitions, retained zero hard penalties, and ended at its unchanged source
  score (650,300 for Run 249 and 639,100 for Run 250). Both controls already
  produced the maximum allowed 24-assignment, score-neutral structural patch,
  so the candidate did not increase effective diversification. Candidate wall
  time totaled 470.24 seconds versus 458.87 seconds for controls, approximately
  2.5% slower, with no penalty or time-to-penalty benefit.
- **Decision:** **Exclude.** The accepted parallel solver already supplies the
  maximum bounded structural distance on both tested sources. Formalizing that
  distance added objective complexity without changing useful work or final
  score and modestly worsened efficiency. Longer runs would compare stochastic
  downstream paths rather than validate the proposed mechanism.
- **Revisit only if:** a future structural solver fails to produce adequate
  assignment distance, or a secondary objective targets a prospectively
  validated measure of escape quality rather than raw reassignment count.

### EXP-015: Compatible improving-swap batches

- **Purpose:** amortize preparation and authoritative transition-validation
  cost by committing up to four pair swaps from one vectorized neighborhood.
  Candidate swaps could not share a shift instance or physician, and the
  accepted control path remained available as a fallback.
- **Candidate:** temporary, revision-gated
  `v2.multistart-circadian-weekend-spread-batched-transitions.1`.
- **Control:**
  `v2.multistart-circadian-weekend-spread-dynamic-portfolio.1`.
- **Correctness evidence:** 83 focused optimizer-v2 tests passed. Periodic
  authoritative checkpoints found no compiled-delta divergence or hard-invalid
  batch. The first implementation authoritatively rescored every combined
  state; the refined implementation used additive compiled deltas for
  physician- and shift-disjoint swaps and retained the existing authoritative
  checkpoint interval.
- **Production-path evidence:** two order-balanced, rollback-only
  40-neighborhood comparisons used mature Lowcountry Run 249 and seed
  `2336194379415779356`. In the first comparison, control finished in 180.77
  seconds at 650,300; the full-rescore candidate finished in 271.91 seconds at
  648,300, approximately 50% slower for a non-repeatable 2,000 endpoint
  difference. In the refined comparison, candidate finished in 246.25 seconds
  at 650,300 while control finished in 184.96 seconds at 650,300, approximately
  33% slower with no score benefit. The refined candidate accepted six batches
  containing 18 swaps, but caused five restarts versus three for control and
  spent 130.96 seconds in authoritative validation versus 82.88 seconds. The
  first pair showed the same mechanism: six versus three restarts and 148.36
  versus 78.33 validation seconds. Batch reductions were subsequently lost
  through the altered diversification/restart trajectory.
- **Decision:** **Exclude.** Combining locally compatible improving moves did
  not amortize complete production-path cost. It changed the search trajectory,
  increased validation and structural-restart work, and produced no repeatable
  time-to-penalty or endpoint improvement. The causal gate failed, so testing
  another source or running full Fresh Fills would only spend more time.
- **Revisit only if:** a future engine can apply multiple moves while preserving
  controller/restart semantics and demonstrates at least a 10% end-to-end
  time-to-matched-score improvement, with checkpoint parity and no penalty
  regression, in a bounded pilot before any full run.

### EXP-016: Preserve monthly and weekly workload rules with Block Hours

- **Purpose:** correct the Block Hours composition defect that replaced every
  workload rule sharing the same units, causing valid `MONTH` and `WEEK`
  Contract rules to disappear whenever a block-specific range existed.
- **Rollback:** Git tag
  `rollback-pre-monthly-workload-fix-20261110-7fc4aad`; prior scoring revision
  `score.2026-10-17.1`.
- **Candidate scoring revision:** `score.2026-11-10.1` on the existing accepted
  optimizer engine.
- **Production evidence:** completed Lowcountry Run 115 stored a zero workload
  score while schedules included monthly distributions such as 179/83/176.5
  hours against a 120-150 monthly Contract range and 50/105/75 hours against a
  60-70 monthly Contract range. Inspection proved that Block Hours had removed
  the monthly rules before authoritative scoring.
- **Correctness evidence:** focused regression coverage proves that Block Hours
  replaces only the matching `SCHEDULE_BLOCK` hours or shifts rule while
  preserving `MONTH` and `WEEK` rules, their limits, penalties, and spread
  settings. Existing block targets and ranges remain unchanged.
- **Decision:** **Include as a correctness fix.** This restores explicitly
  configured Contract semantics rather than adding a new optimization
  preference. Historical Runs retain their original scoring provenance and are
  not rewritten; new Runs use the corrected scoring revision.

## Required update rule

Every optimizer experiment must update this ledger before its branch or
worktree is discarded, promoted, or merged. Rejected code does not need to stay
in the revision registry, but its revision name, evidence, and revisit condition
must remain here.
