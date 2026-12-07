"""Moirai 2.0 forecasts for pooled weekly attendance and planning."""
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from hashlib import sha256
import math
import os
from pathlib import Path
from threading import Lock

from engine import tracking

MODEL_ID = 'Salesforce/moirai-2.0-R-small'
CONTEXT = 16
HORIZON = 4
QUANTILES = (0.1, 0.5, 0.9)
WEEK = timedelta(days=7)
INSTALL_HINT = 'Run the local app in the Python 3.11 environment from requirements-moirai.txt.'
INFERENCE_LOCK = Lock()


class ForecastUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Projection:
    anchor: date
    quantiles: tuple
    variant: str
    trained_through: str | None = None
    note: str | None = None

    def rates_on(self, day):
        day = date.fromisoformat(day) if isinstance(day, str) else day
        week = max(0, (day - self.anchor).days // WEEK.days)
        return tuple(level[min(week, HORIZON - 1)] for level in self.quantiles)

    def rate_on(self, day):
        return self.rates_on(day)[1]

    @property
    def metadata(self):
        return dict(model=MODEL_ID, variant=self.variant, anchor=self.anchor.isoformat(),
                    trained_through=self.trained_through, note=self.note)

    @property
    def key(self):
        return sha256(repr((MODEL_ID, self.variant, self.anchor, self.quantiles)).encode()).hexdigest()


@dataclass(frozen=True)
class AttendanceWeek:
    start: date
    present: int
    observed: int
    completed_hours: float
    observed_hours: float

    @property
    def rate(self):
        return self.present / self.observed if self.observed else math.nan


def attendance_weeks(db, cutoff):
    """Return complete seven-day bins ending at cutoff. Empty weeks are unobserved."""
    first_year = db.execute('SELECT min(year) FROM target').fetchone()[0]
    if first_year is None:
        return []
    elapsed = (cutoff - date(first_year, 1, 1)).days
    length = max(0, elapsed // 7)
    start = cutoff - length * WEEK
    counts = db.execute("""
        SELECT CAST((julianday(date(s.start))-julianday(?))/7 AS INTEGER) week,
               sum(a.status='present'), count(*),
               sum(CASE WHEN a.status='present' THEN (unixepoch(s.end)-unixepoch(s.start))/3600.0 ELSE 0 END),
               sum((unixepoch(s.end)-unixepoch(s.start))/3600.0)
        FROM session s JOIN attendance a ON a.session_id=s.id
        WHERE s.start>=? AND s.start<? AND a.status IN ('present','absent','cancelled')
        GROUP BY week
    """, (start.isoformat(), start.isoformat(), cutoff.isoformat()))
    by_week = {row[0]: tuple(row)[1:] for row in counts}
    return [AttendanceWeek(start + i * WEEK, *by_week.get(i, (0, 0, 0., 0.))) for i in range(length)]


def forecast_tensors(model, context):
    """Shared differentiable path for inference and fine-tuning."""
    import torch

    device = next(model.parameters()).device
    target = torch.as_tensor(context, dtype=torch.float32, device=device).unsqueeze(-1)
    observed = torch.isfinite(target)
    # History is a regular weekly grid. A missing observation is distinct from padding.
    pad = torch.zeros(target.shape[:2], device=device, dtype=torch.bool)
    return model(
        past_target=target.masked_fill(~observed, 0),
        past_observed_target=observed,
        past_is_pad=pad,
    )


@lru_cache(maxsize=3)
def load_forecaster(head_path=None, head_version=None, device='cpu'):
    try:
        from uni2ts.model.moirai2 import Moirai2Forecast, Moirai2Module
        from safetensors.torch import load_file
    except ImportError as err:
        raise RuntimeError(INSTALL_HINT) from err
    module = Moirai2Module.from_pretrained(MODEL_ID)
    if head_path:
        module.out_proj.load_state_dict(load_file(head_path, device='cpu'), strict=True)
    return Moirai2Forecast(
        module=module, prediction_length=HORIZON, context_length=CONTEXT, target_dim=1,
        feat_dynamic_real_dim=0, past_feat_dynamic_real_dim=0,
    ).to(device).eval()


def configured_forecaster(cutoff, path):
    if not path:
        return load_forecaster(), 'Zero-shot', None, None
    try:
        from safetensors import safe_open
    except ImportError as err:
        raise RuntimeError(INSTALL_HINT) from err
    head = Path(path).expanduser().resolve()
    version = head.stat().st_mtime_ns
    with safe_open(str(head), framework='pt', device='cpu') as checkpoint:
        metadata = checkpoint.metadata() or {}
    if (metadata.get('model_id'), metadata.get('context'), metadata.get('horizon')) != (
        MODEL_ID, str(CONTEXT), str(HORIZON)
    ):
        raise ValueError('The fine-tuned head does not match this Moirai model.')
    try:
        trained_through = date.fromisoformat(metadata.get('trained_through', ''))
    except ValueError as err:
        raise RuntimeError('The fine-tuned head is missing a valid training cutoff.') from err
    if cutoff < trained_through:
        return load_forecaster(), 'Zero-shot', trained_through.isoformat(), (
            'The fine-tuned checkpoint uses observations after this review date.'
        )
    return load_forecaster(str(head), version), 'Fine-tuned', trained_through.isoformat(), None


def predict_rates(model, week_rates):
    import torch

    with torch.inference_mode():
        output = forecast_tensors(model, week_rates)
        all_levels = list(model.module.quantile_levels)
        levels = [all_levels.index(quantile) for quantile in QUANTILES]
        # Enforce non-crossing display quantiles after clipping rates to [0, 1].
        values = output[:, levels, :].clamp(0, 1).sort(dim=1).values
        if not torch.isfinite(values).all():
            raise RuntimeError('Moirai returned a non-finite forecast.')
        return values.cpu().tolist()


@lru_cache(maxsize=32)
def context_quantiles(model, rates):
    forecasts = predict_rates(model, [[math.nan if value is None else value for value in rates]])[0]
    return tuple(tuple(round(value, 6) for value in level) for level in forecasts)


def project(db, review, snapshot):
    anchor = min(review, snapshot)
    context = attendance_weeks(db, anchor)[-CONTEXT:]
    if len(context) < CONTEXT or sum(week.observed > 0 for week in context) < 4:
        raise ForecastUnavailable(f'Moirai needs {CONTEXT} weeks of history with at least four observed weeks.')
    try:
        with INFERENCE_LOCK:
            model, variant, trained_through, note = configured_forecaster(anchor, os.environ.get('MOIRAI_HEAD'))
            quantiles = context_quantiles(model, tuple(week.rate if week.observed else None for week in context))
    except (RuntimeError, OSError, ImportError, ValueError) as err:
        raise ForecastUnavailable(str(err)) from err
    return Projection(anchor, quantiles, variant, trained_through, note)


def future_bookings(db, cutoff, snapshot):
    """Collect the same four weeks of bookings for both forecast methods."""
    rates = {(row['driver_id'], row['course_id']): row['rate']
             for row in tracking(db, cutoff.isoformat())[0]}
    bookings = [{'booked_hours': 0., 'baseline_hours': 0.} for _ in range(HORIZON)]
    for row in db.execute("""
        SELECT CAST((julianday(date(s.start))-julianday(?))/7 AS INTEGER) week,
               a.driver_id,s.course_id,(unixepoch(s.end)-unixepoch(s.start))/3600.0 hours
        FROM attendance a JOIN session s ON s.id=a.session_id
        WHERE s.start>=? AND s.start<? AND (? OR a.status='booked')
    """, (cutoff.isoformat(), cutoff.isoformat(), (cutoff + HORIZON * WEEK).isoformat(), cutoff < snapshot)):
        bucket = bookings[row['week']]
        bucket['booked_hours'] += row['hours']
        bucket['baseline_hours'] += row['hours'] * rates.get((row['driver_id'], row['course_id']), 2 / 3)
    return bookings


def compare(db, cutoff, snapshot, projection=None):
    if cutoff > snapshot:
        raise ValueError('Choose a review date on or before the attendance snapshot to compare forecasts.')
    projection = projection or project(db, cutoff, snapshot)
    bookings = future_bookings(db, cutoff, snapshot)
    forecast = []
    for i, booking in enumerate(bookings):
        start = cutoff + i * WEEK
        p10, p50, p90 = projection.rates_on(start)
        forecast.append(dict(
            start=start.isoformat(), p10=p10, p50=p50, p90=p90,
            **booking, moirai_hours=booking['booked_hours'] * p50,
        ))
    return dict(projection.metadata, date=cutoff.isoformat(), snapshot=snapshot.isoformat(), weeks=forecast)
