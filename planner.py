import json
import os
import random
import uuid
from datetime import date
from time import monotonic, sleep
from typing import TypedDict
import engine
import observability
from engine import Invalid,audit,catalog,evaluate,require,tracking
from integrations import GROQ_DEFAULT_MODEL, model
from moirai_forecast import ForecastUnavailable, project


def fallback_forecast(cutoff, snapshot):
    """Stable metadata for the observed-attendance planning fallback."""
    return {
        'model': 'observed-attendance-baseline',
        'variant': 'Observed attendance rate',
        'anchor': snapshot,
        'trained_through': snapshot,
        'note': 'Moirai was unavailable, so booked sessions use the observed attendance rate.',
        'key': f'observed:{snapshot}:{cutoff}',
    }

STRATEGIES = (
    'Recover shortfalls using spare seats before opening a class.',
    'Move bookings out of crowded classes into less occupied classes of the same course.',
    'Use available qualified trainer windows for new classes and share a class across drivers when possible.',
)


def sample_choices(options, rng, limit=48):
    groups = {'move': [], 'spare_seat': [], 'new_class': []}
    for action in options:
        kind = 'move' if 'from' in action else ('spare_seat' if 'slot' in action else 'new_class')
        groups[kind].append(action)
    # Give every available recovery action a place in the model's context.
    per_group = max(1, limit // 4)
    choices = [action for group in groups.values() for action in rng.sample(group, min(per_group, len(group)))]
    selected = {tuple(action.items()) for action in choices}
    remaining = [action for action in options if tuple(action.items()) not in selected]
    choices.extend(rng.sample(remaining, max(0, min(limit - len(choices), len(remaining)))))
    rng.shuffle(choices)
    return choices


def trainer_clash(action, chosen):
    """True when `action` adds a class that overlaps a different new class for the same trainer in `chosen`.
    Identical new classes (same trainer, course and times) are shared, so they do not clash."""
    if 'trainer' not in action:
        return False
    key = (action['trainer'], action['course'], action['start'], action['end'])
    for other in chosen:
        if 'trainer' not in other:
            continue
        o = (other['trainer'], other['course'], other['start'], other['end'])
        if o[0] == key[0] and o != key and o[2] < key[3] and key[2] < o[3]:
            return True
    return False


def within_burden(db, year, drivers):
    """True when giving each of `drivers` one more change keeps the group-burden gap within the limit."""
    return engine.group_burden(db, year, set(drivers))['gap'] <= engine.BURDEN_LIMIT + 1e-9


def burden_feasible(db, options, cutoff):
    """Drop actions whose driver alone would breach the group-burden limit, so sampling is steered by
    the fairness rule instead of only being rejected by it. Falls back to all options if none qualify."""
    year = int(cutoff[:4])
    ok = {d for d in {a['driver'] for a in options} if within_burden(db, year, [d])}
    kept = [a for a in options if a['driver'] in ok]
    return kept or options


def option_evidence(db, options, targets):
    gaps = {(row['driver_id'], row['course_id']): row for row in targets}
    slots = {row['id']: row for row in db.execute('SELECT * FROM open_seats')}
    evidence = {}
    for action in options:
        destination = slots.get(action.get('slot'))
        course = destination['course_id'] if destination else action['course']
        target = gaps[action['driver'], course]
        item = dict(action=action, course=course, forecast_gap_hours=target['gap'],
                    shift=target['shift_group'], nationality=target['nationality'])
        if destination:
            item.update(start=destination['start'], seats_left=destination['seats_left'],
                        booked=destination['capacity'] - destination['seats_left'])
        if 'from' in action:
            source = slots[action['from']]
            item.update(source_start=source['start'], source_booked=source['capacity'] - source['seats_left'])
        evidence[tuple(action.items())] = item
    return evidence


class PlanningState(TypedDict, total=False):
    results: list[dict]
    candidates: list[dict]
    feedback: list
    actions: list[dict]
    rejection: str | None
    provider_error: str | None
    plans: list[dict]


def planner_mode():
    """Which LLM drives plan selection. Priority: self-hosted Ollama, then Groq, then OpenAI."""
    if os.getenv('OLLAMA_BASE_URL'):
        return 'Ollama'
    if os.getenv('GROQ_API_KEY'):
        return 'Groq'
    return 'OpenAI' if os.getenv('OPENAI_API_KEY') else 'Offline sampler'


class RateLimited(OSError):
    """The provider refused a request for rate limiting; `wait` is its suggested delay in seconds."""
    def __init__(self, provider, wait):
        super().__init__(f'{provider} rate limit (retry after {wait:.0f}s)')
        self.wait = wait


def retry_after(exc, default=10.0):
    try:
        return min(60.0, float(exc.response.headers.get('retry-after', default)))
    except (AttributeError, TypeError, ValueError):
        return default


def select_plan(payload, timeout):
    from pydantic import BaseModel, StrictInt

    class Selection(BaseModel):
        indices: list[StrictInt]

    messages = [
        ('system', 'Select a training redistribution plan using only the indexed choices. '
                   'Return one to eight indices with distinct drivers. Prefer expected hours '
                   'recovered, spread changes across shift and nationality groups, and use prior '
                   'validation feedback to repair rejected choices.'),
        ('human', json.dumps(payload, separators=(',', ':'))),
    ]
    ollama_url = os.getenv('OLLAMA_BASE_URL')
    if ollama_url:
        from httpx import RequestError
        from langchain_ollama import ChatOllama
        from ollama import ResponseError

        selector = ChatOllama(
            base_url=ollama_url, model=os.getenv('OLLAMA_MODEL', 'qwen2.5:7b'),
            temperature=.2, num_ctx=8192, num_predict=128, client_kwargs={'timeout': timeout},
        ).with_structured_output(Selection, method='json_schema', include_raw=True)
        try:
            response = selector.invoke(messages)
        except (RequestError, ResponseError, ConnectionError) as exc:
            raise OSError(f'Ollama request failed ({type(exc).__name__})') from exc
    elif os.getenv('GROQ_API_KEY'):
        from groq import APIError as GroqError, RateLimitError
        from langchain_groq import ChatGroq

        name = os.getenv('GROQ_MODEL', GROQ_DEFAULT_MODEL)
        # gpt-oss models support strict json_schema output on Groq; low reasoning effort keeps
        # hidden reasoning tokens inside the free tier's tokens-per-minute budget.
        extra = dict(reasoning_effort='low') if 'gpt-oss' in name else {}
        selector = ChatGroq(model=name, temperature=.4, timeout=timeout, max_retries=0, **extra).with_structured_output(
            Selection, method='json_schema', strict=True, include_raw=True)
        try:
            response = selector.invoke(messages)
        except RateLimitError as exc:
            raise RateLimited('Groq', retry_after(exc)) from exc
        except GroqError as exc:
            raise OSError(f'Groq request failed ({type(exc).__name__})') from exc
    else:
        from langchain_openai import ChatOpenAI
        from openai import APIError

        selector = ChatOpenAI(model=os.getenv('PLANNER_MODEL', 'gpt-4o-mini'), temperature=.4,
                              timeout=timeout, max_retries=0).with_structured_output(
                                  Selection, method='json_schema', strict=True, include_raw=True)
        try:
            response = selector.invoke(messages)
        except APIError as exc:
            raise OSError(type(exc).__name__) from exc
    parsed = response['parsed']
    return parsed.model_dump() if parsed else None, response['raw'].usage_metadata


def trainer_alert(db, actions, metrics, live, run_id, sample, forecast_label='Moirai'):
    trainers = set()
    for action in actions:
        if 'trainer' in action:
            trainers.add(action['trainer'])
        else:
            trainers.add(db.execute('select trainer_id from session where id=?', (action['slot'],)).fetchone()[0])
        if 'from' in action:
            trainers.add(db.execute('select trainer_id from session where id=?', (action['from'],)).fetchone()[0])
    recipients = ', '.join(db.execute('select name from trainer where id=?', (t,)).fetchone()[0]
                           for t in sorted(trainers))
    facts = (f"For {recipients}: {forecast_label} projects a net change of {metrics['expected_hours']:+.2f} "
             f"training hours across {len(actions)} driver changes. The largest group burden gap "
             f"is {metrics['burden_gap']:.3f} changes per driver.")
    if live:
        openers = ['Training shortfall projected.', 'Some drivers may miss their training target.']
        closings = ['Please review the schedule change details.', 'Please check the affected training sessions.']
        try:
            phrase = model(dict(task='Copy an opener and close from the supplied lists into JSON.',
                                facts=facts, opener=openers, close=closings))
            audit(db, 'model_alert', dict(run_id=run_id, sample=sample, response=phrase))
            require(isinstance(phrase, dict) and phrase.get('opener') in openers and
                    phrase.get('close') in closings, 'Unsupported alert language')
            return phrase['opener'] + ' ' + facts + ' ' + phrase['close']
        except (OSError, ValueError, KeyError, IndexError, TypeError) as err:
            audit(db, 'alert_fallback', dict(run_id=run_id, sample=sample, reason=str(err)))
    return 'Please review this training adjustment. ' + facts


def propose(db, cutoff, n, snapshot):
    from langgraph.graph import END, START, StateGraph

    require(type(n) is int and 1 <= n <= 24, 'Use 1–24 samples')
    run_id = uuid.uuid4().hex
    started = monotonic()
    try:
        projection = project(db, date.fromisoformat(cutoff), date.fromisoformat(snapshot))
        forecast = dict(projection.metadata, key=projection.key)
    except ForecastUnavailable:
        projection = None
        forecast = fallback_forecast(cutoff, snapshot)
    targets, _ = tracking(db, cutoff, projection)
    options = catalog(db, cutoff, targets)
    all_options = len(options)
    options = burden_feasible(db, options, cutoff)
    if not options:
        audit(db, 'no_options', dict(run_id=run_id, cutoff=cutoff, requested=n, forecast=forecast))
        return []
    rng = random.SystemRandom()
    mode = planner_mode()
    live = mode != 'Offline sampler'
    call_limit = 40 if mode == 'Ollama' else 20 if mode == 'Groq' else 12
    # Groq's free tier allows a few calls per minute: send fewer choices and allow time to wait out 429s.
    choice_limit = 16 if mode == 'Groq' else 48
    evidence = option_evidence(db, options, targets) if live else {}
    deadline = monotonic() + (150 if mode == 'Groq' else 90)

    def select(state: PlanningState):
        i = len(state['results'])
        choices = sample_choices(options, rng, choice_limit)
        # Keep previously rejected actions in view when possible, so the model can revise the plan.
        previous = state.get('actions', []) if state.get('rejection') else []
        if previous:
            choices = (previous + [action for action in choices if action not in previous])[:choice_limit]
        if not live:
            by_driver = {}
            year = int(cutoff[:4])
            for action in choices:
                d = action['driver']
                if d in by_driver or not within_burden(db, year, [*by_driver, d]):
                    continue
                if trainer_clash(action, list(by_driver.values())):
                    continue
                by_driver[d] = action
                if len(by_driver) == 3:
                    break
            if not by_driver:
                by_driver = {choices[0]['driver']: choices[0]}
            return dict(actions=list(by_driver.values()), rejection=None)
        compact = mode == 'Groq'
        payload = dict(
            strategy=STRATEGIES[i % len(STRATEGIES)],
            # The indices identify actions, so compact mode leaves the raw action IDs out of the prompt.
            choices=[dict(index=j, **{k: v for k, v in evidence[tuple(action.items())].items()
                                      if not (compact and k == 'action')})
                     for j, action in enumerate(choices)],
            previous_results=state['feedback'][-(2 if compact else 3):],
            rejected_actions=previous,
        )
        for attempt in range(4):
            call_started = monotonic()
            try:
                proposal, usage = select_plan(payload, timeout=min(call_limit, max(.1, deadline - call_started)))
                break
            except RateLimited as err:
                # Wait out the provider's suggested delay while the run's time budget allows.
                if attempt == 3 or monotonic() + err.wait + 5 >= deadline:
                    return dict(actions=[], rejection=None, provider_error=str(err))
                audit(db, 'rate_limited', dict(run_id=run_id, sample=i, mode=mode, wait_s=err.wait, attempt=attempt + 1))
                sleep(err.wait)
            except OSError as err:
                return dict(actions=[], rejection=None, provider_error=str(err))
        audit(db, 'model_selection', dict(run_id=run_id, sample=i, mode=mode,
                                         strategy=STRATEGIES[i % len(STRATEGIES)], choices=choices, response=proposal,
                                         tokens=usage, elapsed_ms=round((monotonic() - call_started) * 1000)))
        ids = proposal.get('indices') if isinstance(proposal, dict) else None
        if not isinstance(ids, list) or not 1 <= len(ids) <= 8 or any(
            type(index) is not int or not 0 <= index < len(choices) for index in ids
        ):
            return dict(actions=[], rejection='Unknown option reference')
        selected, dropped, year = [], [], int(cutoff[:4])
        for index in ids:
            action = choices[index]
            drivers = [a['driver'] for a in selected]
            # Repair: keep the model's choices in order, dropping any that repeat a driver, would push
            # the group-burden gap over the limit, or would double-book a trainer with two different
            # new classes at overlapping times. The checker still validates everything that remains.
            if action['driver'] in drivers or not within_burden(db, year, [*drivers, action['driver']]) \
                    or trainer_clash(action, selected):
                dropped.append(index)
                continue
            selected.append(action)
        if dropped:
            audit(db, 'selection_repaired', dict(run_id=run_id, sample=i, mode=mode, dropped_indices=dropped,
                                                 kept=len(selected)))
        if not selected:
            return dict(actions=[], rejection='Selection breaks the group-burden limit')
        return dict(actions=selected, rejection=None)

    def validate(state: PlanningState):
        i = len(state['results'])
        details = dict(run_id=run_id, sample=i, mode=mode, cutoff=cutoff, actions=state['actions'])
        if state.get('provider_error'):
            reason = state['provider_error']
            audit(db, 'provider_error', dict(details, reason=reason))
            return dict(results=[*state['results'], dict(status='Provider error', reason=reason)])
        actions = state['actions']
        try:
            require(not state['rejection'], state['rejection'])
            signature = json.dumps(sorted(actions, key=lambda a: a['driver']), sort_keys=True)
            require(all(plan['signature'] != signature for plan in state['candidates']), 'Duplicate plan')
            db.execute('savepoint trial')
            try:
                metrics = evaluate(db, actions, cutoff, targets, projection=projection)
            finally:
                db.execute('rollback to trial')
                db.execute('release trial')
        except (Invalid, ValueError, KeyError, IndexError, TypeError) as err:
            reason = str(err)
            audit(db, 'candidate_rejected', dict(details, reason=reason))
            return dict(rejection=reason, feedback=[*state['feedback'], reason],
                        results=[*state['results'], dict(status='Rejected', reason=reason)])
        pid = uuid.uuid4().hex
        audit(db, 'candidate_valid', dict(details, id=pid, **metrics))
        return dict(candidates=[*state['candidates'], dict(id=pid, actions=actions, sample=i,
                                                          signature=signature, **metrics)],
                    results=[*state['results'], dict(status='Valid', score=metrics['score'])],
                    feedback=[*state['feedback'], dict(actions=actions, **metrics)])

    def route(state: PlanningState):
        if state.get('provider_error') or len(state['results']) >= n or monotonic() >= deadline:
            return 'rank'
        return 'select'

    def rank(state: PlanningState):
        plans = []
        for index, candidate in enumerate(sorted(state['candidates'], key=lambda item: -item['score'])):
            plan = candidate.copy()
            sample = plan.pop('sample')
            plan.pop('signature')
            # The top-ranked draft may use the wording helper. Other alerts use the same verified facts.
            alert = trainer_alert(db, plan['actions'], plan,
                                  mode in ('OpenAI', 'Groq') and index == 0 and monotonic() < deadline, run_id, sample,
                                  'Moirai' if projection else 'The observed attendance baseline')
            db.execute('insert into plan(id,cutoff,actions,score,alert,forecast_key) values(?,?,?,?,?,?)',
                       (plan['id'], cutoff, json.dumps(plan['actions']), plan['score'], alert, forecast['key']))
            plans.append(dict(plan, alert=alert))
        reason = ('provider_error' if state.get('provider_error') else
                  'sample_limit' if len(state['results']) == n else 'time_budget')
        audit(db, 'ranked', dict(run_id=run_id, mode=mode, requested=n, catalog_actions=all_options, burden_feasible_actions=len(options), attempted=len(state['results']),
                                cutoff=cutoff, forecast=forecast, results=state['results'],
                                stop_reason=reason, elapsed_ms=round((monotonic() - started) * 1000),
                                ordered_ids=[plan['id'] for plan in plans]))
        return dict(plans=plans)

    graph = StateGraph(PlanningState)
    graph.add_node('select', select)
    graph.add_node('validate', validate)
    graph.add_node('rank', rank)
    graph.add_edge(START, 'select')
    graph.add_edge('select', 'validate')
    graph.add_conditional_edges('validate', route, {'select': 'select', 'rank': 'rank'})
    graph.add_edge('rank', END)
    # LangChain callbacks trace every node and model call; LangSmith receives the same tree when enabled.
    observability.init(db)
    recorder = observability.TraceRecorder(run_id)
    config = dict(recorder.config(mode=mode, cutoff=cutoff, samples=n), recursion_limit=2 * n + 4)
    try:
        result = graph.compile().invoke(dict(results=[], candidates=[], feedback=[]), config=config)
    except Exception as exc:
        recorder.save(db, mode=mode, cutoff=cutoff, samples=n, error=f'{type(exc).__name__}: {exc}')
        raise
    recorder.save(db, mode=mode, cutoff=cutoff, samples=n)
    return result['plans']


def current_plan_forecast(db, cutoff, snapshot):
    require(cutoff >= snapshot, 'The review date is before the current attendance snapshot.')
    projection=project(db,date.fromisoformat(cutoff),date.fromisoformat(snapshot))
    targets,_=tracking(db,cutoff,projection)
    return projection,targets


def plan_forecast(db, plan, snapshot):
    require(plan['forecast_key'],'This plan predates Moirai. Generate fresh options.')
    try:
        projection,targets=current_plan_forecast(db,plan['cutoff'],snapshot)
        current_key=projection.key
    except ForecastUnavailable:
        projection=None
        targets,_=tracking(db,plan['cutoff'],None)
        current_key=fallback_forecast(plan['cutoff'],snapshot)['key']
    require(plan['forecast_key']==current_key,'Moirai forecast changed. Generate fresh options.')
    return projection,targets


def accept(db,pid,snapshot,actor=None):
    p=db.execute('select * from plan where id=?',(pid,)).fetchone()
    require(p,'Unknown plan')
    if p['state']=='accepted':return
    require(p['state']=='in_review','Send the plan for participant review first.')
    require(db.execute('select 1 from plan_review where plan_id=?',(pid,)).fetchone()
            and not db.execute("select 1 from plan_review where plan_id=? and response is not 'approved'",(pid,)).fetchone(),
            'All affected drivers and trainers must approve the plan first.')
    projection,targets=plan_forecast(db,p,snapshot)
    metrics=evaluate(db,json.loads(p['actions']),p['cutoff'],targets,pid,projection=projection)
    require(metrics['score']==p['score'],'Schedule changed. Generate fresh options.')
    db.execute("update plan set state='accepted' where id=?",(pid,))
    db.execute("update plan set state='superseded' where state='offered'")
    forecast = dict(projection.metadata, key=projection.key) if projection else fallback_forecast(p['cutoff'], snapshot)
    audit(db,'accepted',dict(id=pid,actor=actor,forecast=forecast,**metrics))
