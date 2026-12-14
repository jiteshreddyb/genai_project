# Responsible AI Statement

Dynamic Training Efficiency & Smart Calendar Optimiser. All data in this project is synthetic.

## 1. Purpose and scope

The system forecasts which drivers will miss their annual training hours, proposes schedule changes,
and publishes approved changes to a sandbox calendar. It supports a human administrator; it does not
make employment, pay or disciplinary decisions. It must not be used on real employee data without a
privacy assessment, consultation with the people affected and a review of the fairness definition below.

## 2. Human oversight

- Plans are proposals. Nothing is committed until an administrator selects **Accept option**.
- Approval revalidates the plan inside a database write transaction, so a stale or invalid plan is refused.
- Calendar publishing is a separate administrator action, written only to a dedicated sandbox calendar
  (the primary calendar is refused in `integrations.py`).
- When a trainer falls out, trainees are notified and choose their own replacement slot from a list
  of valid options; the system does not move them silently.

## 3. Data and privacy

- Drivers, trainers, attendance and calendars are generated from seeds. Real names, emails and
  locations are not used.
- Live model mode sends only synthetic evidence to the provider. If a third-party provider is used,
  its terms apply to that data. Real personal data must not be sent to any provider.
- API keys and Google tokens are read from environment variables and are never committed.
- Generated login files (`*.logins.csv`) contain plaintext demo passwords and are excluded from git.

## 4. Fairness

- **What is measured:** the gap between the highest and lowest number of accepted plan changes per
  roster member across shift groups and nationality groups, tracked separately for each year. A plan
  is penalised in its score for a larger gap, and the limit is configurable (0.25 in `engine.py`).
- **Intersections:** the same gap is also computed for each shift × nationality cell (ten cells of about
  four drivers). Cells are small, so one change is already 0.25 per driver; their separate limit is 0.5
  (`INTERSECTION_LIMIT` in `engine.py`). A plan that breaches either limit is rejected.
- **What it is not:** this measures how the burden of rescheduling is spread. It does not measure
  equality of outcomes such as hours completed, and the weights are design choices, not established
  standards.
- **Fall-out rebooking is first come, first served.** Trainees who respond first get the nearest
  slots. A make-up class is opened so everyone affected has a seat, but responsiveness can still
  advantage some people. This should be reviewed before any real use.

## 5. Transparency and explainability

- The baseline forecast is interpretable: expected hours equal completed hours plus booked hours
  weighted by recent attendance, `(present + 2) / (observed + 3)` over the previous 90 days.
- The dashboard shows whether planning ran in offline sampler mode or live model mode.
- The dashboard includes a comparison of Moirai forecasts with the baseline forecast.
- Each trainee notice states the reason for the change and the facts behind every offered slot:
  date, trainer, seats left and the year the hours count toward.

## 6. Safety, robustness and grounding

- A language model never writes to the database. It selects indices into a bounded evidence set and
  the backend inserts verified names and numbers, so it cannot invent drivers, trainers or sessions.
- Every candidate is checked against hard constraints before it is shown: year, course, capacity,
  trainer availability, trainer and driver overlaps, and a two-hour buffer around driver shifts.
- Slots offered after a cancellation follow the same kinds of rules and are revalidated at the moment
  of booking, so two trainees cannot take the last seat.
- Tests inject invalid references (driver, slot, trainer, course, window, move source) and confirm
  they are rejected. `evaluate_responsible_ai.py` extends this to 2,680 randomized injections in
  14 categories across five scenarios (all rejected). This shows detection of those error classes,
  not real provider error rates.
- `test_reschedule.py` regenerates scenarios with several seeds and checks notices, slot validity,
  capacity and safe rebooking.

## 7. Accountability and audit

- Model selections, rejected candidates, validation reasons, approvals, sync results and failures are
  recorded in the `decision` table and shown in Decision history.
- The log is editable by anyone with database write access, so it supports review but is not a
  tamper-proof record.
- Fall-out cancellations and rebookings are stored in `session_cancellation` and `reschedule_notice`,
  and each one is also written to the `decision` log (`fallout_cancel`, `fallout_rebook`).

## 8. Security

- Individual logins use salted PBKDF2-SHA256 hashes. Sessions are server-side, last eight hours and
  use HttpOnly, SameSite=Lax cookies.
- `admin` / `admin` is a demo credential and must be changed or removed outside local demos.
- Failed logins are delayed by half a second. There is no account lockout or rate limit.
- The server is built for loopback HTTP and should not be exposed to a network without TLS.
- Role checks restrict trainees and trainers to their own data and reserve planning and sync
  routes for administrators.

## 9. Known limitations and next steps

| Limitation | Planned mitigation |
| --- | --- |
| Demo passwords in a plaintext CSV | Hand out once, delete the file, keep `*.logins.csv` in `.gitignore` |
| `admin` / `admin` | Replace with a generated password for any shared deployment |
| No login rate limit or lockout | Add a per-username attempt counter |
| Fairness covers burden, not outcomes | Report completed-hours gaps by group alongside burden |
| Synthetic data only | Privacy and fairness review before any real data |
| Forecasts can be wrong | Keep the human approval step; show uncertainty |
| Detection evidence uses synthetic injections | Randomized 14-category harness (`evaluate_responsible_ai.py`, 2,680 cases); add captured real-provider outputs |
