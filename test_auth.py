import sqlite3
import json
from io import BytesIO
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from app import Handler,ROOT
import auth
import logins
from engine import connect, init
from moirai_forecast import ForecastUnavailable, Projection

class Roles(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'db'
        with sqlite3.connect(self.path) as fixture:
            fixture.executescript((ROOT / 'rebuild.sql').read_text())
        fixture.close()
        self.db=connect(self.path);self.addCleanup(self.db.close);auth.init_auth(self.db);init(self.db)
    def call(self,path,role=None,method='GET',body=None):
        h=Handler.__new__(Handler);h.server=SimpleNamespace(db_path=self.path,server_port=8765,snapshot='2026-11-26')
        h.headers={'Content-Type':'application/json'}
        if body is not None:
            data = json.dumps(body).encode()
            h.headers['Content-Length'] = str(len(data))
            h.rfile = BytesIO(data)
        if role:
            with self.db:
                auth.provision(self.db,role,role,None if role=='admin' else 1)
                self.db.execute('insert into login_session values(?,?,?)',(auth.digest('secret'),role,time.time()+60))
            h.headers['Cookie']='training_session=secret'
        h.path=path;h.send=lambda code,value,*args:(code,value)
        return getattr(h,'do_'+method)()
    def test_calendar_and_forecast_actions_are_scoped(self):
        with patch('app.publish_trainee', return_value={'added': 2, 'removed': 0}) as sync:
            self.assertEqual(self.call('/api/trainee/calendar-sync','trainee','POST',{'driver':2})[0],400)
            sync.assert_not_called()
            self.assertEqual(self.call('/api/trainee/calendar-sync','trainee','POST',{})[0],200)
            self.assertEqual(sync.call_args.args[1:],(1,'2026-11-26'))
        self.assertEqual(self.call('/api/forecast-message','trainee','POST',{'driver':2})[0],400)
        projection = Projection(date(2026, 11, 26), ((.5,)*4, (.7,)*4, (.9,)*4), 'Zero-shot')
        with patch.dict('os.environ', {'OPENAI_API_KEY':''}), patch('app.project', return_value=projection):
            code, draft = self.call('/api/forecast-message','trainee','POST',{})
        self.assertEqual(code,200)
        self.assertEqual(draft['trainee'],self.db.execute('select name from driver where id=1').fetchone()[0])
        self.assertIn('2026-11-26',draft['message'])
        self.assertIn('Moirai', draft['message'])
        self.assertEqual(self.call('/api/moirai-message','trainee','POST',{})[0],403)
    def test_private_endpoints(self):
        self.assertEqual(self.call('/api/state')[0],401)
        for role in ['trainer','trainee']:
            self.assertEqual(self.call('/api/vae',role)[0],403)
            self.assertEqual(self.call('/api/plan',role,'POST')[0],403)
            status,payload=self.call('/api/workspace?entity=2',role)
            self.assertEqual(status,200)
            expected=self.db.execute('select count(*) from '+('session where trainer_id=1' if role=='trainer' else 'attendance where driver_id=1')).fetchone()[0]
            self.assertEqual(len(payload['sessions']),expected)
            self.assertTrue(all(row['driver_id']==1 for row in payload['progress']))
            with self.db:self.db.execute('delete from login_session')
    def test_trainer_only_sees_assigned_approved_alerts(self):
        with self.db:
            self.db.executemany('insert into plan(id,cutoff,actions,score,alert,state) values(?,?,?,?,?,?)', [
                ('accepted-mine','2026-11-26',json.dumps([{'trainer':1}]),1,'Approved own alert','accepted'),
                ('accepted-other','2026-11-26',json.dumps([{'trainer':2}]),1,'Another trainer alert','accepted'),
                ('draft-mine','2026-11-26',json.dumps([{'trainer':1}]),1,'My draft alert','offered'),
            ])
        _, workspace = self.call('/api/workspace?entity=2','trainer')
        self.assertEqual([item['alert'] for item in workspace['alerts']], ['Approved own alert'])
        with self.db:
            self.db.execute('delete from login_session')
        _, workspace = self.call('/api/workspace','trainee')
        self.assertEqual(workspace['alerts'], [])
    def test_shortfalls_match_admin_view_and_are_scoped_to_the_signed_in_user(self):
        endpoint = '/api/workspace/shortfalls?entity=2'
        self.assertEqual(self.call(endpoint)[0], 401)
        assigned = {tuple(row) for row in self.db.execute("""
            select distinct a.driver_id, s.course_id from attendance a
            join session s on s.id=a.session_id
            where s.trainer_id=1 and a.status!='cancelled' and s.start like '2026-%'
        """)}
        projection = Projection(date(2026, 11, 26), ((.5,)*4, (.7,)*4, (.9,)*4), 'Zero-shot')
        for basis in ('forecast', 'bookings'):
            with self.subTest(basis=basis), patch('app.project', return_value=projection,
                    side_effect=None if basis == 'forecast' else ForecastUnavailable('Model unavailable')):
                code, admin = self.call('/api/state', 'admin')
                self.assertEqual(code, 200)
                self.assertTrue(admin['shortfalls'])
                self.assertTrue(all(row['gap'] > 0 for row in admin['shortfalls']))
                for role, in_scope in (
                    ('trainer', lambda row: (row['driver_id'], row['course_id']) in assigned),
                    ('trainee', lambda row: row['driver_id'] == 1),
                ):
                    with self.db:
                        self.db.execute('delete from login_session')
                    code, personal = self.call(endpoint, role)
                    self.assertEqual(code, 200)
                    self.assertEqual(personal['basis'], basis)
                    expected = [row for row in admin['shortfalls'] if in_scope(row)]
                    self.assertLess(len(expected), len(admin['shortfalls']))
                    self.assertEqual(personal['shortfalls'], expected)
                with self.db:
                    self.db.execute('delete from login_session')
    def test_password_login_for_each_role(self):
        for role in ('admin', 'trainer', 'trainee'):
            entity = None if role == 'admin' else 1
            with self.subTest(role=role):
                with self.db:
                    logins.init_logins(self.db)
                    logins._upsert(self.db, role, 'test-password', role, entity)
                self.assertIsNone(logins.login(self.db, role, 'wrong-password'))
                other_role = 'trainer' if role == 'admin' else 'admin'
                self.assertIsNone(logins.login(self.db, role, 'test-password', role=other_role))
                token = logins.login(self.db, role, 'test-password', role=role)
                user = auth.principal(self.db, {'Cookie': f'training_session={token}'})
                self.assertEqual((user['role'], user['entity']), (role, entity))

    def test_google_sign_in_is_unavailable(self):
        status, page = self.call('/')
        self.assertEqual(status, 200)
        self.assertIn(b'/auth/password', page)
        self.assertNotIn(b'Sign in with Google', page)
        for path in ('/auth/login', '/auth/callback'):
            self.assertEqual(self.call(path)[0], 401)
