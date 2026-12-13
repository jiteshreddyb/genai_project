# Dynamic Training Efficiency & Smart Calendar Optimiser

## Purpose

The prototype helps training coordinators identify drivers likely to miss annual training targets, compare valid schedule changes, and publish an approved plan to a dedicated calendar. The system uses synthetic data and requires an administrator to approve a plan before changes are applied.

## Data and generation

The seed-42 scenario spans 2026 and 2027. A fresh run produced 40 drivers, four qualified trainers, 160 annual driver-course targets, 192 sessions and 1,754 attendance or booking records. The replay stream emitted 795 observed records in chronological order at the 26 November 2026 snapshot. Later attendance is unknown.

The roster VAE generates shift and nationality. The calendar VAE generates week and weekday categories. Both use a two-dimensional latent space. Quotas and scheduling rules establish the roster balance, session dates, trainer availability and shift-rest buffers. The seeded simulator generates targets, bookings and attendance outcomes. The VAE lab exposes the inputs and outputs of both decoders.

| Generator | Held-out cases | Total variation distance between raw generator and held-out joint distributions |
| --- | --- | --- |
| Roster VAE | 400 profiles | 0.0750 |
| Calendar VAE | 240 course blocks | 0.1292 |

## Tracking and forecasting

For each driver and course, the dashboard plots completed hours against the annual target pace. The expected year-end total adds completed hours to booked hours weighted by estimated attendance. A positive difference between the annual target and the projected completion is a shortfall.

Moirai 2.0 receives 16 weeks of pooled attendance, masking weeks without observations. It predicts four weeks of P10, P50 and P90 attendance rates. The planner uses P50 for scheduled sessions and carries week four forward for dates beyond that horizon. The comparison view keeps a simple rolling attendance baseline. Booking creation timestamps are unavailable, so historical reviews approximate booked seats from the saved roster.

On the seed-42 chronological holdout, the rolling baseline had **5.35 percentage points attendance MAE** and **3.866 completed-hours MAE** across four observed weeks. The split produced 12 training, two validation and two test windows. Local verification used controlled Moirai outputs for the model interface and decision logic. It did not measure checkpoint accuracy or establish an improvement over the baseline.

## Redistribution workflow

1. An admin selects a review date and candidate count. The planner builds a catalog of eligible spare seats, moves and available windows for additional sessions.
2. With OpenAI configured, each candidate draw asks the LLM to select indices from eligible actions and uses feedback from earlier draws. The offline sampler can exercise the workflow locally.
3. SQLite savepoints isolate candidate trials. The checker verifies references, course and capacity, trainer qualifications and availability, driver and trainer overlap, the two-hour shift buffer, and group burden.
4. Valid candidates are ranked using projected hours recovered, load-balancing moves, new-session cost and fairness. The alert has a factual justification calculated by the app. OpenAI selects wording from approved phrases, with a template available if the wording call fails.
5. Sampling is steered by the fairness rule. Drivers whose single change would breach the group-burden limit are removed before sampling, and the offline sampler builds plans whose cumulative gap stays within the limit with no overlapping new classes for one trainer. On the packaged scenario this raised valid candidates from 2/48 to 48/48. The hosted run before the fix returned 0 of 6.
6. Admin approval revalidates a plan before committing its changes. Affected trainers see the approved alert. The approval transaction places changed sessions in the calendar queue. An admin can sync the queue to a Google Calendar sandbox. The Calendar API update is designed to be retryable.

## Agent observability

The planner is a LangGraph agent. Its LLM backend is self-hosted Ollama (Qwen2.5 7B) when `OLLAMA_BASE_URL` is set, otherwise Groq's free tier (`openai/gpt-oss-20b` with strict JSON-schema output) when `GROQ_API_KEY` is set, otherwise OpenAI, and the offline sampler when none is configured. A LangChain callback handler attached to the graph invocation records the run tree: the graph, each select, validate and rank node, the router, and every model call, with latency, tokens and errors. The admin Observability tab shows per-run timelines and summary figures over the last 100 runs (p50 and p95 latency, model error rate, tokens, candidate pass rate). With `LANGSMITH_TRACING` and `LANGSMITH_API_KEY` set, LangChain exports the same tree to LangSmith, tagged with the app's run ID so local and LangSmith traces can be matched.

## Prototype verification

The [Training Portal](https://portal.f437.xyz) is the shared sign-in for trainers and trainees. The [admin dashboard](https://admin.f437.xyz) contains the VAE Generator, Tracking Engine, Sampler and Hard Constraint Checker, and calendar views.

Run `python3 -m unittest -v` from the project directory. Automated checks cover seeded generation, role scoping, forecast arithmetic, candidate validation, ranking and approval, trainer alert access, audit correlation and Calendar API request construction and retry. Live OpenAI sampling, Moirai checkpoint inference on the hosted instance, and writes to the configured Google test calendar need a credentialed demonstration.

The [Responsible AI evaluation](RESPONSIBLE_AI_REPORT.md) records the catch-rate, fairness and audit evidence. `evaluate_responsible_ai.py` reproduces the randomized evaluation: 2,680 of 2,680 injected invalid references were caught, no valid catalog action was rejected on a hard constraint, and the burden rule held every accepted plan within a 0.25 group gap, compared with gaps up to 1.0 without it.

## Requirement coverage (Project Ideas brief, topic 5)

| Requirement | Where it is met |
| --- | --- |
| Working prototype | `app.py` with dashboard and portal; deployed at admin.f437.xyz and portal.f437.xyz |
| Technical report | This document |
| Responsible-AI evaluation report | RESPONSIBLE_AI_REPORT.md, RESPONSIBLE_AI.md |
| Annual target vs actual tracking | Tracking Engine: completed vs target-pace curves (`engine.tracking`, `calendar_series`) |
| Shortfall detection and trainer alerts | Projected year-end gap (`training_shortfalls`); trainer alerts on approved plans (`planner.trainer_alert`, `engine.trainer_alerts`) |
| Smart slot redistribution suggestions | LangGraph planner samples N candidates (`planner.propose`) |
| Calendar integration | Google Calendar sandbox adapter (`integrations.py`) with retryable event IDs |
| Synthetic year of targets, calendars, rosters and attendance (graded generator) | Roster VAE and calendar VAE plus seeded simulator (`roster_vae.py`, `calendar_vae.py`, `simulate.py`, `attendance_stream.py`); held-out TVD 0.075 and 0.129 |
| Completion vs target curves and shortfall-risk forecasting | Rolling baseline and Moirai 2.0 P10/P50/P90 (`moirai_forecast.py`, `train_moirai.py`) |
| Agent samples N plans, each checked against hard constraints | `engine.catalog`, `engine.apply_action`, `engine.evaluate` (capacity, availability, two-hour rest buffer, overlaps) |
| Rank valid plans, draft justified alert, write to calendar | Rank node in `planner.propose`, `planner.trainer_alert`, `planner.accept`, calendar queue and sync |
| Hallucination: catch rate of invalid references | 6/6 fixed cases and 2,680/2,680 randomized cases |
| Fairness: burden not concentrated on one group | Group-burden rule by shift and nationality; ablation in the RAI report |
| Full audit log of agent decisions | `decision` table and Agent Log, including fall-out cancellations and rebookings |
| Agentic LLM planner | LangGraph agent with Groq (free tier), self-hosted Ollama or OpenAI selecting from a bounded action catalog |
| Agent observability | LangChain callback traces in the admin Observability tab; optional LangSmith export (`observability.py`) |

The project brief (*GenAI Project Ideas*, topic 5) lists the team deliverables on page 1 and the topic requirements on page 3.
