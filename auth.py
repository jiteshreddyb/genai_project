"""Local account provisioning and session lookup."""
import hashlib
import time
from http.cookies import SimpleCookie,CookieError

def init_auth(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS account(subject TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin','trainer','trainee')), entity INTEGER);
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
