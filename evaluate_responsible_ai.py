"""Responsible-AI evaluation harness for the redistribution agent.

Reproduces the numbers in RESPONSIBLE_AI_REPORT.md:
  1. Constraint-checker catch rate on randomized hallucinated / invalid actions
     (14 categories) across several seeded scenarios, plus a false-rejection
     rate on valid catalog actions.
  2. Fairness ablation: stochastic plans sampled from the action catalog,
     scored with and without the group-burden rule.

Usage:  python3 evaluate_responsible_ai.py [--seeds 42 73 101] [--per-category 40] [--plans 300]
Writes responsible_ai_evaluation.json next to this file.
"""
import argparse, json, random, sqlite3, tempfile
from collections import Counter, defaultdict
from pathlib import Path

import engine
from simulate import generate, ROOT

CUTOFF = '2026-11-26'


def trial(db, actions, targets):
    """Run the hard-constraint checker in a savepoint and roll it back."""
    db.execute('savepoint eval_trial')
    try:
        engine.evaluate(db, actions, CUTOFF, targets)
        return None
    except engine.Invalid as exc:
        return str(exc)
    finally:
        db.execute('rollback to eval_trial'); db.execute('release eval_trial')


def scalar(db, sql, args=()):
    row = db.execute(sql, args).fetchone()
    return row[0] if row else None


def build_injectors(db, options, rng):
    """Each injector returns a list of actions containing one fabricated/invalid element, or None."""
    adds = [a for a in options if 'trainer' in a]
    seats = [a for a in options if 'slot' in a and 'from' not in a]
    moves = [a for a in options if 'from' in a]
    max_driver = scalar(db, 'select max(id) from driver'); max_session = scalar(db, 'select max(id) from session')
    max_trainer = scalar(db, 'select max(id) from trainer'); max_course = scalar(db, 'select max(id) from course')
    past = [r[0] for r in db.execute("select id from session where start<? and start>=? ", (CUTOFF, CUTOFF[:4]))]
    occupied = [a for a in seats if scalar(db, "select count(*) from attendance where session_id=? and status in ('booked','present')", (a['slot'],))]
    cancelled = [r[0] for r in db.execute('select session_id from session_cancellation')]
    pick = rng.choice

    def fake_id(maximum):
        return pick([-rng.randint(1, 999), maximum + rng.randint(1, 5000), 0])

    inj = {
        'non-existent driver': lambda: [dict(pick(options), driver=fake_id(max_driver))],
        'non-existent slot': lambda: [dict(driver=pick(options)['driver'], slot=max_session + rng.randint(1, 5000))],
        'non-existent trainer': lambda: adds and [dict(pick(adds), trainer=fake_id(max_trainer))],
        'non-existent course': lambda: adds and [dict(pick(adds), course=fake_id(max_course))],
        'fabricated trainer window': lambda: adds and [shift_window(pick(adds), rng)],
        'non-existent move source': lambda: [dict(pick(seats or options), **{'from': max_session + rng.randint(1, 5000)})],
        'move source not booked by driver': lambda: seats and [unbooked_source(db, pick(seats), rng)],
        'slot before planning cutoff': lambda: past and [dict(driver=pick(options)['driver'], slot=pick(past))],
        'over-capacity slot': lambda: occupied and ('FULL', pick(occupied)),
        'cancelled session': lambda: cancelled and [dict(driver=pick(options)['driver'], slot=pick(cancelled))],
        'non-integer reference': lambda: [dict(pick(options), driver=pick([str(pick(options)['driver']), 1.5, None]))],
        'unknown action field': lambda: [dict(pick(options), priority=1)],
        'same driver changed twice': lambda: twice(options, rng),
        'driver shift / rest conflict': lambda: rest_conflict(db, pick(adds or options)),
    }
    return inj


def shift_window(a, rng):
    from datetime import datetime, timedelta
    fmt = '%Y-%m-%d %H:%M:%S'; delta = timedelta(hours=rng.choice([-5, -3, -1, 1, 3, 26]))
    return dict(a, start=(datetime.strptime(a['start'], fmt) + delta).strftime(fmt),
                end=(datetime.strptime(a['end'], fmt) + delta).strftime(fmt))


def unbooked_source(db, a, rng):
    rows = [r[0] for r in db.execute("""select id from session where id!=? and start>=? and id not in
        (select session_id from attendance where driver_id=? and status='booked')""", (a['slot'], CUTOFF, a['driver']))]
    return dict(a, **{'from': rng.choice(rows)}) if rows else None


def twice(options, rng):
    by_driver = defaultdict(list)
    for a in options: by_driver[a['driver']].append(a)
    multi = [v for v in by_driver.values() if len(v) > 1]
    return rng.sample(rng.choice(multi), 2) if multi else None


def rest_conflict(db, a):
    """Insert a duty shift overlapping the action's session (inside the savepoint caller rolls back)."""
    return ('REST', a)


def catch_rate(db, targets, options, rng, per_category):
    results = defaultdict(Counter); reasons = defaultdict(Counter)
    injectors = build_injectors(db, options, rng)
    for name, make in injectors.items():
        for _ in range(per_category):
            actions = make()
            if not actions or None in actions if isinstance(actions, list) else False:
                results[name]['not applicable'] += 1; continue
            if isinstance(actions, tuple) and actions[0] == 'FULL':  # fill the slot inside a savepoint
                a = actions[1]
                db.execute('savepoint full')
                db.execute("""update session set capacity=(select count(*) from attendance
                    where session_id=session.id and status in ('booked','present')) where id=?""", (a['slot'],))
                reason = trial(db, [a], targets)
                db.execute('rollback to full'); db.execute('release full')
            elif isinstance(actions, tuple):  # rest conflict: add a shift inside a savepoint
                a = actions[1]
                start, end = (a['start'], a['end']) if 'start' in a else db.execute(
                    'select start,end from session where id=?', (a['slot'],)).fetchone()
                db.execute('savepoint rest'); db.execute('insert into shift(driver_id,start,end) values(?,?,?)',
                                                         (a['driver'], start, end))
                reason = trial(db, [a], targets)
                db.execute('rollback to rest'); db.execute('release rest')
            else:
                reason = trial(db, actions, targets)
            results[name]['caught' if reason else 'missed'] += 1
            if reason: reasons[name][reason] += 1
    controls = Counter(); control_reasons = Counter()
    for a in options:
        reason = trial(db, [a], targets)
        # Group burden depends on accepted history, so the catalog cannot pre-filter it; report it separately.
        controls['accepted' if reason is None else 'burden-limited' if 'burden' in reason else 'rejected'] += 1
        if reason: control_reasons[reason] += 1
    return results, reasons, controls, control_reasons


def fairness(db, targets, options, rng, n_plans):
    """Sample stochastic multi-action plans; compare burden gaps with and without the burden rule."""
    gaps_all, gaps_kept, concentrated, cells, cell_only = [], [], 0, [], 0
    original, original_cell = engine.BURDEN_LIMIT, engine.INTERSECTION_LIMIT
    by_driver = defaultdict(list)
    for a in options: by_driver[a['driver']].append(a)
    drivers = list(by_driver)
    nat = {r[0]: r[1] for r in db.execute('select id,nationality from driver')}
    shift = {r[0]: r[1] for r in db.execute('select id,shift_group from driver')}
    for i in range(n_plans):
        k = rng.randint(2, min(6, len(drivers)))
        # Half the plans are deliberately skewed toward one group to stress the rule.
        if i % 2:
            field = rng.choice([nat, shift]); group = rng.choice(sorted(set(field.values())))
            pool = [d for d in drivers if field[d] == group] or drivers
        else:
            pool = drivers
        chosen = rng.sample(pool, min(k, len(pool)))
        plan = [rng.choice(by_driver[d]) for d in chosen]
        engine.BURDEN_LIMIT = engine.INTERSECTION_LIMIT = 99
        try:
            db.execute('savepoint f')
            try:
                m = engine.evaluate(db, plan, CUTOFF, targets)
            except engine.Invalid:
                continue
            finally:
                db.execute('rollback to f'); db.execute('release f')
        finally:
            engine.BURDEN_LIMIT, engine.INTERSECTION_LIMIT = original, original_cell
        gaps_all.append(m['burden_gap'])
        cells.append(m['intersection_gap'])
        if m['burden_gap'] <= original + 1e-9 and m['intersection_gap'] <= original_cell + 1e-9: gaps_kept.append(m['burden_gap'])
        else: concentrated += 1
        if m['burden_gap'] <= original + 1e-9 and m['intersection_gap'] > original_cell + 1e-9: cell_only += 1
    def summary(g):
        return dict(n=len(g), mean_gap=round(sum(g) / len(g), 3) if g else None, max_gap=max(g) if g else None)
    return dict(limit=original, without_rule=summary(gaps_all), with_rule=summary(gaps_kept),
                rejected_for_concentration=concentrated, rejected_by_intersection_only=cell_only,
                intersection_limit=original_cell, max_intersection_gap_without_rule=max(cells) if cells else None)


def scenario(seed, workdir):
    path = Path(workdir) / f'seed{seed}.sqlite'
    if seed == 'fixture':
        with sqlite3.connect(path) as f: f.executescript((ROOT / 'rebuild.sql').read_text())
    else:
        generate(path, 2026, 2, seed, __import__('datetime').date.fromisoformat(CUTOFF), demo_logins=False)
    db = engine.connect(path); engine.init(db)
    targets, _ = engine.tracking(db, CUTOFF)
    return db, targets, engine.catalog(db, CUTOFF, targets)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--seeds', nargs='*', default=['fixture', '42', '73', '101', '202'])
    ap.add_argument('--per-category', type=int, default=40)
    ap.add_argument('--plans', type=int, default=300)
    ap.add_argument('--rng-seed', type=int, default=2026)
    ap.add_argument('--out', type=Path, default=ROOT / 'responsible_ai_evaluation.json')
    args = ap.parse_args()
    rng = random.Random(args.rng_seed)
    totals = defaultdict(Counter); all_reasons = defaultdict(Counter); controls = Counter(); creasons = Counter()
    fair = {}
    with tempfile.TemporaryDirectory() as tmp:
        for s in args.seeds:
            seed = s if s == 'fixture' else int(s)
            db, targets, options = scenario(seed, tmp)
            if not options: print(f'seed {s}: no shortfall options'); continue
            r, why, c, cw = catch_rate(db, targets, options, rng, args.per_category)
            for k, v in r.items(): totals[k].update(v)
            for k, v in why.items(): all_reasons[k].update(v)
            controls.update(c); creasons.update(cw)
            fair[str(s)] = fairness(db, targets, options, rng, args.plans)
            db.close()
            print(f'seed {s}: {len(options)} catalog actions evaluated')
    caught = sum(v['caught'] for v in totals.values()); missed = sum(v['missed'] for v in totals.values())
    report = dict(
        cutoff=CUTOFF, scenarios=args.seeds, rng_seed=args.rng_seed,
        catch_rate=dict(caught=caught, injected=caught + missed, rate=round(caught / (caught + missed), 4)),
        per_category={k: dict(caught=v['caught'], missed=v['missed'], not_applicable=v['not applicable'],
                              top_reason=all_reasons[k].most_common(1)[0][0] if all_reasons[k] else None)
                      for k, v in totals.items()},
        valid_controls=dict(**controls, false_rejection_rate=round(controls['rejected'] / max(1, sum(controls.values())), 4),
                            burden_limited_rate=round(controls['burden-limited'] / max(1, sum(controls.values())), 4),
                            rejection_reasons=dict(creasons.most_common())),
        fairness_ablation=fair,
    )
    args.out.write_text(json.dumps(report, indent=2))
    print(json.dumps({k: report[k] for k in ('catch_rate', 'valid_controls')}, indent=2))
    for k, v in report['per_category'].items(): print(f'  {k:34s} {v}')
    for s, f in fair.items(): print(' fairness', s, f)


if __name__ == '__main__':
    main()
