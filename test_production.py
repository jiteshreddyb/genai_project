from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults
from wsgiref.validate import validator

from engine import connect
import logins
from production import create_app, initialize
from simulate import SNAPSHOT


class ProductionPortals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.db_path = Path(directory.name) / 'training.sqlite'
        cls.passwords = {
            'admin': 'example-admin-secret',
            'trainer': 'example-trainer-secret',
            'trainee': 'example-trainee-secret',
        }
        initialize(cls.db_path, SNAPSHOT, cls.passwords['admin'])
        with closing(connect(cls.db_path)) as db, db:
            logins._upsert(db, 'trainer', cls.passwords['trainer'], 'trainer', 1)
            logins._upsert(db, 'trainee', cls.passwords['trainee'], 'trainee', 1)
        cls.app = staticmethod(validator(create_app(cls.db_path)))

    def call(self, host_role, path, *, method='GET', body=None, origin=None, cookie=''):
        environ = {}
        setup_testing_defaults(environ)
        environ.update(REQUEST_METHOD=method, PATH_INFO=path, HTTP_HOST=f'{host_role}.f437.xyz',
                       QUERY_STRING='', HTTP_COOKIE=cookie)
        if body is not None:
            encoded = json.dumps(body).encode()
            environ.update(CONTENT_LENGTH=str(len(encoded)), CONTENT_TYPE='application/json')
            environ['wsgi.input'] = BytesIO(encoded)
        if origin is not None:
            environ['HTTP_ORIGIN'] = origin
        response = []
        iterator = self.app(environ, lambda status, headers: response.extend([int(status.split()[0]), dict(headers)]))
        with closing(iterator):
            data = b''.join(iterator)
        return *response, data

    def login(self, host_role, account_role, claimed_role=None):
        origin = f'https://{host_role}.f437.xyz'
        body = {'username': account_role, 'password': self.passwords[account_role]}
        if claimed_role is not None:
            body['role'] = claimed_role
        return self.call(host_role, '/auth/password', method='POST', body=body, origin=origin)

    def test_admin_and_shared_portal_enforce_roles(self):
        self.assertFalse(self.db_path.with_suffix('.logins.csv').exists())
        for role, host, other, page in (
            ('admin', 'admin', 'portal', 'admin'),
            ('trainer', 'portal', 'admin', 'training'),
            ('trainee', 'portal', 'admin', 'training'),
        ):
            with self.subTest(role=role):
                base = f'https://{host}.f437.xyz'
                self.assertIn(f'data-portal="{page}"'.encode(), self.call(host, '/')[2])
                status, headers, _ = self.login(host, role, role)
                self.assertEqual(status, 200)
                cookie = headers['Set-Cookie']
                self.assertIn('Secure', cookie)
                self.assertNotIn('Domain=', cookie)
                token = cookie.split(';', 1)[0]
                self.assertEqual(json.loads(self.call(host, '/api/me', cookie=token)[2]), {'role': role})
                self.assertEqual(self.login(other, role)[0], 401)
                self.assertEqual(self.login(other, role, role)[0], 403)
                self.assertEqual(self.call(other, '/api/me', cookie=token)[0], 401)
                for endpoint in ('/api/responsible-ai', '/api/login-directory'):
                    self.assertEqual(self.call(host, endpoint)[0], 401)
                    self.assertEqual(self.call(host, endpoint, cookie=token)[0], 200 if role == 'admin' else 403)
                if role == 'admin':
                    directory = json.loads(self.call(host, '/api/login-directory', cookie=token)[2])
                    self.assertEqual(len(directory['drivers']), 40)
                    self.assertEqual(directory['drivers'][0]['usernames'], ['trainee'])
                    self.assertEqual(directory['drivers'][1]['usernames'], [])
                    self.assertEqual(directory['trainers'][0]['usernames'], ['trainer'])
                    self.assertTrue(directory['trainers'][0]['courses'])
                    self.assertEqual(set(directory['drivers'][0]),
                                     {'id', 'name', 'shift_group', 'nationality', 'usernames', 'passwords', 'demo_access'})
                    self.assertEqual(set(directory['trainers'][0]),
                                     {'id', 'name', 'courses', 'usernames', 'passwords', 'demo_access'})
                    evidence = json.loads(self.call(host, '/api/responsible-ai', cookie=token)[2])
                    self.assertEqual(set(evidence['years']), {'2026', '2027'})
                    for year in evidence['years'].values():
                        self.assertEqual(year['limit'], 0.25)
                        self.assertEqual(sum(row['drivers'] for row in year['shift_group']['groups']), 40)
                if host == 'portal':
                    wrong_role = 'trainer' if role == 'trainee' else 'trainee'
                    code, denied_headers, _ = self.login(host, role, wrong_role)
                    self.assertEqual(code, 401)
                    self.assertNotIn('Set-Cookie', denied_headers)
                    code, _, data = self.call(host, '/api/workspace', cookie=token)
                    self.assertEqual(code, 200)
                    self.assertEqual(bool(json.loads(data)['progress']), role == 'trainee')
                    self.assertEqual(self.call(host, '/api/state', cookie=token)[0], 403)
                logout = self.call(host, '/auth/logout', method='POST', body={}, origin=base, cookie=token)
                self.assertEqual(logout[0], 303)
                self.assertEqual(self.call(host, '/api/me', cookie=token)[0], 401)

    def test_seed_activation_updates_each_workspace_and_can_restore_original(self):
        admin = self.login('admin', 'admin')[1]['Set-Cookie'].split(';', 1)[0]
        trainer = self.login('portal', 'trainer')[1]['Set-Cookie'].split(';', 1)[0]
        trainee = self.login('portal', 'trainee')[1]['Set-Cookie'].split(';', 1)[0]

        def activate(payload):
            return self.call('admin', '/api/scenario', method='POST', origin='https://admin.f437.xyz',
                             cookie=admin, body=payload)

        def data(host, route, token):
            status, _, payload = self.call(host, route, cookie=token)
            self.assertEqual(status, 200)
            return json.loads(payload)

        original = data('admin', '/api/calendar', admin)
        seed = dict(seed=51, profile='stress')
        denied = self.call('portal', '/api/scenario', method='POST', origin='https://portal.f437.xyz',
                           cookie=trainer, body=seed)
        self.assertEqual(denied[0], 403)
        try:
            status, _, payload = activate(seed)
            self.assertEqual(status, 200, payload)
            scenario = json.loads(payload)['scenario']
            self.assertGreater(scenario['affected_bookings'], 0)
            self.assertGreater(scenario['cancelled_classes'], 0)
            self.assertEqual(activate(dict(seed=True, profile='routine'))[0], 400)
            with patch('scenarios.generate', side_effect=OSError('test disk failure')):
                self.assertEqual(activate(dict(seed=52, profile='stress'))[0], 503)
            calendar = data('admin', '/api/calendar', admin)
            self.assertEqual(calendar['scenario'], scenario)
            self.assertNotEqual(calendar['sessions'], original['sessions'])
            classes = {row['id']: row for row in calendar['sessions']}
            self.assertEqual(sum(r.get('status') == 'cancelled' for r in classes.values()),
                             scenario['cancelled_classes'])
            for token in (trainer, trainee):
                workspace = data('portal', '/api/workspace', token)
                self.assertEqual(workspace['scenario'], scenario)
                self.assertTrue(workspace['sessions'])
                self.assertTrue(any(row['start'] >= SNAPSHOT.isoformat() for row in workspace['sessions']))
                for row in workspace['sessions']:
                    self.assertEqual(row['start'], classes[row['id']]['start'])
                    if classes[row['id']].get('status') == 'cancelled':
                        self.assertEqual(row['status'], 'cancelled')
            self.assertNotEqual(json.loads(activate(dict(seed=52, profile='none'))[2])['scenario'], scenario)
            self.assertEqual(json.loads(activate(seed)[2])['scenario'], scenario)
            self.assertEqual(data('admin', '/api/calendar', admin), calendar)
        finally:
            self.assertEqual(activate({'default': True})[0], 200)
        self.assertEqual(data('admin', '/api/calendar', admin), original)

    def test_generated_portal_passes(self):
        admin = self.login('admin', 'admin')[1]['Set-Cookie'].split(';', 1)[0]
        trainer = self.login('portal', 'trainer')[1]['Set-Cookie'].split(';', 1)[0]

        def post(host, route, cookie, body):
            return self.call(host, route, method='POST', origin=f'https://{host}.f437.xyz',
                             cookie=cookie, body=body)

        route = '/api/portal-passes'
        self.assertEqual(post('portal', route, trainer, {})[0], 403)
        self.assertEqual(post('admin', route, '', {})[0], 401)
        try:
            self.assertEqual(post('admin', '/api/scenario', admin, dict(seed=51, profile='stress'))[0], 200)
            status, headers, payload = post('admin', route, admin, {})
            self.assertEqual(status, 200)
            self.assertEqual(headers['Cache-Control'], 'no-store')
            directory = json.loads(payload)
            passwords = set()
            for role, key in [('trainee', 'drivers'), ('trainer', 'trainers')]:
                for row in directory[key]:
                    body = dict(username=row['view_username'], password=row['view_password'], role=role)
                    passwords.add(body['password'])
                    code, headers, _ = post('portal', '/auth/password', '', body)
                    self.assertEqual(code, 200)
                    token = headers['Set-Cookie'].split(';', 1)[0]
                    workspace = json.loads(self.call('portal', '/api/workspace', cookie=token)[2])
                    self.assertEqual(workspace['name'], row['name'])
                    self.assertEqual(workspace['scenario']['seed'], 51)
                    self.assertEqual(post('portal', '/api/reschedule', token, {})[0], 403)
            self.assertEqual(len(passwords), 44)
            self.assertNotIn(b'view_password', self.call('admin', '/api/login-directory', cookie=admin)[2])
            self.assertEqual(post('portal', '/auth/password', '', dict(body, role='trainee'))[0], 401)
            with patch('time.time', return_value=directory['expires'] + 1):
                self.assertEqual(self.call('portal', '/api/me', cookie=token)[0], 401)
                self.assertEqual(post('portal', '/auth/password', '', body)[0], 401)
        finally:
            self.assertEqual(post('admin', '/api/scenario', admin, {'default': True})[0], 200)
        self.assertEqual(self.call('portal', '/api/me', cookie=token)[0], 401)
        self.assertEqual(post('portal', '/auth/password', '', body)[0], 401)
        self.assertEqual(self.login('portal', 'trainer')[0], 200)

    def test_admin_messages_are_targeted_to_portal_roles(self):
        admin = self.login('admin', 'admin')[1]['Set-Cookie'].split(';', 1)[0]
        trainer = self.login('portal', 'trainer')[1]['Set-Cookie'].split(';', 1)[0]
        trainee = self.login('portal', 'trainee')[1]['Set-Cookie'].split(';', 1)[0]

        def publish(audience, title):
            return self.call('admin', '/api/messages', method='POST', origin='https://admin.f437.xyz',
                             cookie=admin, body={'audience': audience, 'title': title, 'body': 'Test update'})

        self.assertEqual(self.call('portal', '/api/messages', method='POST', origin='https://portal.f437.xyz',
                                   cookie=trainer, body={'audience': 'all', 'title': 'Nope', 'body': 'Nope'})[0], 403)
        try:
            self.assertEqual(publish('trainer', 'Trainer update')[0], 200)
            self.assertEqual(publish('trainee', 'Driver update')[0], 200)
            self.assertEqual(publish('all', 'Everyone update')[0], 200)
            trainer_messages = json.loads(self.call('portal', '/api/messages', cookie=trainer)[2])['messages']
            trainee_messages = json.loads(self.call('portal', '/api/messages', cookie=trainee)[2])['messages']
            self.assertEqual({m['title'] for m in trainer_messages}, {'Trainer update', 'Everyone update'})
            self.assertEqual({m['title'] for m in trainee_messages}, {'Driver update', 'Everyone update'})
            admin_messages = json.loads(self.call('admin', '/api/messages', cookie=admin)[2])['messages']
            self.assertEqual(len(admin_messages), 3)
            message_id = next(m['id'] for m in admin_messages if m['title'] == 'Everyone update')
            self.assertEqual(self.call('admin', '/api/messages/archive', method='POST', origin='https://admin.f437.xyz',
                                       cookie=admin, body={'id': message_id})[0], 200)
            self.assertNotIn('Everyone update', {m['title'] for m in json.loads(self.call('portal', '/api/messages', cookie=trainer)[2])['messages']})
        finally:
            with closing(connect(self.db_path)) as db, db:
                db.execute('delete from message')

    def test_legacy_links_redirect_without_forwarding_sign_in(self):
        for old_host in ('trainer', 'trainee'):
            with self.subTest(old_host=old_host):
                code, headers, _ = self.call(old_host, '/')
                self.assertEqual(code, 302)
                self.assertEqual(headers['Location'], 'https://portal.f437.xyz/')
                self.assertEqual(self.login(old_host, old_host)[0], 403)

    def test_cross_portal_posts_and_unrecognized_hosts(self):
        self.assertEqual(self.call('unknown', '/')[0], 404)
        self.assertEqual(self.call('unknown', '/healthz')[0], 200)
        self.assertEqual(self.call('admin', '/auth/password', method='POST', body={},
                                   origin='https://portal.f437.xyz')[0], 403)
        with closing(connect(self.db_path)) as db:
            self.assertIsNone(logins.login(db, 'admin', 'admin'))
        with patch('app.project') as project:
            self.assertEqual(self.call('admin', '/api/state')[0], 401)
            project.assert_not_called()
