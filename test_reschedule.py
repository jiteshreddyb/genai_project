"""Run with: python3 -m unittest -v test_reschedule

Regenerates full scenarios with several seeds (the same call a rerun makes) and checks that each
one has a fall-out, every affected trainee is notified with at least one valid alternative,
and that rebooking is safe.
"""
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import reschedule
import simulate

CUTOFF = '2026-11-26'
SEEDS = (42, 73, 101)


_ROOT = None
_BASE = {}


def setUpModule():
    global _ROOT
    _ROOT = tempfile.mkdtemp()


def tearDownModule():
    shutil.rmtree(_ROOT, ignore_errors=True)


def base(seed):
    """Generate each seed once (the same call a rerun makes) and reuse it."""
    if seed not in _BASE:
        path = Path(_ROOT) / f'base_{seed}.sqlite'
        simulate.generate(path, 2026, 2, seed, date.fromisoformat(CUTOFF))
        _BASE[seed] = path
    return _BASE[seed]


@contextmanager
def scenario(seed):
    """A private copy of the generated scenario; the connection is always closed (needed on Windows)."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / 'work.sqlite'
        shutil.copy(base(seed), copy)
        db = sqlite3.connect(copy)
        try:
            yield db
        finally:
            db.close()


def used(db, sid):
    return db.execute("select count(*) from attendance where session_id=? and status!='cancelled'", (sid,)).fetchone()[0]


class Fallout(unittest.TestCase):
    def test_every_rerun_notifies_with_valid_options(self):
        for seed in SEEDS:
            with self.subTest(seed=seed), scenario(seed) as db:
                cancelled = db.execute('select session_id from session_cancellation').fetchall()
                self.assertEqual(len(cancelled), 1, 'each scenario should contain one fall-out')
                orig = db.execute('select course_id,start from session where id=?', (cancelled[0][0],)).fetchone()
                self.assertGreaterEqual(orig[1], CUTOFF)
                drivers = [r[0] for r in db.execute('select driver_id from reschedule_notice')]
                self.assertTrue(drivers, 'at least one trainee must be notified')
                for d in drivers:
                    notices = reschedule.notices_for(db, d, CUTOFF)
                    self.assertEqual(len(notices), 1)
                    options = notices[0]['options']
                    self.assertTrue(options, f'driver {d} has no alternative slot')
                    for o in options:
                        s = db.execute('select course_id,start,capacity from session where id=?', (o['session_id'],)).fetchone()
                        self.assertEqual(s[0], orig[0])
                        self.assertGreaterEqual(s[1][:4], orig[1][:4])
                        self.assertEqual(o['year'], s[1][:4])
                        self.assertGreater(s[1], CUTOFF)
                        self.assertLess(used(db, o['session_id']), s[2])
                        self.assertFalse(db.execute('select 1 from session_cancellation where session_id=?', (o['session_id'],)).fetchone())

    def test_makeup_class_opened(self):
        with scenario(42) as db:
            sid = db.execute('select session_id from session_cancellation').fetchone()[0]
            course, trainer, start = db.execute('select course_id,trainer_id,start from session where id=?', (sid,)).fetchone()
            riders = db.execute('select count(*) from reschedule_notice').fetchone()[0]
            made = db.execute('select id,trainer_id,capacity from session where course_id=? and start>? and id not in '
                              '(select session_id from attendance where status!=\'cancelled\') order by id desc', (course, start)).fetchall()
            self.assertTrue(made, 'a make-up class should exist')
            self.assertNotEqual(made[0][1], trainer)
            self.assertGreaterEqual(made[0][2], riders)

    def test_rebooking_is_safe(self):
        with scenario(42) as db:
            drivers = [r[0] for r in db.execute('select driver_id from reschedule_notice order by driver_id')]
            d, other = drivers[0], drivers[1]
            notice = reschedule.notices_for(db, d, CUTOFF)[0]
            slot = notice['options'][0]['session_id']
            with self.assertRaises(ValueError):          # someone else's notice
                reschedule.rebook(db, other, notice['id'], slot, CUTOFF)
            with self.assertRaises(ValueError):          # slot that was never offered
                reschedule.rebook(db, d, notice['id'], notice['session_id'], CUTOFF)
            reschedule.rebook(db, d, notice['id'], slot, CUTOFF)
            self.assertEqual(db.execute("select status from attendance where driver_id=? and session_id=?", (d, slot)).fetchone()[0], 'booked')
            self.assertEqual(reschedule.notices_for(db, d, CUTOFF), [])
            with self.assertRaises(ValueError):          # already used
                reschedule.rebook(db, d, notice['id'], slot, CUTOFF)

    def test_nobody_overfills_a_class(self):
        with scenario(42) as db:
            for d in [r[0] for r in db.execute('select driver_id from reschedule_notice order by driver_id')]:
                n = reschedule.notices_for(db, d, CUTOFF)[0]
                reschedule.rebook(db, d, n['id'], n['options'][0]['session_id'], CUTOFF)
            over = db.execute("""select s.id from session s where s.capacity<
                (select count(*) from attendance a where a.session_id=s.id and a.status!='cancelled')""").fetchall()
            self.assertEqual(over, [])
            self.assertEqual(db.execute("select count(*) from reschedule_notice where state='open'").fetchone()[0], 0)

    def test_seeding_twice_changes_nothing(self):
        with scenario(42) as db:
            before = db.execute('select count(*) from reschedule_notice').fetchone()[0]
            self.assertEqual(reschedule.seed_fallout(db, CUTOFF), [])
            self.assertEqual(db.execute('select count(*) from reschedule_notice').fetchone()[0], before)


if __name__ == '__main__':
    unittest.main()


class FalloutAudit(unittest.TestCase):
    def test_cancel_and_rebook_are_in_decision_log(self):
        with scenario(42) as db:
            sid = db.execute("""select s.id from session s where s.start>=? and s.id not in
                (select session_id from session_cancellation) and exists(select 1 from attendance a
                where a.session_id=s.id and a.status='booked') order by s.start limit 1""", (CUTOFF,)).fetchone()[0]
            riders = reschedule.cancel_session(db, sid, 'Trainer ill')
            self.assertTrue(riders)
            kind, detail = db.execute("select kind,detail from decision where kind='fallout_cancel' order by id desc").fetchone()
            self.assertIn(f'"session_id": {sid}', detail)
            notice = reschedule.notices_for(db, riders[0], CUTOFF)[0]
            new = notice['options'][0]['session_id']
            reschedule.rebook(db, riders[0], notice['id'], new, CUTOFF)
            detail = db.execute("select detail from decision where kind='fallout_rebook' order by id desc").fetchone()[0]
            self.assertIn(f'"to_session_id": {new}', detail)
