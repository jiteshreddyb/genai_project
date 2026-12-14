"""Agent observability: LangChain callback tracing stored in SQLite, plus LangSmith status.

Every planner run passes a `TraceRecorder` to the LangGraph `invoke` config. LangChain propagates
callbacks into each graph node and into the ChatGroq / ChatOllama / ChatOpenAI calls made inside them, so the
recorder sees the whole tree: graph -> select / validate / rank nodes -> model calls. Spans are
buffered in memory (callbacks can arrive from worker threads) and written once the run finishes.

When LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set, LangChain sends the same run tree to
LangSmith. The root LangChain run id is stored, so the admin panel can link each local trace to
its LangSmith trace.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone

from langchain_core.callbacks import BaseCallbackHandler

TRACE_NAME = 'training-redistribution-agent'

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_trace(
    run_id TEXT PRIMARY KEY, started TEXT NOT NULL, mode TEXT, model TEXT, cutoff TEXT, samples INTEGER,
    root_run_id TEXT, duration_ms REAL, status TEXT, error TEXT, valid INTEGER, rejected INTEGER,
    llm_calls INTEGER, llm_errors INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER,
    langsmith INTEGER, langsmith_project TEXT);
CREATE TABLE IF NOT EXISTS agent_span(
    run_id TEXT NOT NULL, span_id TEXT NOT NULL, parent_id TEXT, name TEXT, kind TEXT,
    start_ms REAL, duration_ms REAL, status TEXT, prompt_tokens INTEGER, completion_tokens INTEGER,
    error TEXT, PRIMARY KEY(run_id, span_id));
CREATE INDEX IF NOT EXISTS agent_trace_started ON agent_trace(started);
"""


def init(db):
    db.executescript(SCHEMA)


def normalize_env():
    """Strip stray whitespace (e.g. a newline pasted into a dashboard field) from tracing settings,
    so LangChain's own tracer sees the same values the status panel reports."""
    for name in ('LANGSMITH_TRACING', 'LANGCHAIN_TRACING_V2', 'LANGSMITH_API_KEY', 'LANGCHAIN_API_KEY',
                 'LANGSMITH_PROJECT', 'LANGCHAIN_PROJECT', 'LANGSMITH_ENDPOINT', 'LANGCHAIN_ENDPOINT'):
        value = os.environ.get(name)
        if value is not None and value != value.strip():
            os.environ[name] = value.strip()


normalize_env()


def langsmith_status():
    """Whether LangChain will export traces to LangSmith, without revealing the key."""
    flag = (os.getenv('LANGSMITH_TRACING') or os.getenv('LANGCHAIN_TRACING_V2') or '').strip().lower() in ('1', 'true', 'yes')
    key = bool((os.getenv('LANGSMITH_API_KEY') or os.getenv('LANGCHAIN_API_KEY') or '').strip())
    return dict(
        enabled=flag and key, tracing_flag=flag, api_key_set=key,
        project=os.getenv('LANGSMITH_PROJECT') or os.getenv('LANGCHAIN_PROJECT') or 'default',
        endpoint=os.getenv('LANGSMITH_ENDPOINT') or os.getenv('LANGCHAIN_ENDPOINT') or 'https://api.smith.langchain.com',
    )


def model_label(mode):
    if mode == 'Ollama':
        return os.getenv('OLLAMA_MODEL', 'qwen2.5:7b')
    if mode == 'Groq':
        return os.getenv('GROQ_MODEL', 'openai/gpt-oss-20b')
    if mode == 'OpenAI':
        return os.getenv('PLANNER_MODEL', 'gpt-4o-mini')
    return 'none (offline sampler)'


def _usage(response):
    """Prompt and completion tokens from an LLMResult, across OpenAI and Ollama shapes."""
    prompt = completion = 0
    output = getattr(response, 'llm_output', None) or {}
    usage = output.get('token_usage') or output.get('usage') or {}
    prompt += usage.get('prompt_tokens') or usage.get('input_tokens') or 0
    completion += usage.get('completion_tokens') or usage.get('output_tokens') or 0
    if not (prompt or completion):
        for batch in getattr(response, 'generations', None) or []:
            for generation in batch:
                meta = getattr(getattr(generation, 'message', None), 'usage_metadata', None) or {}
                prompt += meta.get('input_tokens') or 0
                completion += meta.get('output_tokens') or 0
    return prompt, completion


class TraceRecorder(BaseCallbackHandler):
    """Collects LangChain run events for one planner run."""
    raise_error = False

    def __init__(self, run_id):
        self.run_id = run_id
        self.origin = time.monotonic()
        self.spans = {}
        self.root = None
        self.lock = threading.Lock()

    def _now(self):
        return (time.monotonic() - self.origin) * 1000

    def _start(self, run_id, parent_run_id, name, kind):
        with self.lock:
            if parent_run_id is None and self.root is None:
                self.root = str(run_id)
            self.spans[str(run_id)] = dict(span_id=str(run_id), parent_id=str(parent_run_id) if parent_run_id else None,
                                           name=name, kind=kind, start_ms=self._now(), duration_ms=None,
                                           status='running', prompt_tokens=0, completion_tokens=0, error=None)

    def _end(self, run_id, status='ok', error=None, tokens=(0, 0)):
        with self.lock:
            span = self.spans.get(str(run_id))
            if not span:
                return
            span.update(duration_ms=self._now() - span['start_ms'], status=status,
                        error=error[:500] if error else None, prompt_tokens=tokens[0], completion_tokens=tokens[1])

    @staticmethod
    def _name(serialized, kwargs, fallback):
        return kwargs.get('name') or (serialized or {}).get('name') or ((serialized or {}).get('id') or [fallback])[-1]

    # Chains: the LangGraph graph, its nodes, routers and runnable sequences.
    def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, **kwargs):
        self._start(run_id, parent_run_id, self._name(serialized, kwargs, 'chain'), 'chain')

    def on_chain_end(self, outputs, *, run_id, **kwargs):
        self._end(run_id)

    def on_chain_error(self, error, *, run_id, **kwargs):
        self._end(run_id, 'error', f'{type(error).__name__}: {error}')

    # Model calls (ChatGroq / ChatOllama / ChatOpenAI).
    def on_chat_model_start(self, serialized, messages, *, run_id, parent_run_id=None, **kwargs):
        self._start(run_id, parent_run_id, self._name(serialized, kwargs, 'chat_model'), 'llm')

    def on_llm_start(self, serialized, prompts, *, run_id, parent_run_id=None, **kwargs):
        self._start(run_id, parent_run_id, self._name(serialized, kwargs, 'llm'), 'llm')

    def on_llm_end(self, response, *, run_id, **kwargs):
        self._end(run_id, tokens=_usage(response))

    def on_llm_error(self, error, *, run_id, **kwargs):
        self._end(run_id, 'error', f'{type(error).__name__}: {error}')

    def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, **kwargs):
        self._start(run_id, parent_run_id, self._name(serialized, kwargs, 'tool'), 'tool')

    def on_tool_end(self, output, *, run_id, **kwargs):
        self._end(run_id)

    def on_tool_error(self, error, *, run_id, **kwargs):
        self._end(run_id, 'error', f'{type(error).__name__}: {error}')

    def config(self, *, mode, cutoff, samples):
        """RunnableConfig fields for graph.invoke: callbacks plus LangSmith run name, tags and metadata."""
        return dict(callbacks=[self], run_name=TRACE_NAME, tags=['planner', mode.lower().replace(' ', '-')],
                    metadata=dict(app_run_id=self.run_id, mode=mode, model=model_label(mode), cutoff=cutoff, samples=samples))

    def save(self, db, *, mode, cutoff, samples, error=None):
        """Write the trace and its spans. Call after invoke returns or raises."""
        with self.lock:
            spans = [dict(s) for s in self.spans.values()]
        llm = [s for s in spans if s['kind'] == 'llm']
        counts = dict(db.execute("""select kind,count(*) from decision
            where kind in ('candidate_valid','candidate_rejected','provider_error') and json_extract(detail,'$.run_id')=? group by kind""",
                                 (self.run_id,)).fetchall())
        # Degraded: a model call failed or the provider refused (e.g. a 429 free-tier rate limit).
        degraded = counts.get('provider_error') or any(s['status'] == 'error' for s in llm)
        status = 'error' if error else ('degraded' if degraded else 'ok')
        ls = langsmith_status()
        with db:
            db.execute("""insert or replace into agent_trace values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                self.run_id, datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'), mode, model_label(mode), cutoff,
                samples, self.root, round(self._now(), 1), status, str(error)[:500] if error else None,
                counts.get('candidate_valid', 0), counts.get('candidate_rejected', 0), len(llm),
                sum(s['status'] == 'error' for s in llm), sum(s['prompt_tokens'] for s in llm),
                sum(s['completion_tokens'] for s in llm), int(ls['enabled']), ls['project'] if ls['enabled'] else None))
            db.executemany('insert or replace into agent_span values(?,?,?,?,?,?,?,?,?,?,?)', [
                (self.run_id, s['span_id'], s['parent_id'], s['name'], s['kind'], round(s['start_ms'], 1),
                 round(s['duration_ms'], 1) if s['duration_ms'] is not None else None,
                 s['status'], s['prompt_tokens'], s['completion_tokens'], s['error']) for s in spans])


def _percentile(values, q):
    if not values:
        return None
    values = sorted(values)
    return round(values[min(len(values) - 1, int(q * (len(values) - 1) + .5))], 1)


_url_cache = {}


def langsmith_url(root_run_id, project):
    """Best-effort link to the LangSmith trace. Returns None if LangSmith is unreachable."""
    if not root_run_id or not langsmith_status()['enabled']:
        return None
    if root_run_id in _url_cache:
        return _url_cache[root_run_id]
    try:
        from langsmith import Client
        url = Client(timeout_ms=3000).read_run(root_run_id).url
    except Exception:  # LangSmith may not have ingested the run yet, or the network is down.
        url = None
    if url:
        _url_cache[root_run_id] = url
    return url


def overview(db, limit=25):
    init(db)
    rows = [dict(r) for r in db.execute('select * from agent_trace order by started desc limit ?', (limit,))]
    window = [dict(r) for r in db.execute('select * from agent_trace order by started desc limit 100')]
    llm_latency = [r[0] for r in db.execute("""select s.duration_ms from agent_span s
        join (select run_id from agent_trace order by started desc limit 100) t using(run_id)
        where s.kind='llm' and s.duration_ms is not null""")]
    attempted = sum((r['valid'] or 0) + (r['rejected'] or 0) for r in window)
    summary = dict(
        runs=len(window),
        p50_run_ms=_percentile([r['duration_ms'] for r in window if r['duration_ms'] is not None], .5),
        p95_run_ms=_percentile([r['duration_ms'] for r in window if r['duration_ms'] is not None], .95),
        p50_llm_ms=_percentile(llm_latency, .5), p95_llm_ms=_percentile(llm_latency, .95),
        llm_calls=sum(r['llm_calls'] or 0 for r in window),
        llm_error_rate=round(sum(r['llm_errors'] or 0 for r in window) / max(1, sum(r['llm_calls'] or 0 for r in window)), 4),
        tokens=sum((r['prompt_tokens'] or 0) + (r['completion_tokens'] or 0) for r in window),
        candidate_pass_rate=round(sum(r['valid'] or 0 for r in window) / attempted, 4) if attempted else None,
        failed_runs=sum(r['status'] == 'error' for r in window),
    )
    for r in rows[:10]:
        r['langsmith_url'] = langsmith_url(r['root_run_id'], r['langsmith_project']) if r['langsmith'] else None
    return dict(langsmith=langsmith_status(), summary=summary, runs=rows)


def spans(db, run_id):
    init(db)
    trace = db.execute('select * from agent_trace where run_id=?', (run_id,)).fetchone()
    if not trace:
        raise ValueError('Unknown trace')
    rows = [dict(r) for r in db.execute('select * from agent_span where run_id=? order by start_ms', (run_id,))]
    # Depth for an indented waterfall.
    by_id = {r['span_id']: r for r in rows}
    for r in rows:
        depth, parent = 0, r['parent_id']
        while parent in by_id and depth < 20:
            depth, parent = depth + 1, by_id[parent]['parent_id']
        r['depth'] = depth
    trace = dict(trace)
    trace['langsmith_url'] = langsmith_url(trace['root_run_id'], trace['langsmith_project']) if trace['langsmith'] else None
    return dict(trace=trace, spans=rows)
