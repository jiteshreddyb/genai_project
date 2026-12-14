"""Tracking Engine: status rules, sessions to book, pace and monthly data."""
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

import engine
from moirai_forecast import Projection
from simulate import ROOT

DAY = '2026-11-26'


def row(**kw):
    base = dict(hours=20, actual=10, booked=0, gap=None, rate=None)
    base.update(kw)
    return base


class Status(unittest.TestCase):
    def test_rules(self):
        cases = [
            (row(actual=20, gap=0), 'complete', 0),
            (row(actual=21, gap=0), 'complete', 0),
            (row(actual=14, gap=0, rate=.7), 'on_track', 0),
            (row(actual=14, gap=1.5, rate=.75), 'at_risk', 1),   # 1.5 / (2 x .75) = 1 session
            (row(actual=14, gap=2.0, rate=.5), 'at_risk', 2),    # exactly one session short is still at risk
            (row(actual=10, gap=2.1, rate=.7), 'off_track', 2),
            (row(actual=6, gap=12, rate=.5), 'off_track', 12),
        ]
        for r, status, sessions in cases:
            with self.subTest(r=r):
                got = engine.progress_status(r)
                self.assertEqual((got['status'], got['sessions_needed']), (status, sessions))

    def test_bookings_basis_without_forecast(self):
        # No forecast: shortfall = target - completed - booked, and every booking counts in full.
        got = engine.progress_status(row(actual=12, booked=4, gap=None, rate=None))
        self.assertEqual((got['shortfall'], got['status'], got['sessions_needed']), (4, 'off_track', 2))
        self.assertEqual(engine.progress_status(row(actual=16, booked=4))['status'], 'on_track')


class Tracking(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'scenario.sqlite'
        with sqlite3.connect(path) as fixture:
            fixture.executescript((ROOT / 'rebuild.sql').read_text())
        fixture.close()
        self.db = engine.connect(path); self.addCleanup(self.db.close); engine.init(self.db)
        self.projection = Projection(date.fromisoformat(DAY), ((.5,) * 4, (.7,) * 4, (.9,) * 4), 'Zero-shot')

    def test_monthly_rows_add_up_and_follow_the_cutoff(self):
        for kw in (dict(projection=self.projection), dict(observed_only=True)):
            with self.subTest(kw=list(kw)):
                targets, _ = engine.tracking(self.db, DAY, **kw)
                for t in targets:
                    self.assertEqual(len(t['monthly']), 12)
                    self.assertAlmostEqual(sum(m['completed'] for m in t['monthly']), t['actual'])
                    self.assertAlmostEqual(sum(m['booked'] for m in t['monthly']), t['booked'])
                    # Nothing is completed after the snapshot month; nothing is booked before it.
                    self.assertTrue(all(m['completed'] == 0 for m in t['monthly'] if m['month'] > DAY[:7]))
                    self.assertTrue(all(m['booked'] == 0 for m in t['monthly'] if m['month'] < DAY[:7]))
                    if 'projection' in kw:
                        self.assertAlmostEqual(sum(m['expected'] for m in t['monthly']), t['forecast'] - t['actual'], places=1)
                    else:
                        self.assertTrue(all(m['expected'] is None for m in t['monthly']))

    def test_pace_status_and_planner_agree(self):
        targets, _ = engine.tracking(self.db, DAY, self.projection)
        fraction = (date(2026, 11, 26) - date(2026, 1, 1)).days / 365
        for t in targets:
            self.assertAlmostEqual(t['pace_to_date'], t['hours'] * fraction, places=1)
            self.assertEqual(t['shortfall'], t['gap'])
        # Every row the planner treats as short is flagged at risk or off track, and vice versa.
        short = {(t['driver_id'], t['course_id']) for t in engine.training_shortfalls(targets)}
        flagged = {(t['driver_id'], t['course_id']) for t in targets if t['status'] in ('at_risk', 'off_track')}
        self.assertEqual(short, flagged)


if __name__ == '__main__':
    unittest.main()
