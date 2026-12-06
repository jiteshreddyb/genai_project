import unittest
import tempfile
from pathlib import Path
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
        generate(path,2026,2,42,SNAPSHOT)
        db=connect(path)
        try:
            self.assertEqual([(d['id'],d['shift'],d['nationality']) for d in data['drivers']],
                             [tuple(r) for r in db.execute('select id,shift_group,nationality from driver order by id')])
            self.assertEqual([(b['date'],b['course'],4) for b in data['blocks']],
                             [tuple(r) for r in db.execute('select date(start),course_id,count(*) from session group by 1,2 order by 1')])
        finally:db.close()
        other=self.preview(43)[1]
        self.assertNotEqual(data['drivers'],other['drivers'])
        self.assertNotEqual(data['blocks'],other['blocks'])
        self.assertEqual(self.preview(-1)[0],400)
