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

## Local V3 final-save recovery (December 3, 2026)

The opt-in V3 trial advanced from `v3.local-adaptive.1` to
`v3.local-adaptive.2` for final-save recovery. Both used scorer
`score.2026-11-16.1`. On a matched replay of six May–July finalists,
revision 1 lost the 2,664,300 winner when PostgreSQL aborted its final save.
The retry candidate retained that checkpoint and reopened the exact 2,664,300
schedule. The other five finalists had scores of 2,702,300 or higher.

For the installed revision, the local Build workspace launched six Standard
continuation lanes from block 159, Run 5 (record 2173, score 2,073,100), with
a five-minute limit. The configuration digest was
`11eda3bec894f5b30fe0bd7ae355db5fe46c9d3d2bf28fd22e5987704a4d7656`.
The Build-generated seeds in lane order were 202938138308428012,
8050808912838783959, 882639163149561634, 5536837763212600204,
8567416911116871268, and 8151199020782448532.

A bounded database lock challenged the lowest-scoring lane at its final save.
Three lanes, including the winner, retained their checkpoints for a save retry.
All six completed. Lane 4 reached 2,063,100 at 296.74 seconds. All five
other lanes finished at 2,073,100. Build promoted lane 4 as Run 6 (record
2182) after 335.67 seconds elapsed. Its reopened assignments matched the
pre-save fingerprint
`3dc5e457d57a850d34f5e9c2060512dd50f2ca50c2eb04911869856a93d910cc`.
Independent scoring reproduced every component. The shift-rule penalty fell
by 10,000. All 2,208 positions were filled, all 302 source locks matched,
and all 593 High and 563 Fixed requests were granted. Source assignments
and scoring inputs matched their pre-launch digests.

**Decision.** Retain the lane-save fix in local V3. During the same test a
separate deadlock in group finalization terminated one worker. Docker
restarted it, and the group completed successfully. Reliable recovery when
the last worker is promoting the winner remains an open release gate.
V2 remains the default.

## Local V3 winner recovery (December 3, 2026)

A real PostgreSQL deadlock on the last worker previously left six completed
May–July lanes, no control rows and no public winner. The control promoted
lane 4 at 2,664,300. Local V3 now treats that unfinished group as recoverable
work. A worker claims the group under a database lock and uses the existing
winner-selection transaction. The change is in worker orchestration. The
search revision remains `v3.local-adaptive.2`.

For the full restart test, the six original May–July finalists were replayed
on a disposable database. The supervisor and all six worker processes were
killed after all six lane saves committed. With every worker stopped, the
queue was empty, the group was running and the winner count was zero.
The initial integration exposed a missing single-row limit in the recovery
query. After correction, the complete shutdown and startup test was repeated
on the final code. The newly started supervisor launched a worker from the
empty queue. It promoted lane 4 in 22.7 seconds. The database recorded one
winner and one group completion. Build reproduced 2,664,300 and the
original fingerprint for all 2,208 assignments. All 302 locks matched, and
all 593 High and 563 Fixed requests were granted.

In the ordinary local Build workspace, the first five-minute continuation
from Run 6 produced Run 7 at 2,059,100. After the final code was loaded
in all six worker containers, a five-minute Standard continuation from
Run 7 produced Run 8 (record 2191). Lanes 1 and 5 tied at 2,057,100.
Lanes 2, 3, 4 and 6 finished at 2,059,100. Lanes 5 and 6 retried their
checkpoint saves. The existing lower-lane-number tie-break selected lane 1.
The database audit counted six lane saves, one winner promotion and one
group completion. Reopening Run 8 reproduced every score component and
the winning assignments, including all 302 source locks, all 593 High
requests and all 563 Fixed requests.

**Decision.** The local V3 winner-recovery gate passed. Fourteen focused
regression tests passed, including a transaction abort during the final group
update, retry from an empty queue, opt-in isolation and worker supervision.
V2 remains the default.

## Decision on replacing V2 with local V3 (December 3, 2026)

Retain V2 as the default. Keep `v3.local-adaptive.2` available for
continuations from complete saved Runs. The matched 50-minute continuation
from February–April Run 179 returned 1,644,100 for V2 and 1,560,200 for the
challenger. On simulated May–July, both engines started at 2,710,300.
The challenger beat V2's eventual 2,496,500 after 23 minutes 41 seconds
and finished at 2,312,300. Both May–July winners honored 593 High and 563
Fixed requests and preserved 302 locks.

Five Build launch cases were exercised against disposable copies of blocks
151 and 159. On each block V2 queued six lanes for all five cases. Local V3
queued six only for a continuation from a complete saved Run. Fresh Fill
was refused on the original block inputs. Original Published Schedule, one
locked-open shift and one removed shift were tested using simulated source
variants and were also refused. Each launch was rolled back after its
response and queue entries were verified. The long-running challenger
Fresh Fill benchmarks used an experimental harness.

In the resolved overnight-conflict fixture the two legal schedules scored
0 and 4,000. Installed V3 saved the optimum, but two of six lanes failed
when the repair objective reduced to a numeric constant. With the correction
loaded only in disposable workers, all six reached 0 on the same seeds.
In a second three-shift case, a locked overnight shift made one Medium
request impossible, while the High and Fixed requests could both be granted.
Preflight found no High or Fixed conflict. Exhaustive scoring gave 4,000
and 8,000 for the only two legal schedules. All six installed V2 lanes and
all six installed V3 lanes reached 4,000 and each group saved one winner.

Reconsider complete replacement when the installed release handles constant
repair objectives and runs the four missing Build workflows end to end,
preserving source restrictions and reproducing the saved winners' scores.

## Local V3 Build reliability and matched performance (December 3–4, 2026)

Revision `v3.local-adaptive.3` corrected a repair whose objective contained
only a numeric penalty. With the original six seeds in the resolved overnight
conflict, all six workers found the known optimum of zero. The single winner
reopened with the correct requests and lock. Two lanes had failed before the fix.

Six-worker Build on disposable copies of the two blocks exercised Fresh Fill,
complete continuation, an original publication snapshot, a locked-open shift,
a removed shift, and an ordinary vacancy. Publication snapshots and vacancy
variants were constructed in the test database. On May–July the locked-open
and removed variants each reopened with 2,207 assignments and the official
1,000-point coverage charge. On February–April the ordinary vacancy was
filled. The original input and the first complete schedule have separate
scores when filling a vacancy changes the penalty. All tested block winners
preserved every explicit lock and granted every High and Fixed request.

During simultaneous lane saves PostgreSQL reported a lock cycle between
winner selection and the schedule-version row. V3 now waits for all lane
queue entries to be released before ordinary promotion. Empty-queue recovery
remains available after a worker crash. In a forced replay lane 4 saved last,
lost its first save transaction to an injected deadlock, and retried. The test
stopped the entire worker process group after all six lane saves and before
promotion. The restarted supervisor recovered the group with zero queue entries.
One promotion persisted, and the retained 2,208 assignments exactly matched
the original lane 4 fingerprint at 2,664,300 with 302 locks.

The first full May–July Fresh Fill finished at 2,716,300. Comparison against
the earlier harness showed a constructor difference. The harness first tried
to grant all High requests when matching each date. Revision
`v3.local-adaptive.4` restored that pass with a weighted fallback for
conflicting requests. It reproduced the first recorded score on all six seeds.
The 50-minute repeat used the historical configuration digest, lock digest,
scoring revision, six seeds, and empty adjacent published history. It ran
through the local Build endpoint and the ordinary six-process worker supervisor.

| May–July Fresh Fill | Earlier challenger harness | Local V3 Build, revision 4 |
| --- | ---: | ---: |
| Winning score at 50 minutes | 2,710,300 | 2,711,900 |
| First verified score at or below 2,800,000 | 40m 51s | 40m 34s |
| First verified score at or below 2,750,000 | 43m 15s | 46m 08s |
| First verified score at or below 2,720,000 | 49m 22s | 47m 48s |
| Candidate schedules scored across six lanes | 12,005 | 11,664 |
| High / Fixed requests granted | 593 / 563 | 593 / 563 |
| Explicit locks retained | 302 | 302 |

The group pruned one lane at each scheduled checkpoint of 15, 20 and 40
minutes. All six saved, one winner remained, and all official score components
matched on reopening. The winning lane recorded 2,540 evaluated candidates and
357 strict penalty reductions. The full workflow finished in 50m 29s.
Timing and final-score differences on one seed set do not establish general
speed superiority. The prior V2 Fresh Fill control returned 28,378,400 with
37 High and 14 Fixed denials on these inputs.

For a matched five-minute continuation from May–July Run 1 at 2,710,300,
the frozen pre-fix V3 and revisions 3 and 4 ran sequentially on seeds
38,761 through 38,766. The pre-fix winner reached 2,643,500 at 290.7
seconds. Revision 3 reached that threshold at 211.9 seconds and finished at
2,617,300. Revision 4 reached it at 210.5 seconds and finished at 2,634,500.
Each retained 2,208 positions, 302 locks, 593 High and 563 Fixed grants.
A separate two-minute comparison from the much stronger Run 8 source
returned 2,057,100 for both the pre-fix version and revision 3.

Revision 4 also passed the forced last-worker deadlock and empty-queue
restart replay, the six-worker resolved-conflict replay, and 25 targeted
backend tests. All 115 frontend tests in the checkout passed. The running
frontend image had an older copy of the mobile trade tests, so verification
used the checkout's tests against the checkout's source. All six canonical
local workers were reloaded after confirming their queue was idle. The
disposable test database was removed.

**Decision.** Recommend V3 as the next default for this practice's schedules,
with V2 available for rollback and promotion subject to the owner's consent.
The earlier 50-minute V2 comparisons show a quality advantage on both blocks.
The Build tests establish reproducible scores, preserved locks, functioning
start modes and winner recovery. Build evaluated 2.8% fewer full candidate
schedules than the historical harness in the last Fresh Fill.
This evaluation covers two blocks from the same practice, including one with
simulated requests. The recommendation is an engineering judgment.

## Local Build defaults to ATLAS V3 (December 4, 2026)

The owner approved V3 as the local Build default with V2 available in the
engine selector. Production Build continues to use V2.

Two searches launched from the May–July Build page used Run 8, a starting
penalty of 2,057,100, and a one-minute limit. Leaving the default selection
in place launched six V3 workers at revision `v3.local-adaptive.4`. Selecting
V2 launched six workers at `v2.multistart-circadian-weekend-spread-recovery-severity.1`.
All twelve lanes completed. The scorer reproduced Run 9 (V3) at 2,057,100
and Run 10 (V2) at 2,052,100 from their saved assignments. Both winners
granted all 593 High requests and preserved the same 302 locked assignments
as Run 8. These short runs verified engine selection and persistence.
After restoring Run 8 and the five-minute setting, reopening Build selected V3.

## Run 9 status warning and Run 11 verification (December 4, 2026)

During Run 9 the local API reloaded at 6:11:01 a.m. Eastern. The proxy
recorded connection refusals for all six lane reads at 6:11:03 and 6:11:06.
Build displayed the first failed refresh as a workspace error and retained
it beside the completion notice. The six workers finished successfully.

During Run 11 the local web server reloaded again. All six status requests
failed at 6:24:26 and 6:24:29, then polling succeeded at 6:24:33. Build
recovered silently and opened the saved winner automatically. All six V3
lanes completed. The saved and independently reopened scores were 2,057,100,
with all 593 High requests granted and all 302 source locks preserved.
Regression tests also cover a longer outage, recovery and denied access.

In a separate two-minute May–July continuation from Run 11, the local web
server stopped at 6:33:55 a.m. Eastern and stayed offline through winner
selection. The first lane-status failures in three consecutive browser checks
arrived at 6:34:01, 6:34:13 and 6:34:28. The same open Build tab showed no
warning after the second check and showed the warning before the fourth.
All six V3 lanes completed. At 6:35:41 the group saved one public winner,
lane 5, as Run 12. The other five lanes scored 2,057,100. The web process
restarted at 6:35:47. At 6:36:12 the tab cleared the warning and displayed
the active winner without a manual refresh. The saved and independently
reopened scores were 2,055,100, with all 593 High requests granted and all
302 source locks preserved.

## Post-stall two-step repairs and temporary High denials (December 4, 2026)

**Decision.** Keep local V3 as installed. Continue evaluating the two-step
repair that protects all High requests before considering an engine change.
Temporarily denying one High request sometimes led to a better restored
schedule, but supplied no consistent advantage over the protected two-step
repair. This comparison concerns short continuations from a stall. It does
not establish performance over a full Build runtime or from Fresh Fill.

The control used the installed `v3.local-adaptive.4` search in an isolated
process, with scoring revision `score.2026-11-16.1`. All three arms had 240
seconds per seed. The two experimental arms spent up to 45 seconds proposing
a change near a randomly selected movable High request, then repairing over
a wider window of dates and physicians. The protected arm allowed a
temporarily worse total while keeping all High requests granted. The release
arm required the selected High request to be denied in the intermediate
schedule. Both retained coverage, assignment validity, all Fixed requests
and locks throughout. Only a fully restored schedule with a strictly lower
official total could replace the incumbent. Ordinary V3 used the remaining
time. Proposal construction and verification counted against the search
budget. The largest measured search overrun across the 54 trials was 1.5
seconds or less. Final independent report verification was outside all arms'
search budgets.

All three starts used the same six seeds, 410621, 588631, 730711, 882859,
970907 and 1091423. Each wave ran two seeds across all three arms. Feb–April
Runs 184 and 187 had finished without an official improvement for 491 and
479 seconds respectively. On the separate simulated May–July block, a
common stock V3 warm-up from Run 12 (seed 770933) registered five minutes
without reducing its starting score of 2,055,100. The three arms received
the same frozen assignments for each start.

| Starting schedule | Stock V3 best | Protected two-step best | Temporary-denial best | Direct improving repairs, protected / released |
|---|---:|---:|---:|---:|
| Feb–April Run 184, 1,556,100 | 1,556,100 | 1,556,100 | 1,554,100 | 0 / 0 |
| Feb–April Run 187, 1,917,100 | 1,908,200 | 1,889,200 | 1,893,200 | 4 / 5 |
| May–July Run 12 after warm-up, 2,055,100 | 2,050,100 | 2,007,100 | 2,039,200 | 11 / 9 |

The release arm visited 260 verified intermediate schedules with exactly one
High denial. It completed 257 restorations and promoted 14 lower-scoring
endpoints across nine seeds and starting-schedule combinations. For example,
from Run 187, seed 588631 went from 1,917,100 to 1,997,100 with one denial,
then to 1,905,100 with the request restored. The protected arm reached
1,900,100 on that same seed. The 2,000-point Run 184 gain occurred during
ordinary V3 search after every speculative branch there had been discarded.
The records show which paths were taken. They cannot establish that a given
endpoint was unreachable along a path that protected every request.

Across 18 matched start/seed pairs, protected two-step beat/tied/lost to
stock V3 8/9/1 times. Temporary denial went 8/8/2 against stock and 4/7/7
against protected two-step. On Run 187 the protected winner reduced night,
weekend and shift-rule penalties by 10,000, 8,000 and 7,000 relative to the
stock winner, while request and circadian penalties rose by 2,000 and 4,000.
On May–July it reduced night, weekend and shift-rule penalties by 20,000,
17,000 and 8,000 while circadian penalties rose by 2,000. These are final
score differences between each arm's six-seed winner.

The database connection was read-only. The normal violation report rescored
each finalist using its in-memory assignments and the clone's actual inputs
and adjacent published history. All 54 finalists reproduced their scores,
with 574 High requests, 521 Fixed requests and 269 locks intact on Feb–April,
or 593 High, 563 Fixed and 302 locks on May–July. No experimental run was
added to Build. V3 source and worker hashes matched before and after testing.

| Starting run | Verified continuation configuration digest |
|---|---|
| Feb–April 184 | `370da0c1f2a569867a531526186381d8cbf8d93c3dfcef4820e9c934d0957f64` |
| Feb–April 187 | `aacfd4a19e794ab7437fe28ffb1769bd30d0bf98f46ae68a702299977179559f` |
| May–July 12 | `35574468a3ca14db89499db40a985006e999478237b66c82cf9f348aa0e16a72` |

Pilot evidence files are `panel.jsonl` and `holdout.jsonl` in the local
project scratch directory `v3-high-request-pilot-20261204`. Their SHA-256
digests are `f5e9f4fcabf294da0be0155c4e39e5dd9f1f8db93026709c9727e9eb9987f3b7`
and `2d3ed9d385c90e88b2a981fa5c798ead603552d3fe0ee00d6f17edb0897cb3d9`.

## Protected two-step repair at 50 minutes (December 4–5, 2026)

**Decision.** Keep `v3.local-adaptive.4` as installed. The protected arm
finished lower on two of three six-seed searches. Current V3 won all six
matched seeds from Run 187. Across all three starts the two arms split the
18 matched comparisons evenly. The evidence does not support making the
protected two-step repair the default.

Both arms started from the exact saved assignments for Feb–April Runs 184
and 187 and May–July Run 12. Run 12's assignments differ from the earlier
pilot warm-up checkpoint despite having the same score. Both arms used the
six seeds from that pilot, 410621, 588631, 730711, 882859, 970907 and
1091423, and scorer `score.2026-11-16.1`. Each seed received 3,000 seconds
without lane pruning. Three matched pairs ran at once. The experimental arm
used the pilot's protected two-step repair for up to 45 seconds once at the
start, followed by ordinary V3 within the same time budget. The experiment
did not exercise repeated triggers. Measured search runtimes across all 36
trials were within one second of the budget.

| Start | Current V3 best | Protected best | Protected wins / six paired seeds | Current V3 median | Protected median |
|---|---:|---:|---:|---:|---:|
| Feb–April 184, 1,556,100 | 1,543,200 | 1,516,100 | 4 | 1,545,600 | 1,544,700 |
| Feb–April 187, 1,917,100 | 1,800,800 | 1,836,100 | 0 | 1,832,200 | 1,868,550 |
| May–July 12, 2,055,100 | 2,023,100 | 2,012,100 | 5 | 2,044,600 | 2,019,600 |

- From Run 184 the protected arm first beat the best control score at
  32m 40s. Its winning seed, 970907, accepted no two-step proposal. All of
  that seed's improvement came during ordinary V3 search. Compared with
  the control winner, night penalties fell by 35,000 and weekend penalties
  rose by 8,000.
- From Run 187 current V3 first beat the protected arm's final best at
  27m 33s. The protected arm's best seed accepted two early proposals.
  Its final shift-rule penalty was 36,900 higher than the control winner's.
- From Run 12 the protected arm first beat the best control score at 7m 32s.
  Its winning seed, 1091423, accepted three two-step improvements, reaching
  2,046,200 before resuming ordinary V3. Its final night penalty was 20,000
  lower than the control winner's, with shift-rule penalties 12,000 higher.

Each finalist was serialized, decoded, and independently scored through the
normal violation report with its candidate assignments and the clone's
current rules and adjacent published history. All 36 had full coverage,
honored every High and Fixed request, and retained the source locks.
Feb–April had 574 High, 521 Fixed and 269 locks. May–July had 593 High,
563 Fixed and 302 locks. The database connection was read-only. No result
was added to Build. The V3 code and worker hashes matched the preflight
hashes after completion.

The continuation configuration digests match the preceding pilot's table.
The input assignment digests for Runs 184, 187 and 12 respectively were
`eb66adf361ebb51f3b3c029a125e0510f71d9069d6342cb3e6e74cbe7037edeb`,
`7b2fb9b7ac0b2df2c882fecb4a3c5429304ce66df8ac20a642360a2e15c856a0` and
`3e6c36a16566248c2a9ef9c884d7732d81e69f47d34f80309603c91773fa0b87`.
The local project scratch folder `v3-protected-repair-50m-20261204` holds
the seed results, component scores, and all six arm-winning schedules.
The SHA-256 of `verified-winners.json` is
`01914bb15eb94086a49da35e1acb7e9a7621a2b2328924110aaf05a350e477c4`.

### December 5, 2026 — Retrospective three-and-three continuation groups

The three winners from the 50-minute paired comparison were saved in the
local clone as Feb–April Runs 189 (from 184, protected, 1,516,100) and
190 (from 187, current V3, 1,800,800) and May–July Run 13 (from 12,
protected, 2,012,100). All three reproduced their benchmark scores,
assignment fingerprints, High and Fixed request outcomes and source locks.

Each of the 20 possible mixed groups used three seeds on each arm and used
each seed exactly once. The table compares the lowest score among those
six lanes with six current V3 lanes from the same source.

| Source | Six V3 | Mixed range at 50 minutes | Mixed better / equal / worse | Estimated with Build pruning, better / equal / worse |
|---|---:|---:|---:|---:|
| Feb–April 184 | 1,543,200 | 1,516,100–1,545,100 | 10 / 4 / 6 | 6 / 1 / 13 |
| Feb–April 187 | 1,800,800 | 1,800,800–1,835,300 | 0 / 10 / 10 | 0 / 7 / 13 |
| May–July 12 | 2,023,100 | 2,012,100–2,024,100 | 19 / 0 / 1 | 19 / 0 / 1 |

Three common seed allocations captured every saved winner with all lanes
running to the time limit. A second replay dropped the worst lane at 15,
20 and 40 minutes using the latest recorded best score, simultaneous starts
and ascending seed order as the run-number tiebreak. In that replay the
six-current-V3 group kept its full-budget winner on all three sources.
The mixed groups retained the saved winner on 6, 7 and 10 of the 20 splits
respectively. No single split retained all three. Actual worker timing and
resource contention were not measured for a mixed group. The complete
split results are in `three-and-three-results.json` alongside the paired
trial artifacts.

### December 5, 2026 — Live five-current, one-protected continuation comparison

Six 50-minute groups ran sequentially in an isolated local benchmark using
current V3 `v3.local-adaptive.4`. Every group used the same new lane seeds,
in order 21141728, 33185987, 12581140, 16177656, 15695453 and 83776549.
The mixed groups assigned the protected two-step opening to lane 4 on
Feb–April 184, lane 3 on Feb–April 187 and lane 6 on May–July 12 before
the trials began. The opening budget was 45 seconds within the 50 minutes.
The six-current group ran first on 184 and 12. The mixed group ran first
on 187. The worker's pruning routine used live scores in session-temporary
PostgreSQL control tables and stopped one running lane at each of 15, 20
and 40 minutes. The ordinary Build queue and run history were untouched.

| Source | Six current, final (time first reached) | Five current plus one protected, final (time first reached) | Common score target | First at or below target, current / mixed |
|---|---:|---:|---:|---:|
| Feb–April 184 | 1,517,100 (44m 20s) | 1,524,300 (48m 30s) | 1,524,300 | 19m 30s / 48m 30s |
| Feb–April 187 | 1,785,700 (42m 27s) | 1,788,900 (49m 52s) | 1,788,900 | 42m 27s / 49m 52s |
| May–July 12 | 2,031,000 (44m 38s) | 1,992,000 (27m 52s) | 2,031,000 | 44m 38s / 38s |

The mixed group never reached the control's final score on either
Feb–April start. The protected openings there produced zero accepted
improvements in 15 and 18 attempted repairs respectively. The May–July
opening accepted four, taking 38.3 seconds to reach the control's final
score. Ordinary V3 search on that same lane then lowered the score by a
further 39,000. The results support retaining six current V3 lanes as the
default. They show a benefit on one continuation with simulated requests
and do not establish how often it generalizes.

The ordinary violation report independently rescored the 36 serialized
finalists. All had full coverage, zero overlaps and zero invalid assignments.
Each granted every High and Fixed request and preserved every source lock
(574/521/269 on Feb–April, 593/563/302 on May–July). The per-lane assignments,
pruning decisions and verified scores are in local project scratch
`v3-five-plus-one-20261205`; `verified-comparison.json` records the group
results. No optimizer revision was changed or promoted.

### December 5, 2026 — Saved live winners and protected-repair diagnosis

Feb–April Run 191 (record 2254, from 187, six-current winner) and May–July
Run 14 (record 2255, from 12, protected lane) were added to local Build
history. A fresh read-only session reproduced 1,785,700 and 1,992,000 from
their persisted assignments. All 574/521 High/Fixed requests and 269 locks
on Feb–April, and all 593/563 requests and 302 locks on May–July, survived.
The active selections remained 188 and 12.

On May–July 12, the opening's four accepted moves lowered the score by
11,000, 100, 3,000 and 10,000. The first three temporary schedules were
10,000, 2,000 and 5,000 worse than their respective incumbents. Every
intermediate preserved all High and Fixed requests. The actual 1,992,000
finalist reduced weekend penalties by 33,000, night penalties by 20,000,
shift-rule penalties by 10,000 and request penalties by 100 from Run 12.
Those are full-run changes; the initial repair accounted for 24,100 of
the total 63,100, and subsequent ordinary V3 search for 39,000.

A same-seed replay with component logging reproduced all four request
anchors and the first three before/middle/after score triples. On the
first move its wider repair changed 17 shifts across seven physicians,
cutting weekend penalties by 23,000 while adding 10,000 in shift-rule and
2,000 in circadian penalties. The fourth replay matched the original
intermediate but finished at 2,036,000 versus 2,031,000 in the recorded
opening. The original intermediate assignment sets were not retained.
Running just the wider repair from each replay incumbent with the same
scope, second-stage seed and solver limit reached the original endpoint
score on attempts 3, 5 and 17. On attempt 1 it fell 2,000 short of the
two-step result. This is a local comparison on four selected windows.

The six earlier matched opening seeds were each tried for 45 seconds
on the newly saved schedules. The counts below measure a strictly lower,
authoritatively scored result with High/Fixed requests and locks preserved.

| Starting schedule | Productive probes / six | Best opening reduction |
|---|---:|---:|
| Feb–April 187 | 4 / 6 | 12,900 |
| Feb–April 191 | 2 / 6 | 11,000 |
| May–July 12 | 6 / 6 | 13,000 |
| May–July 14 | 1 / 6 | 1,000 |

These are immediate gains. In the earlier 50-minute matched pairs,
protected lanes from 187 lost all six final-score comparisons, including
the four with initial gains. On 12 they won five of six. May–July 14 still
had a 987,000 weekend penalty, with the same requests and locks as 12.
The parent runs' elapsed times since their last verified improvement were
108 seconds on May–July 12 and 491 and 479 seconds on Feb–April 184 and
187. A five-minute minimum on that measure would have skipped Run 12.
Realized gain on a bounded probe is a candidate input to V3's existing
repair selection by verified improvement per second. No pre-search rule
or long-run benefit from such adaptive allocation has been validated.
The local experiment files `opening-diagnosis.jsonl` and
`saved-start-probes.jsonl` are in `v3-five-plus-one-20261205`.
The best follow-up probe scores, 1,774,700 from 191 and 1,991,000 from 14,
were reproduced and verified from serialized schedules. The 1,000-point
May gain missed on an isolated retry and reproduced under the original
six-lane load. The assignment files are `rescored-saved-start-probes.jsonl`
(Feb–April) and `may14-probe-confirmation.jsonl` (May–July).

### December 5, 2026 — Adaptive repair comparison stopped before results

The requested comparison from Feb–April 191 and May–July 14 stopped at
the owner's request during the first control group. No group completed.
The benchmark controller and seven benchmark processes exited. The
preflight checked the sources and pruning but provides no quality ranking
for wider repair or protected two-step as adaptive choices.

Reading the earlier completed score trajectories at fixed elapsed times
gave the eventual winning strategy in four of six comparisons at 15
minutes and six of six at 30 minutes. This covers three starting schedules
used in both the six-versus-six experiment without pruning and the live
six-current versus five-plus-one experiment. These are retrospective
observations on overlapping starts, not independent validation of a cutoff.

Across the two-hour Feb–April Build winners, Run 185 (Fresh Fill) recorded
421 strict improvements in 4,162 candidate evaluations; continuations 184
and 187 recorded 44 in 4,309 and 48 in 4,249. These counts measure candidates
presented to the scorer, not internal CP-SAT search states. The records do
not separate time spent building models, solving or scoring candidates.

### December 5, 2026 — Shift-group streak penalty in an isolated V3 repair model

The isolated copy of `v3.local-adaptive.4` charged each over-limit run of
consecutive days in a physician's configured shift group once. With all
assignments fixed to each of 48 archived Feb–April finalists, the new term
matched the official streak charge 48 times. The corrected repair objective
reproduced all 552 within-start pairwise rankings, including ties. Its total
was consistently 5,000 above the official total on these finalists.

Each arm received six minutes per seed from each start. The matched seeds
were 58341561, 35716108, 23028161, 71599391, 17057480 and 43548101.
Times below are first passage to the best control score across six lanes.

| Start | Current V3 best | Corrected best | Current time | Corrected time | Matched wins for correction |
|---|---:|---:|---:|---:|---:|
| Feb–April 184 (1,556,100) | 1,554,100 | 1,538,100 | 1m 03s | 21s | 6/6 |
| Feb–April 187 (1,917,100) | 1,888,200 | 1,879,300 | 4m 54s | 2m 38s | 6/6 |

The official scorer found 12 strict improvements in 3,445 scored candidates
for current V3 and 82 in 3,203 for the isolated copy. All 24 reopened
experimental finalists reproduced their scores and preserved full coverage,
all 574 High and 521 Fixed requests, and all 269 source locks. Validation
and search records are in local experiment folder `v3-streak-short-20261205`.
The comparison covers short continuations on two starts in one block.

### December 5, 2026 — V3 default prepared for mobile-beta

The owner selected current V3 (`v3.local-adaptive.4`) as the Build default,
with explicit V2 fallback. The isolated streak experiment stays separate.
The quality comparison and six-worker recovery results are recorded in the
December 3–4 entries above. The scoring and search algorithms are unchanged
by this promotion.

Local production-settings verification used a temporary PostgreSQL database,
the normal Build API, the six-process worker supervisor and seeds 143–148.
The verification block had two shifts, one High request, one Fixed request
and one source lock. Default V3 Fresh Fill, explicit V2 continuation from
its winner (`v2.multistart-circadian-weekend-spread-recovery-severity.1`),
and a queued V3 Fresh Fill processed with the V2 rollback setting each
completed all six lanes. Each saved one winner, reopened at the official
zero penalty, and preserved both requests and the lock. The temporary
database was removed. This entry records local release verification.

## Required update rule

Every optimizer experiment must update this ledger before its branch or
worktree is discarded, promoted, or merged. Rejected code does not need to stay
in the revision registry, but its revision name, evidence, and revisit condition
must remain here.
