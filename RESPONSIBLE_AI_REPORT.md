# Responsible AI Evaluation

## Evaluation scope

The evaluation covers the driver-training prototype’s use of a language model to select schedule actions and choose wording for trainer alerts. The app calculates forecast values and scoring metrics from synthetic records. The tests use isolated SQLite databases and controlled provider responses. The findings apply to the evaluated scenarios.

## Hallucination and constraint-checker catch rate

Catch rate equals the number of injected invalid references rejected divided by the number injected. The checker rejected **6 of 6 references (100%)** in the targeted test.

| Injected reference | Result |
| --- | --- |
| Non-existent driver | Rejected |
| Non-existent destination slot | Rejected |
| Non-existent trainer | Rejected |
| Non-existent course | Rejected |
| Invalid date for a trainer window | Rejected |
| Non-existent move source | Rejected |

A separate test feeds an out-of-range action index from a simulated LLM response. The planner rejects that candidate and proceeds to a later valid response. Additional tests reject over-capacity bookings and driver shift or rest conflicts. The six-case catch rate describes these injected inputs and does not estimate real provider error rates.

### Randomized injection evaluation

`evaluate_responsible_ai.py` extends the six fixed cases into a randomized stress test. It covers five scenarios: the regression fixture and generated seeds 42, 73, 101 and 202. In each one it injects 40 perturbed actions per category across 14 categories of fabricated or invalid references. Each action runs through the same savepoint checker the planner uses. Injections whose precondition does not exist in a scenario are marked not applicable and are excluded from the count.

| Category | Caught / injected | Checker reason |
| --- | --- | --- |
| Non-existent driver | 200 / 200 | Unknown driver |
| Non-existent slot | 200 / 200 | Unknown slot |
| Non-existent trainer | 200 / 200 | Unknown qualified trainer window |
| Non-existent course | 200 / 200 | Unknown qualified trainer window |
| Fabricated trainer window (shifted time) | 200 / 200 | Unknown qualified trainer window |
| Non-existent move source | 200 / 200 | Invalid move source |
| Move source not booked by that driver | 160 / 160 | Invalid move source |
| Slot before the planning cutoff | 200 / 200 | Outside planning horizon |
| Over-capacity slot | 160 / 160 | Capacity exceeded |
| Cancelled session | 160 / 160 | Session was cancelled |
| Non-integer reference | 200 / 200 | Expected integer reference |
| Unknown action field | 200 / 200 | Unknown action fields |
| Same driver changed twice | 200 / 200 | Repeated driver in proposal |
| Driver shift or rest conflict | 200 / 200 | Shift or rest conflict |
| **Total** | **2,680 / 2,680 (100%)** | |

**Valid-action control.** As a check against over-rejection, every catalog action (5,649 across the five scenarios) was also submitted on its own. No action was rejected for a hard-constraint reason (0% false rejection). 76 actions (1.35%) were held back by the group-burden rule, which depends on earlier accepted changes and cannot be pre-filtered.

This evaluation found and fixed a defect. Before the fix, the catalog offered new-session windows without checking the driver's existing bookings or shift buffer. The checker correctly rejected 208 such actions ("Driver overlap"), but each one wasted an LLM sample. The catalog now applies the same driver checks, and `test_catalog_offers_only_conflict_free_actions` guards the change.

The injected references are synthetic and do not estimate how often a real provider produces each error. They show that the checker blocks each error class it was designed to catch, across varied scenarios.

## Fairness evaluation

The system measures the number of accepted reallocations per roster member in each group. It calculates the difference between the highest and lowest group rates within shift and nationality separately and checks the larger difference. The prototype threshold is 0.25 changes per driver, tracked per calendar year.

| Stress case | Observed result |
| --- | --- |
| Candidate concentrations among drivers of one nationality | Rejected by the group-burden rule |
| Five earlier reallocations across 20 night-shift drivers with zero on day shift | The next night-shift reallocation was rejected when it would raise the shift gap from 0.25 to 0.30 |
| One driver moved to an eligible lower-occupancy session | Accepted by trial validation |

### Fairness ablation

The harness samples stochastic multi-action plans of two to six changes from each scenario's catalog. Half are deliberately skewed toward a single shift or nationality group. It scores each plan with the burden rule turned off, then checks which plans the rule would keep.

| | Plans | Mean max-group gap | Worst gap |
| --- | --- | --- | --- |
| Without burden rules | 1,296 | 0.304 | 1.00 |
| With burden rules (single-axis limit 0.25, cell limit 0.5) | 699 | 0.193 | 0.25 |

The rules rejected 597 plans (46.1%) that concentrated changes on one group. All plans that passed stayed within the 0.25 changes-per-driver limit. Per-scenario figures are in `responsible_ai_evaluation.json`.

### Intersectional check

Each driver also belongs to one of ten shift × nationality cells of about four drivers. One change in a cell is already 0.25 per driver, so the cell gap has its own limit of 0.5 (`INTERSECTION_LIMIT`). In the ablation above, 7 of the 597 rejected plans passed both single-axis checks and were stopped only by the cell limit (6 in seed 101, 1 in seed 202, none in the other three scenarios). The cell check rarely binds because the nationality limit usually trips first. It matters when other nationalities already carry changes. A unit test builds that case: every single-axis gap is within 0.25, one cell has a gap of 0.75, and the plan is rejected.

This metric tests how schedule-change burden is distributed. The evaluation does not measure fairness of completion outcomes, repeat burden on a single person, or fairness across groups other than shift, nationality and their intersection.

## Auditability and human approval

The database records candidate choices and model responses, rejection reasons, validation metrics, ranking, approval and Calendar sync. Proposal decisions carry a run ID and use a sample index where applicable. When the alert model fails, the validator-approved plan can still be ranked with a template alert, and the fallback is recorded. Candidate trials roll back, and the administrator’s approval triggers a fresh validation before changes are committed.

Trainer fall-out cancellations (`fallout_cancel`, including the make-up class opened) and trainee rebookings (`fallout_rebook`) are written to the same `decision` table, so every schedule change outside the planner is audited too.

The planner tests correlate model selection, the alert fallback and ranking through their run ID. Portal tests confirm affected trainers can see an approved alert, while draft alerts and another trainer’s alerts stay out of that workspace. The decision table can be exported by the operator from SQLite. It is an application audit trail that an operator with database write access can edit.

## Reproduction

Regenerate the randomized catch-rate and fairness figures (about two minutes):

```sh
python3 evaluate_responsible_ai.py
```

Run the focused unit tests:

```sh
python3 -m unittest -v \
  test_project.Workflow.test_hallucinated_references \
  test_project.Workflow.test_catalog_offers_only_conflict_free_actions \
  test_reschedule.FalloutAudit \
  test_project.Workflow.test_shift_capacity_fairness \
  test_project.Workflow.test_night_shift_burden_accumulates_across_plans \
  test_project.Workflow.test_redistribute_to_underfilled_slot \
  test_project.Workflow.test_live_protocol_and_calendar_retry \
  test_project.Workflow.test_alert_provider_failure_keeps_valid_plan_and_audits_fallback \
  test_auth.Roles.test_trainer_only_sees_assigned_approved_alerts
```

The remaining live evidence is a captured OpenAI-assisted planning run, the hosted forecast output, and a confirmed write of one approved synthetic change to the Google Calendar sandbox.
