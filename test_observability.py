"""LangChain tracing and the admin Observability panel."""
import json
import os
import sqlite3
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.language_models.fake_chat_models import FakeListChatModel

import engine
import observability
import planner
from moirai_forecast import ForecastUnavailable
from simulate import ROOT

DAY = '2026-11-26'


class Observability(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'scenario.sqlite'
        with sqlite3.connect(self.path) as fixture:
            fixture.executescript((ROOT / 'rebuild.sql').read_text())
        fixture.close()
        self.db = engine.connect(self.path); self.addCleanup(self.db.close); engine.init(self.db)

    def offline_run(self, n=3):
        with patch.dict(os.environ, {'OPENAI_API_KEY': '', 'OLLAMA_BASE_URL': '', 'LANGSMITH_TRACING': 'false'}), \
                patch.object(planner, 'project', side_effect=ForecastUnavailable('offline')):
            return planner.propose(self.db, DAY, n, DAY)

    def test_planner_run_records_graph_and_node_spans(self):
        self.offline_run(3)
        trace = dict(self.db.execute('select * from agent_trace').fetchone())
        self.assertEqual(trace['mode'], 'Offline sampler')
        self.assertEqual(trace['status'], 'ok')
        self.assertEqual(trace['valid'] + trace['rejected'], 3)
        self.assertTrue(trace['root_run_id'])
        names = [r[0] for r in self.db.execute('select name from agent_span where run_id=?', (trace['run_id'],))]
        self.assertIn(observability.TRACE_NAME, names)
        for node in ('select', 'validate', 'rank'):
            self.assertIn(node, names)
        self.assertEqual(names.count('select'), 3)
        # Every span closed and nested under the graph root.
        spans = observability.spans(self.db, trace['run_id'])['spans']
        self.assertTrue(all(s['status'] == 'ok' and s['duration_ms'] is not None for s in spans))
        self.assertEqual(sum(s['depth'] == 0 for s in spans), 1)

    def test_model_calls_record_latency_and_tokens(self):
        recorder = observability.TraceRecorder('fake-run')
        model = FakeListChatModel(responses=['{"indices":[0]}'])
        model.invoke('choose', config=recorder.config(mode='Ollama', cutoff=DAY, samples=1))
        observability.init(self.db)
        recorder.save(self.db, mode='Ollama', cutoff=DAY, samples=1)
        trace = self.db.execute('select llm_calls,llm_errors,status,model from agent_trace').fetchone()
        self.assertEqual(tuple(trace), (1, 0, 'ok', 'qwen2.5:7b'))
        kind, status = self.db.execute("select kind,status from agent_span where run_id='fake-run'").fetchone()
        self.assertEqual((kind, status), ('llm', 'ok'))

    def test_failed_run_is_saved_with_error(self):
        with patch.object(planner, 'evaluate', side_effect=RuntimeError('checker crashed')), \
                self.assertRaises(RuntimeError):
            self.offline_run(1)
        status, error = self.db.execute('select status,error from agent_trace').fetchone()
        self.assertEqual(status, 'error')
        self.assertIn('checker crashed', error)

    def test_langsmith_status_never_exposes_key(self):
        with patch.dict(os.environ, {'LANGSMITH_TRACING': 'true', 'LANGSMITH_API_KEY': 'lsv2_secret', 'LANGSMITH_PROJECT': 'driver-agent'}):
            status = observability.langsmith_status()
        self.assertTrue(status['enabled'])
        self.assertEqual(status['project'], 'driver-agent')
        self.assertNotIn('lsv2_secret', json.dumps(status))
        with patch.dict(os.environ, {'LANGSMITH_TRACING': 'true', 'LANGSMITH_API_KEY': '', 'LANGCHAIN_API_KEY': ''}):
            self.assertFalse(observability.langsmith_status()['enabled'])
        # A newline pasted into the dashboard field must not silently disable tracing.
        with patch.dict(os.environ, {'LANGSMITH_TRACING': 'true\n', 'LANGSMITH_API_KEY': ' lsv2_x\n', 'LANGSMITH_PROJECT': 'p\n'}):
            observability.normalize_env()
            self.assertEqual(os.environ['LANGSMITH_TRACING'], 'true')
            self.assertEqual(os.environ['LANGSMITH_API_KEY'], 'lsv2_x')
            self.assertTrue(observability.langsmith_status()['enabled'])
            self.assertEqual(observability.langsmith_status()['project'], 'p')

    def test_admin_routes_and_role_scoping(self):
        from app import Handler
        self.offline_run(2)
        run_id = self.db.execute('select run_id from agent_trace').fetchone()[0]

        def call(path, role='admin', expected=200):
            h = Handler.__new__(Handler)
            h.identity = lambda: dict(role=role, entity=1, subject=f'{role}:1')
            h.server = SimpleNamespace(db_path=self.path, snapshot=DAY, server_port=8765)
            h.path = path; h.headers = {'Content-Length': '0'}; h.rfile = BytesIO(b''); out = []
            h.send = lambda status, value, *args: out.append((status, value))
            h.do_GET()
            if expected is None:
                return out[0][0]
            self.assertEqual(out[0][0], expected, out)
            return out[0][1]

        with patch.dict(os.environ, {'OPENAI_API_KEY': '', 'OLLAMA_BASE_URL': ''}):
            data = call('/api/observability')
        self.assertEqual(data['agent']['mode'], 'Offline sampler')
        self.assertEqual(data['summary']['runs'], 1)
        self.assertEqual(data['runs'][0]['run_id'], run_id)
        trace = call('/api/observability/trace?run=' + run_id)
        self.assertGreater(len(trace['spans']), 3)
        call('/api/observability/trace?run=missing', expected=400)
        for role in ('trainer', 'trainee'):
            self.assertNotEqual(call('/api/observability', role=role, expected=None), 200, role)
        page = (ROOT / 'dashboard.html').read_text()
        self.assertIn('href="#observability"', page)
        self.assertIn("'#observability': ['obs'", page)


if __name__ == '__main__':
    unittest.main()
