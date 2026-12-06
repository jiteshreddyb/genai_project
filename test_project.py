import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
import engine
import integrations
import planner
from simulate import generate,ROOT

class Workflow(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/'scenario.sqlite'
        with sqlite3.connect(self.path) as fixture:
            fixture.executescript((ROOT / 'rebuild.sql').read_text())
        fixture.close()
        self.db=engine.connect(self.path);self.addCleanup(self.db.close)
        engine.init(self.db);self.day='2026-11-26'
        self.targets,self.curve=engine.tracking(self.db,self.day)
        self.options=engine.catalog(self.db,self.day,self.targets)
    def trial(self,actions):
        self.db.execute('savepoint validation_trial')
        try:return engine.evaluate(self.db,actions,self.day,self.targets)
        finally:self.db.execute('rollback to validation_trial');self.db.execute('release validation_trial')
    def test_hallucinated_references(self):
        a=next(a for a in self.options if 'trainer' in a)
        for bad in [dict(a,driver=-10),dict(driver=a['driver'],slot=99999),dict(a,trainer=-1),dict(a,course=-2),dict(a,start='2026-12-32'),dict(driver=a['driver'],slot=89,**{'from':-5})]:
            with self.subTest(bad=bad),self.assertRaises(engine.Invalid):self.trial([bad])
    def test_shift_capacity_fairness(self):
        a=next(a for a in self.options if 'trainer' in a)
        with self.db:self.db.execute('insert into shift(driver_id,start,end) values(?,?,?)',(a['driver'],a['start'],a['end']))
        with self.assertRaisesRegex(engine.Invalid,'rest'):self.trial([a])
        b=dict(driver=a['driver'],slot=89)
        with self.db:self.db.execute('update session set capacity=1 where id=?',(b['slot'],))
        with self.assertRaisesRegex(engine.Invalid,'Capacity'):self.trial([b])
        nation=next(t['nationality'] for t in self.targets if t['driver_id']==a['driver'])
        group=list({v['driver']:v for v in self.options if 'trainer' in v and v['course']==a['course'] and v['driver']!=a['driver'] and any(t['driver_id']==v['driver'] and t['nationality']==nation for t in self.targets)}.values())
        with self.assertRaisesRegex(engine.Invalid,'burden'):self.trial(group[:3])
    def test_redistribute_to_underfilled_slot(self):
        target=next(t for t in self.targets if t['gap']>0 and self.db.execute(
            "select 1 from attendance a join session s on s.id=a.session_id where driver_id=? and course_id=? and s.start>=? and s.start<'2027' and status='booked'",
            (t['driver_id'],t['course_id'],self.day)).fetchone())
        src=self.db.execute("select s.* from attendance a join session s on s.id=a.session_id where driver_id=? and course_id=? and s.start>=? and s.start<'2027' and status='booked' limit 1",(target['driver_id'],target['course_id'],self.day)).fetchone()
        dest=self.db.execute('select id from session where start=? and course_id=? and id!=? limit 1',(src['start'],src['course_id'],src['id'])).fetchone()[0]
        self.db.execute("update attendance set status='cancelled' where session_id=?",(dest,))
        move={'driver':target['driver_id'],'slot':dest,'from':src['id']}
        self.assertIn(move,engine.catalog(self.db,self.day,self.targets))
        self.assertEqual(self.trial([move])['moves'],1)
    def test_forecast(self):
        self.assertEqual(sum(r['actual'] for r in self.targets),1274)
        for r in self.targets:self.assertAlmostEqual(r['forecast'],r['actual']+r['rate']*r['booked'],places=2)
    def test_live_protocol_and_calendar_retry(self):
        option=next(a for a in self.options if 'trainer' in a)
        with patch.dict('os.environ',OPENAI_API_KEY='test'),patch('planner.catalog',return_value=[option]),patch('planner.model',side_effect=[{'indices':[222]},{'indices':[0]},{'opener':'Training shortfall projected.','close':'Please review the proposed changes.'}]):
            with self.db:valid=planner.propose(self.db,self.day,2)
        self.assertEqual(len(valid),1)
        with self.db:planner.accept(self.db,valid[0]['id']);planner.accept(self.db,valid[0]['id'])
        self.assertEqual(self.db.execute('select count(*) from burden').fetchone()[0],1)
        with patch.dict('os.environ',GOOGLE_ACCESS_TOKEN='test',GOOGLE_SANDBOX_CALENDAR_ID='sandbox'),patch('integrations.request',side_effect=[HTTPError('mock',409,'exists',{},None),{}]) as api:
            with self.db:self.assertEqual(integrations.publish(self.db),1)
            self.assertEqual(api.call_args.args[-1],'PATCH')
            self.assertEqual(integrations.publish(self.db),0)
    def test_offline_dashboard_routes(self):
        from app import Handler
        from io import BytesIO
        from types import SimpleNamespace
        def call(method,path,body=None):
            h=Handler.__new__(Handler)
            h.identity=lambda: {"role":"admin"}
            h.server=SimpleNamespace(db_path=self.path,snapshot=self.day,server_port=8765)
            h.path=path;data=json.dumps(body).encode()
            h.headers={'Content-Type':'application/json','Content-Length':str(len(data))}
            h.rfile=BytesIO(data); response=[]
            h.send=lambda status,value,*args:response.append((status,value))
            getattr(h,'do_'+method)()
            self.assertEqual(response[0][0],200,response)
            return response[0][1]
        with patch.dict('os.environ',OPENAI_API_KEY=''):
            self.assertIn(b'Training calendar',call('GET','/'))
            self.assertEqual(len(call('GET','/api/state')['targets']),80)
            plans=call('POST','/api/plan',{'date':self.day,'n':24})
            self.assertTrue(plans)
            call('POST','/api/accept',{'id':plans[0]['id']})
            self.assertGreater(call('GET','/api/state')['pending'],0)
    def test_reproducible_simulator(self):
        p=self.path.parent/'new.sqlite';q=self.path.parent/'again.sqlite'
        for dest in [p,q]: generate(dest,2026,2,123,date(2026,11,26))
        self.assertEqual(p.read_bytes(),q.read_bytes())
        db=engine.connect(p)
        self.assertEqual(tuple(db.execute('select count(*),min(date(start)),max(date(end)) from session').fetchone()),(192,'2026-01-01','2027-12-31'))
        self.assertFalse(db.execute('pragma foreign_key_check').fetchall())
        db.close()
if __name__=='__main__':unittest.main()
