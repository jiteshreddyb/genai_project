# Dynamic Training Efficiency & Smart Calendar Optimiser

See the [Responsible AI statement](RESPONSIBLE_AI.md) for oversight, fairness, privacy and limitations.

Run the local trainer workbench with Python 3.11, SQLite 3.38+, and the dependencies in `requirements-moirai.txt`. Moirai 2.0 drives the attendance forecast, year-end shortfall estimates, forecast messages, and redistribution scoring. The bundled scenario covers January 1, 2026 through December 31, 2027, with 40 synthetic drivers, four qualified trainers, two courses and 192 scheduled sessions. Recorded outcomes stop at the November 26, 2026 snapshot.

## Run the demonstration

Activate the Moirai environment. Generate the default database only if it is missing.

```sh
python3.11 -m venv .venv-moirai
. .venv-moirai/bin/activate
python -m pip install -r requirements-moirai.txt
test -f dual_vae_scenario.sqlite || python simulate.py dual_vae_scenario.sqlite --year 2026 --years 2 --seed 42 --as-of 2026-11-26
python app.py
```

Open http://127.0.0.1:8765. In **Sampler & Hard Constraint Checker**, use **Generate options** and compare the projected hours recovered, burden differences and driver changes. Use **Send for review** to offer a draft in the affected driver and trainer workspaces. Each affected participant can approve or decline. A move between trainers goes to both trainers for review. After all participants approve, use **Apply to calendar** to save the bookings and queue calendar updates. **Sync approved changes to Google** publishes the affected sessions.

Use **Manual override** to add, remove or replace proposed changes and record the reason for the revision. The revised draft goes through the same constraint checks. Send it for fresh review before applying it. To run a disposable demonstration, copy vae_scenario.sqlite and use `python3 app.py --db demo.sqlite`.

The first forecast downloads the Salesforce checkpoint. If the model is unavailable or the scenario lacks sufficient attendance history, the dashboard shows booked hours and observed progress. Forecast messages and planning become available once a Moirai forecast can be made. The offline sampler can generate plans without an OpenAI key while still using Moirai for scoring.

## Generate and replay a new scenario

```sh
python3 simulate.py scenario.sqlite --year 2026 --years 2 --seed 73 --as-of 2026-11-26
python3 app.py --db scenario.sqlite --snapshot 2026-11-26
python3 attendance_stream.py --db scenario.sqlite > attendance.ndjson
```

Use a fresh filename for each scenario. The seed drives annual targets, driver attendance propensities, cohort assignments, booking gaps, attendance outcomes and nationality assignments. The generator preserves the weekday shift template, overnight boundaries and trainer availability. It anchors training to each year's first and last weekdays. Generation checks capacity, trainer windows, double bookings and the two-hour buffer around driver shifts before saving. The stream emits observed attendance in time order, with session end used as the synthetic observation timestamp. The packaged database is the original project scenario. New seeds generate independent scenarios.

### Disruption scenarios

Generate matched scenarios with the same calendar seed and different observed disruptions:

```sh
python3 simulate.py baseline.sqlite --year 2026 --years 1 --seed 42
python3 simulate.py disrupted.sqlite --year 2026 --years 1 --seed 42 --disruptions stress --disruption-seed 7
python3 attendance_stream.py --db disrupted.sqlite > disrupted-attendance.ndjson
```

The optional `routine` and `stress` profiles use the month's seasonality and scheduled duties in the next seven days to sample availability episodes. The model distinguishes illness, leave and shared site closures, with separate durations, notice dates, conditional illness extensions and possible early returns. It keeps the base schedule, records each affected booking's baseline status and shows when a shared disruption cancelled a class. The estimated absence determines which bookings are disrupted. The earlier return date is retained for later recovery planning. Episode end dates are exclusive. Outcomes are simulated only for dates before the observation snapshot. Keep the calendar seed fixed and vary `--disruption-seed` for matched stress tests. The probabilities and duration distributions are synthetic assumptions.

The design builds on the separation of scheduling and disruption simulation in [Van Kempen et al. (2022), Section 3.3](https://doi.org/10.1016/j.trpro.2022.02.053). The driver-training implementation adds a shared site-closure mechanism and preserves an affected-booking trace for paired comparisons.

## Planner and Google configuration

The redistribution agent uses a LangGraph workflow with separate selection, validation and ranking nodes. The selection node uses LangChain's structured output to choose action indices from a bounded catalog. A rejection passes the failed actions and checker reason into the next sample. The checker runs each candidate inside a SQLite savepoint and rolls it back. After the requested attempts, the time budget or a provider error, the workflow ranks and stores the plans that passed. The admin approval step rechecks the selected plan before changing bookings. Decision history records validation reasons, model latency, token usage when reported, and why the run stopped.

Set `OPENAI_API_KEY` to enable live sampling. `PLANNER_MODEL` defaults to `gpt-4o-mini` and must support OpenAI structured outputs. The top-ranked plan can use a separate wording call for its trainer alert. The remaining alerts use templates with verified facts. With no key, the offline selector runs through the same graph and checker.

For live calendar writes, create a dedicated test calendar in Google Calendar, enable Google Calendar API in your Google Cloud project, and obtain an OAuth access token with calendar.events scope for an account with write access to that calendar. Set GOOGLE_ACCESS_TOKEN and GOOGLE_SANDBOX_CALENDAR_ID before starting the app. The calendar ID is available in Settings → Integrate calendar. Times use Dubai UTC+04:00. Refresh an expired token externally and restart. Events contain synthetic rosters. SQLite commits approved changes and their pending event revisions together. Stable per-session event IDs permit retries after an interrupted sync. The adapter inserts or updates the source and destination events. Pending changes survive failures.

### Trainee Google Calendar sandbox

Create a separate secondary Google test calendar for each trainee you want to demo. Find the ID in **Settings → Integrate calendar**. The account represented by `GOOGLE_ACCESS_TOKEN` needs write access to each assigned calendar. Share each calendar only with its intended trainee if they need to see the events in Google Calendar.

```sh
export GOOGLE_TRAINEE_CALENDARS='{"1":"REPLACE_WITH_FIRST_ID@group.calendar.google.com","2":"REPLACE_WITH_SECOND_ID@group.calendar.google.com"}'
python app.py
```

The keys are SQLite driver IDs. Run `sqlite3 dual_vae_scenario.sqlite 'SELECT id, name FROM driver ORDER BY id;'` to look them up. Sign in as the corresponding trainee and choose **Sync my bookings**. The app publishes that trainee’s booked sessions from the attendance snapshot onward. Run sync again after an approved schedule change to remove cancelled bookings and publish their replacements. Synced events include the course and Dubai session times. Existing sign-in uses the project account, and the server handles Google authorization. Keep each sandbox calendar assigned to the same trainee for the life of the demo. If you change an assignment, remove the old events from the previous sandbox calendar.

## Groq (free hosted LLM)

The planner agent can use Groq's free tier instead of a paid or self-hosted model. Create a key at console.groq.com (no card needed) and set it on the service:

```sh
GROQ_API_KEY=<your Groq key>
GROQ_MODEL=openai/gpt-oss-20b   # optional; gpt-oss models support strict JSON-schema output on Groq
```

Mode priority is Ollama, then Groq, then OpenAI, then the offline sampler. In Groq mode, `ChatGroq` selects plan actions with strict structured output, and the top-ranked alert and forecast messages are worded through Groq's OpenAI-compatible endpoint. Nothing is sent to OpenAI. Groq mode is tuned for the free tier's tokens-per-minute limit. It sends 16 choices instead of 48 as compact JSON without raw action IDs, uses `reasoning_effort="low"` for gpt-oss models, and gives the run a 150-second budget. On a 429 it waits for Groq's `retry-after` delay (logged as `rate_limited`) and tries again, up to three times. If the time budget runs out, it ranks the candidates that already passed, records a `provider_error` decision and marks the trace **degraded** in the Observability tab. Each Generate options run makes one model call per sample plus one alert call.

In every LLM mode, the model's selection is repaired before validation. Repeated drivers and choices that would push the group-burden gap over 0.25 are dropped and logged as `selection_repaired`, and the hard-constraint checker still validates the rest.

## Ollama on Render

The planner uses Qwen2.5 7B when `OLLAMA_BASE_URL` is set. Ollama takes precedence over OpenAI for plan selection. Trainer alerts use verified templates in Ollama mode, and the existing OpenAI setting can still serve the separate forecast-draft feature.

1. In Render, create a Docker **Private Service** in the same workspace and region as the training app. Use this repository, the same branch as the training app, and `./Dockerfile.ollama` as the Dockerfile path. Start with at least 8 GB RAM for the model and context. CPU inference speed depends on the selected instance.
2. Attach a persistent disk at `/var/data` with room for the model, such as 10 GB. The service downloads the model on the first boot and reuses the files on future restarts. Wait for the download to complete in the private service logs.
3. Copy the private service's internal hostname and port from Render. On the **existing training web service**, set `OLLAMA_BASE_URL=http://<internal-hostname>:11434` and redeploy. The model defaults to `qwen2.5:7b`; if you override `OLLAMA_MODEL`, set the same value on both services.
4. In a scenario with forecast shortfalls, open the planner, confirm it shows **Ollama**, and generate two candidates. Review the model and constraint results before approving a plan.

For local use, keep Ollama running, run `ollama pull qwen2.5:7b`, and launch the training app with `OLLAMA_BASE_URL=http://127.0.0.1:11434`.

## Agent observability (LangChain + LangSmith)

The admin **Observability** tab shows how the planner agent behaves. Each **Generate options** run passes a LangChain callback handler (`observability.TraceRecorder`) to the LangGraph `invoke` config. LangChain propagates it into the select, validate and rank nodes, the router, and every ChatOllama or ChatOpenAI call, so the app records:

- run duration, agent backend and model, valid and rejected candidates, and status (`ok`, `degraded` when a model call failed, or `error`)
- every node and model call as a span with start offset, latency, token usage and errors
- summary figures over the last 100 runs: p50 and p95 run and model-call latency, model error rate, total tokens and candidate pass rate

Traces are stored in the `agent_trace` and `agent_span` SQLite tables, so the panel works with no external service. To also export the same run tree to LangSmith, set these on the service and restart:

```sh
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=<your LangSmith key>
LANGSMITH_PROJECT=driver-training-agent   # optional, defaults to "default"
```

Runs are tagged `planner` plus the backend, named `training-redistribution-agent`, and carry `app_run_id`, cutoff, model and sample count as metadata. When LangSmith is on, each recent run in the panel links to its LangSmith trace. The panel reports whether tracing is active but never shows the key.

## Planner sampling and the fairness rule

The action catalog applies the checker's driver rules (shift buffer and booking overlap) to new-session windows as well as to seats. Before sampling, the planner drops drivers whose single change would already breach the 0.25 group-burden limit. The offline sampler also adds drivers one at a time while the cumulative gap stays within the limit, and never puts one trainer in two overlapping new classes. The checker still validates every candidate. These steps stop the sampler from spending draws on plans the rules will reject. On the packaged scenario, offline runs went from 2 of 48 valid candidates to 48 of 48. The `ranked` decision records the catalog size and the burden-feasible subset.

## Tracking and constraints

Open **Training calendar** to browse the saved schedule by month or year. Select a day to see sessions, trainers and available seats. From the attendance snapshot onward, **Review in planner** sets that day as the redistribution review date. Trainers see their assigned classes, and trainees see their own sessions and attendance.

**Tracking Engine** reads from top to bottom:

1. **Where things stand:** the year's target, completed hours, hours against target pace, the year-end forecast (or booked coverage without Moirai) and how many drivers need attention.
2. **Progress against the annual target:** a running total against target pace, with a marker at the last recorded day and the forecast to year end.
3. **Drivers needing attention:** every driver-course target with a status (*Complete*, *On track*, *At risk* if short by up to one 2-hour session, *Off track* if short by more), a progress bar with a pace marker, hours still needed and roughly how many extra sessions to book. Select a name to focus the page on that driver.
4. **Monthly detail** (folded): completed against booked hours per month for the review year.
5. **Moirai vs simple baseline** (folded) and **How these numbers are worked out**.

The Driver and Course filters apply to every section. "Still needed" adds up each target's own shortfall, so drivers ahead of target don't hide drivers behind it. Status, pace and sessions to book are calculated in `engine.progress_status` and checked in `test_tracking.py`. Completed hours stop at the attendance snapshot. Annual targets reset in January, while the rolling 90-day attendance estimate can use observations from the previous year.

The selected review date is the beginning of the day. Observed hours are capped at the attendance snapshot. Moirai uses up to the review date or snapshot, whichever comes first, and needs 16 weekly bins with at least four observed weeks. Its four pooled weekly P50 rates weight individual booked hours by session date. The fourth weekly rate is carried forward as an explicit assumption for bookings beyond the model horizon. Predicted year-end hours equal completed hours plus these expected booked hours. Training targets accrue linearly across the year, and a positive difference between the full target and predicted completion flags risk. Historical views approximate bookings using the recorded roster because booking creation timestamps are unavailable.

### Forecast messages

In **Tracking Engine**, select a driver and click **Draft trainee forecast message** to summarize all their courses for the review date. Trainees can choose **Generate forecast message** to see their own outlook at the attendance snapshot. After **Compare forecasts**, admins can choose **Draft team forecast message** for the four-week Moirai comparison.

Set `OPENAI_API_KEY` in the local app environment to enable LLM-assisted drafts. The model chooses wording from approved options using forecast evidence. The app inserts the computed hours and attendance ranges itself. Each response displays its source and falls back to a template when the key is missing or the provider fails. Drafts appear in the app for review.

Candidates can book a spare seat, shift an existing booking into a less occupied class, or create a two-hour session in a qualified trainer's unused window. On first launch the application adds synthetic Wednesday reserve availability. Every trial uses a rollback savepoint. Validators resolve database IDs and enforce year, course, capacity, trainer availability, trainer and driver overlap constraints, and a two-hour buffer around driver shifts. A move must reduce the occupancy difference. One driver can receive at most one change per candidate. Approval revalidates the plan inside a SQLite write transaction.

The fairness metric is the difference between the highest and lowest **accepted changes per roster member** in each shift group and nationality group, including the candidate. Each year's burden is tracked separately. A maximum gap of 0.25 is a configurable research assumption in engine.py. The score equals Moirai-projected net hours recovered + 0.30 × balancing moves − 0.15 × added sessions − maximum burden gap. A moved booking contributes the destination's expected hours minus the source's expected hours. Approval reconfirms the Moirai rates used to score the draft, so plans created before this update need to be generated again.

## Verification and audit

See the [technical report](TECHNICAL_REPORT.md) and [Responsible AI evaluation](RESPONSIBLE_AI_REPORT.md) for the requirements and test evidence.

```sh
python3 -m unittest -v
```

Run `python3 evaluate_responsible_ai.py` to regenerate `responsible_ai_evaluation.json` (randomized catch rate over 14 injection categories, valid-action false rejections and a fairness ablation).

`test_observability.py` checks that a planner run records the graph, node and model-call spans, that failed runs are saved with their error, that the LangSmith status never exposes the key, and that only admins can reach the panel's API.

Tests cover reproducible generation, the forecast calculation, fabricated references, capacity, rest, fairness, load-balancing moves, approval idempotence, the dashboard handlers and calendar conflict retries. External provider tests use controlled responses. Six injected invalid references cover driver, slot, trainer, course, window and move source. This test suite measures detection on those examples only.

The admin **Agent Log** shows model selections, constraint results, ranked candidates, manual overrides, participant responses and calendar application. Use **Load older entries** to browse the active scenario’s log. The same records are available in the SQLite `decision` table.

## Source map

| File | Responsibility |
| --- | --- |
| simulate.py / attendance_stream.py | Seeded scenario generation and chronological replay |
| engine.py | Forecasting, constrained action catalog, validation, scoring and burden |
| planner.py | Multi-sample proposals, feedback, alerts and approval |
| plan_reviews.py | Scoped proposal reviews and manual plan revisions |
| integrations.py | Groq/OpenAI JSON helper and Google Calendar HTTP adapters |
| app.py / dashboard.html | Local API and trainer workbench |
| observability.py | LangChain trace recorder, LangSmith status and the Observability panel API |
| reschedule.py | Trainer fall-out, make-up classes and audited trainee rebooking |
| evaluate_responsible_ai.py | Randomized catch-rate, false-rejection and fairness-ablation evaluation |
| test_project.py | Repeatable checks using isolated copies of the database |

## Two-field roster VAE

The original roster-only example is vae_scenario.sqlite, the included seed-42 VAE scenario. driver_training.sqlite preserves the earlier baseline used by the original regression tests. The simulator now draws each driver’s shift and nationality from the trained decoder. Sessions, targets and attendance retain their procedural generators. Driver names and IDs are assigned after sampling.

Install NumPy with `python3 -m pip install numpy` in your virtual environment. Run `python3 roster_vae.py` to retrain and regenerate roster_weights.npz and roster_evaluation.json. Run `python3 simulate.py another.sqlite --seed 74` for another full scenario using the bundled weights.

The reference generator shuffles five equally represented nationalities across alternating day/night shifts. Split seeds 0–79, 80–89 and 90–99 provide training, validation and held-out rosters. The encoder uses seven one-hot inputs, 32 hidden units and a two-dimensional Gaussian latent space. Separate decoder softmax heads predict shift and nationality. Training uses Adam, learning rate 0.001, batch size 64 and 50 epochs, retaining the checkpoint with the lowest validation loss. The evaluation compares 400 raw decoder samples with 400 held-out profiles before quotas. In operational rosters, rejection sampling enforces exactly 20 drivers per shift. Nationality counts vary. Shift times follow each sampled shift label.

## Local VAE generation lab

Open the admin **VAE Generator**, enter any seed from 0 to 4294967295 or click **Random seed**, and select **Routine**, **Stress** or **None**. **Generate & activate** saves the generated roster, annual targets, class calendar, trainee assignments and observed attendance. Refresh an existing trainer or trainee workspace to see the active classes. Seed, profile and attendance snapshot identify a saved scenario. Selecting the same inputs reopens that scenario with its saved changes. **Restore original scenario** switches back to the original database. The admin lab also shows the decoder inputs and generated roster. Each fresh two-year scenario has 40 drivers and 48 course blocks, with four sessions per block across two weekdays. Generating the same seed after upgrading creates a new scenario with the spread-out layout.

Run `python3 calendar_vae.py` to retrain the calendar VAE. It learns from 80 synthetic years, selects weights on 10 validation years and compares its raw samples against 10 held-out years. The VAE samples a weekday and selects one of each course's two eligible weeks as the reference date. The scheduler alternates Defensive driving and Hazard response across four teaching weeks, switching which course starts each month. Each date has two trainer sessions. The calendar starts on the first weekday of January and ends on the last weekday of December. The lab shows the sampled reference date and both scheduled dates.

## Local sign-in

Run `python3 app.py` and sign in at http://127.0.0.1:8765/ with a local username and password.
Select **Login as admin** in the top-left corner and use the local demo credentials `admin / admin`.
Trainer and trainee accounts use the corresponding account type on the login page. On startup, new trainer and trainee credentials
are exported to a local `.logins.csv` file next to the selected database. Keep this file private.

Admins access all four dashboard tabs, approve plans and manage calendar sync. Trainers have a read-only teaching calendar with their own session rosters. Trainees see their own bookings, attendance and annual progress. Calendar publishing still uses the dedicated sandbox credentials described above. Login credentials are separate. The server is intended for loopback HTTP and uses eight-hour server-side sessions.

## Moirai 2.0 attendance forecasting

In the local admin dashboard, open **Tracking Engine → Moirai 2.0 attendance forecast**. Set a review date on or before the attendance snapshot, then select **Compare forecasts**. The four-week comparison shows P10, P50, and P90 attendance rates alongside projected hours from the rolling attendance baseline. Weeks without observations are masked in the Moirai input. The baseline is retained for comparison and evaluation.

For a fine-tuned run, stop the local app and train the pretrained output head in the Moirai environment. The transformer stays frozen. Training uses quantile pinball loss and selects the best checkpoint using chronological validation. The command reports attendance-rate MAE and completed-hours MAE on the held-out interval for the pooled rolling baseline, zero-shot Moirai, and the fine-tuned head.

```sh
python train_moirai.py --db dual_vae_scenario.sqlite --snapshot 2026-11-26
MOIRAI_HEAD=moirai_checkpoints/attendance.safetensors python app.py
```

Checkpoints are saved locally. When the forecast's attendance cutoff predates the training and validation cutoff, the app uses zero-shot forecasts to avoid leaking later observations. The [checkpoint model card](https://huggingface.co/Salesforce/moirai-2.0-R-small) lists the weights under CC BY-NC 4.0.

## Hosted synthetic preview

The Vercel preview generates a seed-42 SQLite scenario in temporary storage and provides role, VAE, calendar, and observed tracking views. Activated seeds in this preview use temporary storage tied to the browser session. The local app runs Moirai, generates and approves redistribution plans, drafts forecast messages, and syncs to Google Calendar.

## Full deployment on f437.xyz

Deploy one Docker web service from this directory, with a persistent volume writable at `/data` and `/healthz` as the health check. The image exposes the deployment platform's `PORT` (10000 by default). The base database, generated scenario databases and downloaded Moirai weights are stored on the volume. Set `TRAINING_ADMIN_PASSWORD` to a strong password of at least 16 characters in the host's secret settings. The image initializes a synthetic database on first boot. It bootstraps just the administrator account, then keeps the trainer and trainee accounts that you provision on the volume. Set the Google Calendar settings and `OPENAI_API_KEY` on the service when you need live sync and LLM-assisted drafts.

On Render's free plan there is no persistent disk, so `/data` is temporary. The database, admin sessions, provisioned portal accounts, planner runs and traces are recreated from seed 42 after every deploy and after each 15-minute idle spin-down, and Moirai weights are downloaded again. For a demo, run the whole flow in one session. To keep data, move the service to a paid plan and attach a disk at `/data`.

| Address | Workspace |
| --- | --- |
| `admin.f437.xyz` | Moirai tracking, redistribution, and approval |
| `portal.f437.xyz` | Training Portal. Trainers see their teaching calendar and rosters. Trainees see their own calendar, progress, forecast drafts, and sandbox sync. |

Add both domains to the same deployed service and copy the exact DNS record values it displays into the GoDaddy DNS zone for `f437.xyz`. Check that HTTPS shows the matching sign-in on each address. Select **Trainer** or **Trainee** in the Training Portal and sign in with an account of that type. Admin sessions are scoped to the separate admin hostname.

On an existing deployment, verify `portal.f437.xyz` in Render after saving its `portal` CNAME in GoDaddy. The old `trainer.f437.xyz` and `trainee.f437.xyz` addresses redirect to the Training Portal if their DNS records and custom domain assignments are retained. Users sign in on the new hostname with their existing credentials.

Run these inside the deployed service to create or reset individual portal accounts. The numbers are roster IDs. Each command prompts for a password without echoing it.

```sh
python production.py account trainer 1 trainer1
python production.py account trainee 1 trainee1
```
