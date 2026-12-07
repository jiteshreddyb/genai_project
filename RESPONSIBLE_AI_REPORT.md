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

## Fairness evaluation

The system measures the number of accepted reallocations per roster member in each group. It calculates the difference between the highest and lowest group rates within shift and nationality separately and checks the larger difference. The prototype threshold is 0.25 changes per driver, tracked per calendar year.

| Stress case | Observed result |
| --- | --- |
| Candidate concentrations among drivers of one nationality | Rejected by the group-burden rule |
| Five earlier reallocations across 20 night-shift drivers with zero on day shift | The next night-shift reallocation was rejected when it would raise the shift gap from 0.25 to 0.30 |
| One driver moved to an eligible lower-occupancy session | Accepted by trial validation |

This metric tests how schedule-change burden is distributed. The evaluation does not measure fairness of completion outcomes, repeat burden on a single person, or fairness across intersecting shift and nationality groups.

## Auditability and human approval

The database records candidate choices and model responses, rejection reasons, validation metrics, ranking, approval and Calendar sync. Proposal decisions carry a run ID and use a sample index where applicable. When the alert model fails, the validator-approved plan can still be ranked with a template alert, and the fallback is recorded. Candidate trials roll back, and the administrator’s approval triggers a fresh validation before changes are committed.

The planner tests correlate model selection, the alert fallback and ranking through their run ID. Portal tests confirm affected trainers can see an approved alert, while draft alerts and another trainer’s alerts stay out of that workspace. The decision table can be exported by the operator from SQLite. It is an application audit trail that an operator with database write access can edit.

## Reproduction

From the project directory, run the focused evaluation:

```sh
python3 -m unittest -v \
  test_project.Workflow.test_hallucinated_references \
  test_project.Workflow.test_shift_capacity_fairness \
  test_project.Workflow.test_night_shift_burden_accumulates_across_plans \
  test_project.Workflow.test_redistribute_to_underfilled_slot \
  test_project.Workflow.test_live_protocol_and_calendar_retry \
  test_project.Workflow.test_alert_provider_failure_keeps_valid_plan_and_audits_fallback \
  test_auth.Roles.test_trainer_only_sees_assigned_approved_alerts
```

The remaining live evidence is a captured OpenAI-assisted planning run, the hosted forecast output, and a confirmed write of one approved synthetic change to the Google Calendar sandbox.
