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

    def test_only_matching_portal_role_can_sign_in(self):
        self.assertFalse(self.db_path.with_suffix('.logins.csv').exists())
        for role in self.passwords:
            with self.subTest(role=role):
                base = f'https://{role}.f437.xyz'
                self.assertIn(f'data-role="{role}"'.encode(), self.call(role, '/')[2])
                status, headers, _ = self.login(role, role)
                self.assertEqual(status, 200)
                cookie = headers['Set-Cookie']
                self.assertIn('Secure', cookie)
                self.assertNotIn('Domain=', cookie)
                token = cookie.split(';', 1)[0]
                self.assertEqual(json.loads(self.call(role, '/api/me', cookie=token)[2]), {'role': role})
                other = 'trainer' if role != 'trainer' else 'trainee'
                self.assertEqual(self.login(other, role)[0], 401)
                self.assertEqual(self.login(other, role, role)[0], 403)
                self.assertEqual(self.call(other, '/api/me', cookie=token)[0], 401)
                logout = self.call(role, '/auth/logout', method='POST', body={}, origin=base, cookie=token)
                self.assertEqual(logout[0], 303)
                self.assertEqual(self.call(role, '/api/me', cookie=token)[0], 401)

    def test_cross_portal_posts_and_unrecognized_hosts(self):
        self.assertEqual(self.call('unknown', '/')[0], 404)
        self.assertEqual(self.call('unknown', '/healthz')[0], 200)
        self.assertEqual(self.call('admin', '/auth/password', method='POST', body={},
                                   origin='https://trainee.f437.xyz')[0], 403)
        with closing(connect(self.db_path)) as db:
            self.assertIsNone(logins.login(db, 'admin', 'admin'))
        with patch('app.project') as project:
            self.assertEqual(self.call('admin', '/api/state')[0], 401)
            project.assert_not_called()
