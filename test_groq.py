"""Groq as the planner agent's LLM: mode selection, structured output, wording helpers, rate limits."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from groq import APIConnectionError
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

import engine
import forecast_messages
import integrations
import observability
import planner
from moirai_forecast import ForecastUnavailable
from simulate import ROOT

DAY = '2026-11-26'
NO_LLM = {'OLLAMA_BASE_URL': '', 'GROQ_API_KEY': '', 'OPENAI_API_KEY': '', 'LANGSMITH_TRACING': 'false'}


class FakeGroq:
    """Stands in for langchain_groq.ChatGroq and records how the planner configures it."""
    created = []

    payloads = []

    def __init__(self, fail=None, **kwargs):
        self.kwargs = kwargs
        self.fail = fail
        FakeGroq.created.append(self)

    def with_structured_output(self, schema, method=None, strict=None, include_raw=False):
        self.structured = dict(method=method, strict=strict, include_raw=include_raw)

        def respond(messages):
            failure = self.fail.pop(0) if isinstance(self.fail, list) and self.fail else (
                self.fail if not isinstance(self.fail, list) else None)
            if failure:
                raise failure
            payload = json.loads(messages[-1][1])
            FakeGroq.payloads.append(payload)
            assert payload['choices'], 'the planner must offer indexed choices'
            return dict(parsed=schema(indices=[0]),
                        raw=AIMessage(content='{"indices":[0]}',
                                      usage_metadata=dict(input_tokens=120, output_tokens=8, total_tokens=128)))
        return RunnableLambda(respond, name='ChatGroq')


class Groq(unittest.TestCase):
    def setUp(self):
        FakeGroq.created = []
        FakeGroq.payloads = []
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'scenario.sqlite'
        with sqlite3.connect(self.path) as fixture:
            fixture.executescript((ROOT / 'rebuild.sql').read_text())
        fixture.close()
        self.db = engine.connect(self.path); self.addCleanup(self.db.close); engine.init(self.db)

    def test_mode_priority(self):
        cases = [({}, 'Offline sampler'), ({'OPENAI_API_KEY': 'sk'}, 'OpenAI'),
                 ({'OPENAI_API_KEY': 'sk', 'GROQ_API_KEY': 'gsk'}, 'Groq'),
                 ({'GROQ_API_KEY': 'gsk', 'OLLAMA_BASE_URL': 'http://ollama:11434'}, 'Ollama')]
        for env, mode in cases:
            with self.subTest(env=env), patch.dict(os.environ, {**NO_LLM, **env}):
                self.assertEqual(planner.planner_mode(), mode)
        with patch.dict(os.environ, {**NO_LLM, 'GROQ_API_KEY': 'gsk'}):
            self.assertEqual(observability.model_label('Groq'), 'openai/gpt-oss-20b')
        with patch.dict(os.environ, {**NO_LLM, 'GROQ_API_KEY': 'gsk', 'GROQ_MODEL': 'openai/gpt-oss-120b'}):
            self.assertEqual(observability.model_label('Groq'), 'openai/gpt-oss-120b')

    def test_wording_helper_calls_groq_not_openai(self):
        sent = []
        reply = {'choices': [{'message': {'content': '{"opener": "A"}'}}]}
        with patch.dict(os.environ, {**NO_LLM, 'GROQ_API_KEY': 'gsk-test', 'OPENAI_API_KEY': 'sk-other'}), \
                patch.object(integrations, 'request', side_effect=lambda *a: sent.append(a) or reply):
            self.assertEqual(integrations.model({'task': 'x'}), {'opener': 'A'})
            draft = forecast_messages.draft('trainee', {}, ['fact'], ['A', 'B'])
        url, key, body = sent[0]
        self.assertEqual(url, 'https://api.groq.com/openai/v1/chat/completions')
        self.assertEqual(key, 'gsk-test')
        self.assertEqual(body['model'], 'openai/gpt-oss-20b')
        self.assertEqual(body['response_format'], {'type': 'json_object'})
        self.assertEqual(draft['source'], 'Groq')
        with patch.dict(os.environ, NO_LLM), self.assertRaises(OSError):
            integrations.model({'task': 'x'})

    def run_planner(self, n=3, fail=None):
        self.slept = []
        alert = {'opener': 'Training shortfall projected.', 'close': 'Please review the schedule change details.'}
        with patch.dict(os.environ, {**NO_LLM, 'GROQ_API_KEY': 'gsk-test'}), \
                patch('langchain_groq.ChatGroq', side_effect=lambda **kw: FakeGroq(fail=fail, **kw)), \
                patch.object(planner, 'model', return_value=alert), \
                patch.object(planner, 'project', side_effect=ForecastUnavailable('offline')), \
                patch.object(planner, 'sleep', side_effect=lambda s: self.slept.append(s)):
            return planner.propose(self.db, DAY, n, DAY)

    def test_planner_uses_groq_structured_output_and_is_traced(self):
        plans = self.run_planner(3)
        self.assertTrue(plans)
        groq = FakeGroq.created[0]
        self.assertEqual(groq.kwargs['model'], 'openai/gpt-oss-20b')
        self.assertEqual(groq.kwargs['max_retries'], 0)
        self.assertEqual(groq.kwargs['reasoning_effort'], 'low')
        # Free-tier budget: at most 16 choices, no raw action IDs in the prompt.
        self.assertTrue(all(len(p['choices']) <= 16 for p in FakeGroq.payloads))
        self.assertTrue(all('action' not in c for p in FakeGroq.payloads for c in p['choices']))
        self.assertEqual(groq.structured, dict(method='json_schema', strict=True, include_raw=True))
        selections = [json.loads(d) for (d,) in self.db.execute("select detail from decision where kind='model_selection'")]
        self.assertTrue(selections)
        self.assertTrue(all(s['mode'] == 'Groq' and s['tokens']['total_tokens'] == 128 for s in selections))
        # The top plan's alert used Groq wording.
        self.assertTrue(plans[0]['alert'].startswith('Training shortfall projected.'))
        trace = dict(self.db.execute('select * from agent_trace').fetchone())
        self.assertEqual((trace['mode'], trace['model'], trace['status']), ('Groq', 'openai/gpt-oss-20b', 'ok'))
        spans = observability.spans(self.db, trace['run_id'])['spans']
        groq_spans = [s for s in spans if s['name'] == 'ChatGroq']
        self.assertEqual(len(groq_spans), len(selections))
        parents = {s['span_id']: s['name'] for s in spans}
        self.assertTrue(all(parents[s['parent_id']] == 'select' for s in groq_spans))

    def test_rate_limit_stops_run_and_marks_trace_degraded(self):
        error = APIConnectionError(request=httpx.Request('POST', 'https://api.groq.com/openai/v1/chat/completions'))
        self.assertEqual(self.run_planner(3, fail=error), [])
        reason = json.loads(self.db.execute("select detail from decision where kind='provider_error'").fetchone()[0])['reason']
        self.assertIn('Groq request failed', reason)
        self.assertEqual(self.db.execute('select status from agent_trace').fetchone()[0], 'degraded')


    def test_rate_limit_waits_for_retry_after_and_continues(self):
        from groq import RateLimitError
        response = httpx.Response(429, headers={'retry-after': '7'},
                                  request=httpx.Request('POST', 'https://api.groq.com/openai/v1/chat/completions'))
        plans = self.run_planner(2, fail=[RateLimitError('rate limit', response=response, body=None)])
        self.assertTrue(plans)
        self.assertEqual(self.slept, [7.0])
        waited = json.loads(self.db.execute("select detail from decision where kind='rate_limited'").fetchone()[0])
        self.assertEqual((waited['wait_s'], waited['attempt']), (7.0, 1))
        self.assertIsNone(self.db.execute("select 1 from decision where kind='provider_error'").fetchone())
        self.assertEqual(self.db.execute('select status from agent_trace').fetchone()[0], 'ok')


    def test_http_helper_sends_a_real_user_agent(self):
        # Groq's API is behind Cloudflare, which answered the default Python-urllib agent with 403.
        captured = {}

        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, *a): return b'{"ok": true}'

        def fake_urlopen(req, timeout):
            captured.update({k.lower(): v for k, v in req.header_items()})
            return Response()

        with patch.object(integrations, 'urlopen', side_effect=fake_urlopen):
            integrations.request('https://api.groq.com/openai/v1/chat/completions', 'gsk', {'a': 1})
        self.assertNotIn('python-urllib', captured['user-agent'].lower())
        self.assertTrue(captured['user-agent'].startswith('driver-training-optimiser/'))
        self.assertEqual(captured['authorization'], 'Bearer gsk')


if __name__ == '__main__':
    unittest.main()
