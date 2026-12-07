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
5. Admin approval revalidates a plan before committing its changes. Affected trainers see the approved alert. The approval transaction places changed sessions in the calendar queue. An admin can sync the queue to a Google Calendar sandbox. The Calendar API update is designed to be retryable.

## Prototype verification

The [Training Portal](https://portal.f437.xyz) is the shared sign-in for trainers and trainees. The [admin dashboard](https://admin.f437.xyz) contains the VAE Generator, Tracking Engine, Sampler and Hard Constraint Checker, and calendar views.

Run `python3 -m unittest -v` from the project directory. Automated checks cover seeded generation, role scoping, forecast arithmetic, candidate validation, ranking and approval, trainer alert access, audit correlation and Calendar API request construction and retry. Live OpenAI sampling, Moirai checkpoint inference on the hosted instance, and writes to the configured Google test calendar need a credentialed demonstration.

The [Responsible AI evaluation](RESPONSIBLE_AI_REPORT.md) records the catch-rate, fairness and audit evidence. The [project brief](https://chatgpt.com/library?file_id=libfile_c35304b27e688191b7f7405d31a4b3ea&account_id=personal) lists the team deliverables and project requirements on pages 1 and 3.
