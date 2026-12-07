from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from attendance_stream import stream
from engine import connect
from simulate import SNAPSHOT, generate, validate_schedule


class DisruptionScenarios(unittest.TestCase):
    def test_paired_scenarios_keep_schedule_and_future_bookings(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            databases = []
            for index, disruption_seed in enumerate((None, 7, 7, 8)):
                path = Path(directory) / f'{index}.sqlite'
                profile = 'stress' if disruption_seed is not None else None
                generate(path, 2026, 1, 42, SNAPSHOT, demo_logins=False,
                         disruptions=profile, disruption_seed=disruption_seed, demo_fallout=False)
                databases.append(stack.enter_context(closing(connect(path))))
            baseline, stressed, replay, different = databases
            for table in ('driver', 'target', 'session'):
                query = f'SELECT * FROM {table} ORDER BY rowid'
                self.assertEqual(baseline.execute(query).fetchall(), stressed.execute(query).fetchall())
            future = """SELECT a.* FROM attendance a JOIN session s ON s.id=a.session_id
                        WHERE s.start>=? ORDER BY a.session_id,a.driver_id"""
            args = (SNAPSHOT.isoformat(),)
            self.assertEqual(baseline.execute(future,args).fetchall(), stressed.execute(future,args).fetchall())
            self.assertTrue(all(row['status']=='booked' for row in stressed.execute(future,args)))
            episodes = 'SELECT * FROM disruption ORDER BY id'
            self.assertEqual(stressed.execute(episodes).fetchall(), replay.execute(episodes).fetchall())
            self.assertNotEqual(stressed.execute(episodes).fetchall(), different.execute(episodes).fetchall())
            self.assertFalse(stressed.execute("""SELECT 1 FROM disruption
                WHERE known_day>start_day OR start_day>=end_day OR end_day>? OR end_day>expected_end_day
                   OR return_known_day>=end_day""",
                (SNAPSHOT.isoformat(),)).fetchall())
            self.assertEqual({row[0] for row in stressed.execute('SELECT DISTINCT cause FROM disruption')},
                             {'site_closure', 'leave', 'illness'})
            self.assertGreater(stressed.execute("SELECT count(*) FROM disruption WHERE extension>0").fetchone()[0], 0)
            self.assertGreater(stressed.execute("""SELECT count(*) FROM disruption
                WHERE return_known_day IS NOT NULL AND end_day<expected_end_day""").fetchone()[0], 0)
            baseline_events = {(row['driver_id'],row['session_id']):row['status'] for row in stream(baseline)}
            events = list(stream(stressed))
            self.assertEqual(events,list(stream(replay)))
            self.assertEqual([row['observed_at'] for row in events], sorted(row['observed_at'] for row in events))
            self.assertTrue(any(event.get('disruption') in ('site_closure','trainer_unavailable')
                                for event in events))
            for impact in stressed.execute('SELECT * FROM disruption_impact'):
                self.assertEqual(impact['baseline_status'], baseline_events[impact['driver_id'],impact['session_id']])
            self.assertTrue(all(event['status']=='cancelled' for event in events
                                if event.get('disruption') in ('site_closure','trainer_unavailable')))
            self.assertFalse(stressed.execute('PRAGMA foreign_key_check').fetchall())
            validate_schedule(stressed)
