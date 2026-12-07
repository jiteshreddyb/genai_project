import math
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import Handler
from engine import connect, init, tracking
from forecast_messages import moirai_message
from moirai_forecast import CONTEXT, HORIZON, WEEK, attendance_weeks, project
from simulate import SNAPSHOT, generate
from train_moirai import baseline_rates, measure, split_windows


class Moirai(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.db_path = Path(directory.name) / 'scenario.sqlite'
        generate(cls.db_path, 2026, 2, 42, SNAPSHOT)
        with closing(connect(cls.db_path)) as db:
            init(db)

    def request(self, query='', user='admin'):
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(db_path=self.db_path, snapshot=SNAPSHOT.isoformat())
        handler.path = '/api/moirai' + query
        handler.identity = lambda: {'role': user} if user else None
        handler.send = lambda code, value: (code, value)
        return handler.do_GET()

    def test_weekly_labels_and_chronological_holdouts(self):
        with closing(connect(self.db_path)) as db:
            weeks = attendance_weeks(db, SNAPSHOT)
            observed = db.execute("""SELECT count(*) FROM attendance a JOIN session s ON s.id=a.session_id
                WHERE a.status IN ('present','absent','cancelled') AND s.start>=? AND s.start<?""",
                (weeks[0].start.isoformat(), SNAPSHOT.isoformat())).fetchone()[0]
        self.assertEqual(sum(week.observed for week in weeks), observed)
        self.assertEqual(weeks[-1].start + WEEK, SNAPSHOT)
        self.assertTrue(any(math.isnan(week.rate) for week in weeks))
        train, validation, test, trained_through = split_windows(weeks)
        for windows in (train, validation, test):
            for history, future in windows:
                self.assertEqual((len(history), len(future)), (CONTEXT, HORIZON))
                self.assertEqual(history[-1].start + WEEK, future[0].start)
                self.assertTrue(any(week.observed for week in future))
        self.assertLess(train[-1][1][-1].start, validation[0][1][0].start)
        self.assertLess(validation[-1][1][-1].start, trained_through)
        self.assertLessEqual(trained_through, test[0][1][0].start)
        self.assertGreater(measure(test, baseline_rates(test))['observed_weeks'], 0)

    def test_admin_comparison_returns_four_week_projection(self):
        with patch('moirai_forecast.configured_forecaster', return_value=(object(), 'Zero-shot', None, None)), \
             patch('moirai_forecast.predict_rates', return_value=[[[0.5]*4, [0.7]*4, [0.9]*4]]) as predict:
            code, data = self.request()
        self.assertEqual(code, 200)
        self.assertEqual(data['variant'], 'Zero-shot')
        self.assertEqual(len(predict.call_args.args[1][0]), CONTEXT)
        self.assertEqual(len(data['weeks']), HORIZON)
        self.assertGreater(sum(week['booked_hours'] for week in data['weeks']), 0)
        for index, week in enumerate(data['weeks']):
            self.assertEqual(date.fromisoformat(week['start']), SNAPSHOT + index * WEEK)
            self.assertAlmostEqual(week['moirai_hours'], week['booked_hours'] * 0.7)

    def test_private_and_validated_inputs(self):
        self.assertEqual(self.request(user=None)[0], 401)
        self.assertEqual(self.request(user='trainer')[0], 403)
        self.assertEqual(self.request('?date=2026-01-01')[0], 503)
        self.assertEqual(self.request('?date=2027-01-01')[0], 400)
        with patch('moirai_forecast.configured_forecaster', side_effect=RuntimeError('Install model runtime')):
            self.assertEqual(self.request(), (503, {'error': 'Install model runtime'}))

    def test_later_review_projects_from_snapshot_and_uses_rate_at_booking_date(self):
        review = SNAPSHOT + WEEK
        rates = [0.2, 0.4, 0.6, 0.8]
        with patch('moirai_forecast.configured_forecaster', return_value=(object(), 'Zero-shot', None, None)) as configure, \
             patch('moirai_forecast.predict_rates', return_value=[[rates, rates, rates]]), closing(connect(self.db_path)) as db:
            projection = project(db, review, SNAPSHOT)
            at_snapshot, _ = tracking(db, SNAPSHOT.isoformat(), projection)
            later, curve = tracking(db, review.isoformat(), projection)
        self.assertEqual(configure.call_args.args[0], SNAPSHOT)
        self.assertEqual(projection.rate_on(SNAPSHOT + 9 * WEEK), 0.8)
        self.assertTrue(any(abs(row['forecast'] - row['actual'] - row['booked'] * 0.4) > .01
                            for row in later if row['booked'] > 0))
        self.assertEqual([row['forecast'] for row in at_snapshot], [row['forecast'] for row in later])
        self.assertIsNone(next(row['actual'] for row in curve if row['day'] == review.isoformat()))

    def test_team_message_uses_calculated_forecast(self):
        comparison = dict(date='2026-11-26', variant='Zero-shot', weeks=[
            dict(start='2026-11-26', booked_hours=80, baseline_hours=64, moirai_hours=60,
                 p10=.50, p50=.75, p90=.90),
        ])
        with patch.dict('os.environ',OPENAI_API_KEY='test'), patch('forecast_messages.model') as model:
            model.return_value = {'opener':'Guaranteed 100% attendance.'}
            fallback = moirai_message(comparison)
            model.return_value = {'opener':'The next four weeks of training have an updated attendance forecast.'}
            generated = moirai_message(comparison)
        self.assertIn('Template',fallback['source'])
        self.assertNotIn('Guaranteed',fallback['message'])
        self.assertEqual(generated['source'],'OpenAI')
        self.assertIn('60 h projected by Moirai',generated['message'])
        self.assertIn('50% / 75% / 90%',generated['message'])
