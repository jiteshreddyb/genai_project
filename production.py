"""Serve the admin workspace and the shared Training Portal over HTTPS."""
import argparse
from contextlib import closing
from datetime import date
from getpass import getpass
from http import HTTPStatus
import json
from io import BytesIO
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

from app import Handler
from engine import connect, init
import logins
from simulate import SNAPSHOT, generate


class WebRequest(Handler):
    def __init__(self, server, environ, path, length):
        self.server = server
        query = environ.get('QUERY_STRING', '')
        self.path = quote(path, safe='/') + ('?' + query if query else '')
        self.headers = {
            'Content-Type': environ.get('CONTENT_TYPE'),
            'Content-Length': str(length),
            'Origin': environ.get('HTTP_ORIGIN'),
            'Cookie': environ.get('HTTP_COOKIE', ''),
        }
        self.rfile = environ['wsgi.input']
        self.wfile = BytesIO()
        self.response_headers = []

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.response_headers.append((key, value))

    def end_headers(self):
        pass


def create_app(db_path=None, snapshot=None, domain=None):
    if db_path is None:
        db_path = Path(os.getenv('TRAINING_DATABASE', '/data/training.sqlite'))
    if snapshot is None:
        snapshot = os.getenv('TRAINING_SNAPSHOT', SNAPSHOT.isoformat())
    if domain is None:
        domain = os.getenv('TRAINING_DOMAIN', 'f437.xyz')
    date.fromisoformat(snapshot)
    domain = domain.strip().lower().rstrip('.')
    portal_host = f'portal.{domain}'
    hosts = {
        f'admin.{domain}': ('admin', ('admin',)),
        portal_host: ('training', ('trainer', 'trainee')),
    }
    legacy_hosts = {f'trainer.{domain}', f'trainee.{domain}'}

    def application(environ, start_response):
        method, path = environ['REQUEST_METHOD'], environ.get('PATH_INFO') or '/'

        def respond(code, body, headers):
            headers = [*headers, ('Strict-Transport-Security', 'max-age=31536000'),
                       ('X-Content-Type-Options', 'nosniff'), ('X-Frame-Options', 'DENY')]
            if not any(key.lower() == 'content-length' for key, _ in headers):
                headers.append(('Content-Length', str(len(body))))
            start_response(f'{code} {HTTPStatus(code).phrase}', headers)
            return [b'' if method == 'HEAD' else body]

        def status(code, payload):
            return respond(code, json.dumps(payload).encode(),
                           [('Content-Type', 'application/json'), ('Cache-Control', 'no-store')])

        if method not in ('GET', 'HEAD', 'POST'):
            return respond(405, b'', [('Content-Type', 'text/plain'), ('Allow', 'GET, HEAD, POST')])
        if path == '/healthz' and method in ('GET', 'HEAD'):
            healthy = db_path.is_file()
            return status(200 if healthy else 503, {'ready': healthy})
        host = environ.get('HTTP_HOST', '').lower().removesuffix(':443')
        if host in legacy_hosts:
            location = f'https://{portal_host}/'
            if method in ('GET', 'HEAD'):
                return respond(302, b'', [('Location', location), ('Content-Type', 'text/plain'),
                                          ('Cache-Control', 'no-store')])
            return status(403, {'error': f'Sign in at {location}.'})
        if host not in hosts:
            return status(404, {'error': 'Open the Training Portal or the admin workspace.'})
        try:
            length = int(environ.get('CONTENT_LENGTH') or '0')
        except ValueError:
            return status(400, {'error': 'Invalid request size.'})
        if not 0 <= length <= 4096:
            return status(413, {'error': 'Invalid request size.'})
        portal, allowed_roles = hosts[host]
        server = SimpleNamespace(db_path=db_path, snapshot=snapshot, server_port=443,
                                 portal=portal, allowed_roles=allowed_roles, origin=f'https://{host}')
        handler = WebRequest(server, environ, path, length)
        handler.do_POST() if method == 'POST' else handler.do_GET()
        return respond(handler.status, handler.wfile.getvalue(), handler.response_headers)

    return application


def validate_password(password):
    if not 16 <= len(password) <= 96:
        raise ValueError('Use a password of 16 to 96 characters.')


def initialize(db_path, snapshot, admin_password):
    validate_password(admin_password)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if not db_path.exists():
        generate(db_path, 2026, 2, 42, snapshot, demo_logins=False)
    with closing(connect(db_path)) as db:
        init(db)
        logins.init_logins(db)
        with db:
            db.execute("insert or replace into setting values ('snapshot', ?)", (snapshot.isoformat(),))
            current = db.execute("select salt,hash from credential where username='admin'").fetchone()
            if current is None or logins._hash(admin_password, current['salt']) != current['hash']:
                logins._upsert(db, 'admin', admin_password, 'admin', None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=Path(os.getenv('TRAINING_DATABASE', '/data/training.sqlite')))
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('init', help='Initialize the hosted scenario and admin credential.')
    account = commands.add_parser('account', help='Create or reset a trainer or trainee account.')
    account.add_argument('role', choices=('trainer', 'trainee'))
    account.add_argument('entity', type=int)
    account.add_argument('username')
    args = parser.parse_args()
    try:
        if args.command == 'init':
            snapshot = date.fromisoformat(os.getenv('TRAINING_SNAPSHOT', SNAPSHOT.isoformat()))
            initialize(args.db, snapshot, os.getenv('TRAINING_ADMIN_PASSWORD', ''))
            return
        if not args.db.is_file():
            raise ValueError('Initialize the database first.')
        if args.username == 'admin' or not args.username or args.username != args.username.strip():
            raise ValueError('Choose a non-admin username without leading or trailing spaces.')
        password = getpass('New portal password: ')
        validate_password(password)
        if password != getpass('Confirm password: '):
            raise ValueError('The passwords differ.')
        with closing(connect(args.db)) as db, db:
            table = logins.ROLES[args.role][0]
            if db.execute(f'select 1 from {table} where id=?', (args.entity,)).fetchone() is None:
                raise ValueError('Choose an existing roster ID.')
            subject = f'local:{args.username}'
            existing = db.execute('select role,entity from account where subject=?', (subject,)).fetchone()
            if existing and tuple(existing) != (args.role, args.entity):
                raise ValueError('That username already belongs to another account.')
            logins._upsert(db, args.username, password, args.role, args.entity)
    except ValueError as err:
        parser.error(str(err))


if __name__ == '__main__':
    main()
