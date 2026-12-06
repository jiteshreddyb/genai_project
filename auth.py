"""Local Google OAuth login and explicit account provisioning."""
import argparse
import base64
import hashlib
import json
import os
import secrets
import time
from http.cookies import SimpleCookie,CookieError
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request,urlopen
from engine import connect

def init_auth(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS account(subject TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','trainer','trainee')), entity INTEGER);
    CREATE TABLE IF NOT EXISTS login_state(key TEXT PRIMARY KEY,verifier TEXT NOT NULL,expires INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS login_session(key TEXT PRIMARY KEY,subject TEXT NOT NULL REFERENCES account(subject),expires INTEGER NOT NULL);
    """)

def provision(db,subject,role,entity):
    if not subject or role not in ('admin','trainer','trainee'):raise ValueError('Invalid account')
    table={'trainer':'trainer','trainee':'driver'}.get(role)
    if table and not db.execute(f'select 1 from {table} where id=?',(entity,)).fetchone():raise ValueError('Choose an existing roster ID')
    if not table and entity is not None:raise ValueError('Admin accounts do not use a roster ID')
    db.execute('insert into account values(?,?,?) on conflict(subject) do update set role=excluded.role,entity=excluded.entity',(subject,role,entity))
    db.execute('delete from login_session where subject=?',(subject,))

def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()

def cookie(headers,name):
    jar=SimpleCookie()
    try:jar.load(headers.get('Cookie',''))
    except CookieError:return ''
    return jar[name].value if name in jar else ''

def principal(db,headers):
    r=db.execute('select a.* from login_session s join account a using(subject) where s.key=? and expires>?',(digest(cookie(headers,'training_session')),time.time())).fetchone()
    return dict(r) if r else None

def begin(db,callback):
    if not os.getenv('GOOGLE_CLIENT_ID') or not os.getenv('GOOGLE_CLIENT_SECRET'):raise ValueError('Configure GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to enable sign-in.')
    state=secrets.token_urlsafe(32)
    verifier=secrets.token_urlsafe(48)
    challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    with db:
        db.execute('delete from login_state where expires<=?',(time.time(),))
        db.execute('insert into login_state values(?,?,?)',(digest(state),verifier,time.time()+600))
    url='https://accounts.google.com/o/oauth2/v2/auth?'+urlencode(dict(client_id=os.environ['GOOGLE_CLIENT_ID'],redirect_uri=callback,response_type='code',scope='openid',state=state,code_challenge=challenge,code_challenge_method='S256'))
    return state,url

def finish(db,callback,headers,params):
    state=params.get('state',[''])[0]
    if not state or not secrets.compare_digest(state,cookie(headers,'training_state')):raise ValueError('Sign-in expired. Start again.')
    with db:
        db.execute('begin immediate')
        r=db.execute('select verifier from login_state where key=? and expires>?',(digest(state),time.time())).fetchone()
        if not r:raise ValueError('Sign-in expired. Start again.')
        db.execute('delete from login_state where key=?',(digest(state),))
    code=params.get('code',[''])[0]
    if not code:raise ValueError('Sign-in was cancelled.')
    data=urlencode(dict(client_id=os.environ['GOOGLE_CLIENT_ID'],client_secret=os.environ['GOOGLE_CLIENT_SECRET'],grant_type='authorization_code',code=code,redirect_uri=callback,code_verifier=r[0])).encode()
    with urlopen(Request('https://oauth2.googleapis.com/token',data=data),timeout=15) as resp:token=json.load(resp)['access_token']
    with urlopen(Request('https://openidconnect.googleapis.com/v1/userinfo',headers={'Authorization':'Bearer '+token}),timeout=15) as resp:subject=json.load(resp)['sub']
    if not db.execute('select 1 from account where subject=?',(subject,)).fetchone():return None,subject
    session=secrets.token_urlsafe(32)
    with db:
        db.execute('delete from login_session where expires<=?',(time.time(),))
        db.execute('insert into login_session values(?,?,?)',(digest(session),subject,time.time()+28800))
    return session,subject

if __name__=='__main__':
    ap=argparse.ArgumentParser(description='Assign a verified Google subject to a local role')
    ap.add_argument('--db',type=Path,default=Path(__file__).with_name('dual_vae_scenario.sqlite'))
    ap.add_argument('subject');ap.add_argument('role',choices=['admin','trainer','trainee']);ap.add_argument('entity',type=int,nargs='?')
    args=ap.parse_args()
    if not args.db.is_file():ap.error('Database does not exist')
    db=connect(args.db);init_auth(db)
    with db:provision(db,args.subject,args.role,args.entity)
    db.close()
