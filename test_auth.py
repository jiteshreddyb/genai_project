import io
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from app import Handler,ROOT
import auth
from engine import connect

class Roles(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'db'
        with sqlite3.connect(self.path) as fixture:
            fixture.executescript((ROOT / 'rebuild.sql').read_text())
        fixture.close()
        self.db=connect(self.path);self.addCleanup(self.db.close);auth.init_auth(self.db)
    def call(self,path,role=None,method='GET'):
        h=Handler.__new__(Handler);h.server=SimpleNamespace(db_path=self.path,server_port=8765,snapshot='2026-11-26')
        h.headers={'Content-Type':'application/json'}
        if role:
            with self.db:
                auth.provision(self.db,role,role,None if role=='admin' else 1)
                self.db.execute('insert into login_session values(?,?,?)',(auth.digest('secret'),role,time.time()+60))
            h.headers['Cookie']='training_session=secret'
        h.path=path;h.send=lambda code,value,*args:(code,value)
        return getattr(h,'do_'+method)()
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
    def test_login_exchange(self):
        with self.db:auth.provision(self.db,'google-user','trainee',1)
        with patch.dict('os.environ',GOOGLE_CLIENT_ID='test',GOOGLE_CLIENT_SECRET='test'):
            state,_=auth.begin(self.db,'http://127.0.0.1:8765/auth/callback')
            params={'state':[state],'code':['code']}
            with self.assertRaises(ValueError):auth.finish(self.db,'callback',{},params)
            headers={'Cookie':'training_state='+state}
            with patch('auth.urlopen',side_effect=[io.BytesIO(b'{"access_token":"test"}'),io.BytesIO(b'{"sub":"google-user"}')]):
                token,_=auth.finish(self.db,'callback',headers,params)
            self.assertEqual(auth.principal(self.db,{'Cookie':'training_session='+token})['role'],'trainee')
            with self.assertRaises(ValueError):auth.finish(self.db,'callback',headers,params)
