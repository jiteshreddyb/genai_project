"""Local username/password logins for the admin, trainer and trainee portals.

Builds on auth.py: every login maps to a row in `account` (subject = 'local:<username>'),
so the existing session table and principal() lookup keep working unchanged.

Usage
-----
    python3 logins.py --db scenario.sqlite          # create missing logins + admin/admin
    from logins import setup_logins; setup_logins(db_path)   # call after generating data
"""

import argparse
import csv
import hashlib
import hmac
import secrets
import time
from pathlib import Path

from auth import digest, init_auth
from engine import connect, rows

ADMIN_USER = 'admin'
ADMIN_PASSWORD = 'admin'          # demo credential requested for the project
ITERATIONS = 200_000
SESSION_SECONDS = 28800           # eight hours

# role -> (roster table, username prefix)
ROLES = {'trainer': ('trainer', 'trainer'), 'trainee': ('driver', 'trainee')}


def init_logins(db):
    init_auth(db)
    db.execute("""CREATE TABLE IF NOT EXISTS credential(
        username TEXT PRIMARY KEY,
        salt TEXT NOT NULL,
        hash TEXT NOT NULL,
        subject TEXT NOT NULL UNIQUE REFERENCES account(subject),
        password_preview TEXT)""")
    if 'password_preview' not in {column[1] for column in db.execute('pragma table_info(credential)') }:
        db.execute('alter table credential add column password_preview TEXT')


def roster_logins(db):
    """List linked portal usernames without loading credential secrets."""
    if not db.execute("select 1 from sqlite_master where type='table' and name='credential'").fetchone():
        return []
    return rows(db, '''select a.role,a.entity,c.username,c.password_preview as password from account a join credential c using(subject)
        where a.role in ('trainee','trainer') order by c.username collate nocase''')


def _hash(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), ITERATIONS).hex()


def _upsert(db, username, password, role, entity):
    subject = 'local:' + username
    salt = secrets.token_hex(16)
    db.execute('insert into account values(?,?,?) on conflict(subject) do update '
               'set role=excluded.role, entity=excluded.entity', (subject, role, entity))
    db.execute('insert into credential(username,salt,hash,subject,password_preview) values(?,?,?,?,?) on conflict(username) do update '
               'set salt=excluded.salt, hash=excluded.hash, subject=excluded.subject, password_preview=excluded.password_preview',
               (username, salt, _hash(password, salt), subject, password))
    db.execute('delete from login_session where subject=?', (subject,))


def ensure_admin(db):
    """admin / admin, always present and always reset to that password."""
    _upsert(db, ADMIN_USER, ADMIN_PASSWORD, 'admin', None)


def sync_logins(db):
    """Create a login for every trainer and driver that lacks one. Idempotent.

    Returns a list of (username, password, role, entity) for newly created logins only;
    existing logins keep their passwords (only hashes are stored).
    """
    init_logins(db)
    created = []
    with db:
        ensure_admin(db)
        for role, (table, prefix) in ROLES.items():
            for (entity,) in db.execute(f'select id from {table} order by id').fetchall():
                username = f'{prefix}{entity}'
                if db.execute('select 1 from credential where username=?', (username,)).fetchone():
                    continue
                password = secrets.token_urlsafe(9)
                _upsert(db, username, password, role, entity)
                created.append((username, password, role, entity))
    return created


def reset_roster_logins(db):
    """Reset permanent credentials for every current trainer and driver."""
    init_logins(db)
    created = []
    with db:
        for role, (table, prefix) in ROLES.items():
            for (entity,) in db.execute(f'select id from {table} order by id').fetchall():
                username = f'{prefix}{entity}'
                password = secrets.token_urlsafe(12)
                _upsert(db, username, password, role, entity)
                created.append((username, password, role, entity))
    return created


def issue_view_logins(db, directory):
    """Issue 15-minute, high-entropy passwords for read-only roster access."""
    db.execute("""CREATE TABLE IF NOT EXISTS portal_pass(
        digest TEXT PRIMARY KEY, username TEXT NOT NULL,
        subject TEXT NOT NULL REFERENCES account(subject), expires INTEGER NOT NULL)""")
    db.execute('delete from portal_pass where expires<=?', (time.time(),))
    expires = int(time.time()) + 900
    for role, key in (('trainee', 'drivers'), ('trainer', 'trainers')):
        for member in directory[key]:
            entity = member['id']
            username = f'view-{role}-{entity}'
            subject = 'viewer:' + username
            password = secrets.token_urlsafe(18)
            db.execute('insert or ignore into account values(?,?,?)', (subject, role, entity))
            db.execute('insert into portal_pass values(?,?,?,?)',
                       (digest(password), username, subject, expires))
            member['view_username'] = username
            member['view_password'] = password
    directory['expires'] = expires


def revoke_view_logins(db):
    if db.execute("select 1 from sqlite_master where type='table' and name='portal_pass'").fetchone():
        db.execute('delete from portal_pass')
        db.execute("delete from login_session where subject glob 'viewer:*'")


def _view_login(db, username, password, role, allowed_roles):
    if not db.execute("select 1 from sqlite_master where type='table' and name='portal_pass'").fetchone():
        return None
    with db:
        db.execute('begin immediate')
        row = db.execute("""select subject,role,expires from portal_pass join account using(subject)
            where digest=? and username=? and expires>? and subject glob 'viewer:*'""",
            (digest(password), username, time.time())).fetchone()
        if (not row or row['role'] not in ROLES or (role and role != row['role'])
                or (allowed_roles is not None and row['role'] not in allowed_roles)):
            return None
        token = secrets.token_urlsafe(32)
        db.execute('delete from login_session where expires<=?', (time.time(),))
        db.execute('insert into login_session values(?,?,?)',
                   (digest(token), row['subject'], row['expires']))
        return token


def login(db, username, password, *, role=None, allowed_roles=None):
    """Check credentials. Returns a new session token (cookie value) or None."""
    init_logins(db)
    row = db.execute('select salt,hash,subject,role from credential join account using(subject) where username=?',
                     ((username or '').strip(),)).fetchone()
    salt = row[0] if row else '00' * 16          # dummy work so unknown users cost the same
    ok = hmac.compare_digest(_hash(password or '', salt), row[1] if row else '0' * 64)
    if not ok and (username or '').strip().startswith('view-'):
        return _view_login(db, username.strip(), password or '', role, allowed_roles)
    if not (row and ok and (role is None or role == row[3])):
        return None
    if allowed_roles is not None and row['role'] not in allowed_roles:
        return None
    session = secrets.token_urlsafe(32)
    with db:
        db.execute('delete from login_session where expires<=?', (time.time(),))
        db.execute('insert into login_session values(?,?,?)',
                   (digest(session), row[2], time.time() + SESSION_SECONDS))
    return session


def export_csv(path, rows):
    """Append new plaintext logins to a CSV the project owner can hand out (git-ignore it)."""
    path = Path(path)
    new_file = not path.exists()
    with path.open('a', newline='') as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(['username', 'password', 'role', 'roster_id'])
        w.writerows(rows)


def setup_logins(db_path, csv_path=None):
    """One call to run after generating/regenerating users. Returns the new logins."""
    db = connect(Path(db_path))
    try:
        created = sync_logins(db)
    finally:
        db.close()
    csv_path = Path(csv_path) if csv_path else Path(db_path).with_suffix('.logins.csv')
    rows = list(created)
    if not csv_path.exists():
        rows.insert(0, (ADMIN_USER, ADMIN_PASSWORD, 'admin', ''))
    if rows:
        export_csv(csv_path, rows)
    return created


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description='Create portal logins for every trainer and trainee')
    ap.add_argument('--db', type=Path, default=Path(__file__).with_name('dual_vae_scenario.sqlite'))
    ap.add_argument('--csv', type=Path, help='where to write plaintext logins (default: <db>.logins.csv)')
    args = ap.parse_args()
    if not args.db.is_file():
        ap.error('Database does not exist')
    made = setup_logins(args.db, args.csv)
    print(f'{len(made)} new logins created; admin/admin ensured.')
