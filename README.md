# Dynamic Training Efficiency & Smart Calendar Optimiser

Run this local trainer workbench with Python 3.10+ and SQLite 3.38+ (Python's bundled sqlite3). The dashboard uses the standard library. Regenerating a roster or retraining its VAE requires NumPy (tested with 2.3.1). The supplied baseline covers January 1, 2026 through December 31, 2027, with 40 synthetic drivers, four qualified trainers, two courses and 192 scheduled sessions. Recorded outcomes stop at the November 26, 2026 snapshot. Future attendance is unknown.

## Run the demonstration

From a fresh checkout, install dependencies and generate the default local database. If you already have a local database, start with the final command to keep your data.

```sh
python3 -m pip install -r requirements.txt
python3 simulate.py dual_vae_scenario.sqlite --year 2026 --years 2 --seed 42 --as-of 2026-11-26
python3 app.py
```

Open http://127.0.0.1:8765. Review the driver progress table, leave the review date at November 26, 2026, and select **Generate options**. Compare projected hours recovered, burden differences and specific driver changes. **Accept option** commits a single plan and queues calendar updates. **Sync approved changes to Google** publishes the affected sessions. Alerts appear in the trainer dashboard. The server uses the local database file for persistence. To run a disposable demonstration, copy vae_scenario.sqlite and use `python3 app.py --db demo.sqlite`.

## Generate and replay a new scenario

```sh
python3 simulate.py scenario.sqlite --year 2026 --years 2 --seed 73 --as-of 2026-11-26
python3 app.py --db scenario.sqlite --snapshot 2026-11-26
python3 attendance_stream.py --db scenario.sqlite > attendance.ndjson
```

Use a fresh filename for each scenario. The seed drives annual targets, driver attendance propensities, cohort assignments, booking gaps, attendance outcomes and nationality assignments. The generator preserves the weekday shift template, overnight boundaries and trainer availability. It includes training at each year's endpoints. The stream emits observed attendance in time order, with session end used as the synthetic observation timestamp. The packaged database is the original project scenario. New seeds generate independent scenarios.

## Planner and Google configuration

With no credentials, the offline sampler exercises the same constraints, scoring and approval path and uses template alerts. To use live model sampling, expose an OpenAI API key to the process and optionally set PLANNER_MODEL (default gpt-4o-mini). The model must support Chat Completions, JSON-object responses and temperature. Restart the server after configuring the environment. In live mode the planner sends synthetic option evidence, group membership and earlier trial feedback to OpenAI. Each sample selects indices into a bounded evidence set. A second model call selects grounded alert language, and the backend inserts verified trainer names and numeric justification. Provider errors are visible in Decision history.

For live calendar writes, create a dedicated test calendar in Google Calendar, enable Google Calendar API in your Google Cloud project, and obtain an OAuth access token with calendar.events scope for an account with write access to that calendar. Set GOOGLE_ACCESS_TOKEN and GOOGLE_SANDBOX_CALENDAR_ID before starting the app. The calendar ID is available in Settings → Integrate calendar. Times use Dubai UTC+04:00. Refresh an expired token externally and restart. Events contain synthetic rosters. SQLite commits approved changes and their pending event revisions together. Stable per-session event IDs permit retries after an interrupted sync. The adapter inserts or updates the source and destination events. Pending changes survive failures.

## Tracking and constraints

The selected review date is the beginning of the day. Actual hours come from earlier present records. The target curve accrues linearly across the year. For each driver-course pair, the forecast weights remaining booked hours by attendance probability from the previous 90 days: (present outcomes + 2) / (observed outcomes + 3). Predicted year-end hours equal actual hours plus expected future hours. A positive difference between target and forecast triggers risk. This is an interpretable synthetic baseline. Historical views approximate bookings using the recorded roster because booking creation timestamps are unavailable. Later review dates do not simulate additional observed attendance.

Candidates can book a spare seat, shift an existing booking into a less occupied class, or create a two-hour session in a qualified trainer's unused window. On first launch the application adds synthetic Wednesday reserve availability. Every trial uses a rollback savepoint. Validators resolve database IDs and enforce year, course, capacity, trainer availability, trainer and driver overlap constraints, and a two-hour buffer around driver shifts. A move must reduce the occupancy difference. One driver can receive at most one change per candidate. Approval revalidates the plan inside a SQLite write transaction.

The fairness metric is the difference between the highest and lowest **accepted changes per roster member** in each shift group and nationality group, including the candidate. Each year's burden is tracked separately. A maximum gap of 0.25 is a configurable research assumption in engine.py. The score equals expected recovered hours + 0.30 × balancing moves − 0.15 × added sessions − maximum burden gap. These weights and the disparity limit are design choices. They measure allocation burden, not equality of outcomes. The bounded search samples alternatives and has no global optimality guarantee.

## Verification and audit

```sh
python3 -m unittest -v
```

Tests cover reproducible generation, the forecast calculation, fabricated references, capacity, rest, fairness, load-balancing moves, approval idempotence, the dashboard handlers and calendar conflict retries. External provider tests use controlled responses. Six injected invalid references cover driver, slot, trainer, course, window and move source. This test suite measures detection on those examples only.

SQLite decision records retain model selections, rejected candidates, validation reasons, rank order, approvals, sync results and errors. The dashboard displays the latest 60 entries; the entire history is queryable with `SELECT * FROM decision ORDER BY id`. The local log is editable by anyone with database write access. schema.sql defines the simulation schema, rebuild.sql restores the original dataset, and app startup initializes planner tables.

## Source map

| File | Responsibility |
| --- | --- |
| simulate.py / attendance_stream.py | Seeded scenario generation and chronological replay |
| engine.py | Forecasting, constrained action catalog, validation, scoring and burden |
| planner.py | Multi-sample proposals, feedback, alerts and approval |
| integrations.py | OpenAI and Google Calendar HTTP adapters |
| app.py / dashboard.html | Local API and trainer workbench |
| test_project.py | Repeatable checks using isolated copies of the database |

## Two-field roster VAE

The original roster-only example is vae_scenario.sqlite, the included seed-42 VAE scenario. driver_training.sqlite preserves the earlier baseline used by the original regression tests. The simulator now draws each driver’s shift and nationality from the trained decoder. Sessions, targets and attendance retain their procedural generators. Driver names and IDs are assigned after sampling.

Install NumPy with `python3 -m pip install numpy` in your virtual environment. Run `python3 roster_vae.py` to retrain and regenerate roster_weights.npz and roster_evaluation.json. Run `python3 simulate.py another.sqlite --seed 74` for another full scenario using the bundled weights.

The reference generator shuffles five equally represented nationalities across alternating day/night shifts. Split seeds 0–79, 80–89 and 90–99 provide training, validation and held-out rosters. The encoder uses seven one-hot inputs, 32 hidden units and a two-dimensional Gaussian latent space. Separate decoder softmax heads predict shift and nationality. Training uses Adam, learning rate 0.001, batch size 64 and 50 epochs, retaining the checkpoint with the lowest validation loss. The evaluation compares 400 raw decoder samples with 400 held-out profiles before quotas. In operational rosters, rejection sampling enforces exactly 20 drivers per shift. Nationality counts vary. Shift times follow each sampled shift label.

## Local VAE generation lab

Install NumPy, run python3 app.py, and open http://127.0.0.1:8765. The default dual_vae_scenario.sqlite contains the seed-42 roster and session schedule. The VAE generation lab runs both saved decoders locally on each seed request. It shows all 40 drivers and all 48 monthly course blocks. Each block has four two-hour sessions. Alternative previews leave the planning database intact. To use a preview for planning, run python3 simulate.py preview.sqlite --seed YOUR_SEED and launch python3 app.py --db preview.sqlite.

Run python3 calendar_vae.py to retrain the calendar VAE. It learns from 80 synthetic years, selects weights on 10 validation years and compares its raw samples against 10 held-out years. The model samples the week within a two-week period and a weekday. Each month's first period is reserved for Defensive driving and its second for Hazard response. Trainer allocation and times follow scheduling rules. January 1 and December 31 are fixed endpoints. The lab shows both sampled and final dates.

## Google sign-in and role setup

Create a Google OAuth web application client. Register the exact redirect URI
`http://127.0.0.1:8765/auth/callback` (adjust the port if launching on another port).
Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in the server environment, then run
`python3 app.py`. Each user signs in at http://127.0.0.1:8765/.
First-time users see their Google subject ID. The project owner verifies the person's identity and assigns that subject to the appropriate role from the project folder:

```sh
python3 auth.py ADMIN_GOOGLE_SUBJECT admin
python3 auth.py TRAINER_GOOGLE_SUBJECT trainer 1
python3 auth.py TRAINEE_GOOGLE_SUBJECT trainee 1
```

Replace placeholders with each account's actual subject. The trainer number is a trainer table ID; the trainee number is a driver table ID. For a custom database use the same --db path with auth.py and app.py. Sign in again after assignment. Reassigning an account invalidates its sessions.

Admins access all four dashboard tabs, approve plans and manage calendar sync. Trainers have a read-only teaching calendar with their own session rosters. Trainees see their own bookings, attendance and annual progress. Calendar publishing still uses the dedicated sandbox credentials described above. Login credentials are separate. The server is intended for loopback HTTP and uses eight-hour server-side sessions.

## Hosted synthetic preview

Open https://driver-training-optimiser.vercel.app and choose a role. The hosted preview generates a fresh seed-42 SQLite scenario in temporary function storage. Changes can reset when Vercel moves requests between instances. Role selection applies only to demo data. The local application's Google sign-in and live calendar integration remain separate.
