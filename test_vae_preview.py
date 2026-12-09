import unittest
import tempfile
from collections import defaultdict
from datetime import date
from pathlib import Path
from calendar_vae import blocks
from simulate import generate,SNAPSHOT
from app import Handler,ROOT
from engine import connect

class Preview(unittest.TestCase):
    def preview(self,seed):
        h=Handler.__new__(Handler)
        h.path=f'/api/vae?seed={seed}'
        h.send=lambda code,value:(code,value)
        return h.admin_get()

    def test_seed_matches_calendar_and_drivers(self):
        code,data=self.preview(42)
        self.assertEqual(code,200)
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        path=Path(temp.name)/'seed42.sqlite'
        generate(path,2026,2,42,SNAPSHOT, demo_fallout=False)
        db=connect(path)
        try:
            self.assertEqual([(d['id'],d['shift'],d['nationality']) for d in data['drivers']],
                             [tuple(r) for r in db.execute('select id,shift_group,nationality from driver order by id')])
            self.assertEqual(len(data['sessions']),192)
            months = defaultdict(lambda: defaultdict(list))
            for slot in data['sessions']:
                day = date.fromisoformat(slot['start'][:10])
                self.assertLess(day.weekday(), 5)
                months[day.year, day.month][day].append(slot['course_id'])
            self.assertEqual(len(months), 24)
            for (_, month), dates in months.items():
                first = 1 if month % 2 else 2
                self.assertEqual([dates[day] for day in sorted(dates)], [[first]*2, [3-first]*2]*2)
                for week, day in enumerate(sorted(dates)):
                    self.assertEqual(min((day.day-1)//7, 3), week)
            self.assertEqual([(s['trainer_id'],s['course_id'],s['start'],s['end'],s['capacity']) for s in data['sessions']],
                             [tuple(r) for r in db.execute('select trainer_id,course_id,start,end,capacity from session order by start,trainer_id')])
        finally:db.close()
        other=self.preview(43)[1]
        self.assertNotEqual(data['drivers'],other['drivers'])
        self.assertNotEqual(data['blocks'],other['blocks'])
        self.assertEqual(self.preview(-1)[0],400)

    def test_weekend_boundaries_move_to_weekdays(self):
        dates=[date.fromisoformat(block['date']) for block in blocks(2022,42)]
        self.assertEqual(len(set(dates)),24)
        self.assertEqual((dates[0],dates[-1]),(date(2022,1,3),date(2022,12,30)))
        self.assertTrue(all(day.weekday()<5 for day in dates))
