import json
import os
import random
import uuid
from datetime import date
from engine import Invalid,audit,catalog,evaluate,require,tracking
from integrations import model
from moirai_forecast import project

STRATEGIES = (
    'Recover shortfalls using spare seats before opening a class.',
    'Move bookings out of crowded classes into less occupied classes of the same course.',
    'Use available qualified trainer windows for new classes and share a class across drivers when possible.',
)


def sample_choices(options, rng):
    groups = {'move': [], 'spare_seat': [], 'new_class': []}
    for action in options:
        kind = 'move' if 'from' in action else ('spare_seat' if 'slot' in action else 'new_class')
        groups[kind].append(action)
    # Give every available recovery action a place in the model's context.
    choices = [action for group in groups.values() for action in rng.sample(group, min(12, len(group)))]
    selected = {tuple(action.items()) for action in choices}
    remaining = [action for action in options if tuple(action.items()) not in selected]
    choices.extend(rng.sample(remaining, min(48 - len(choices), len(remaining))))
    rng.shuffle(choices)
    return choices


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


def propose(db,cutoff,n,snapshot):
    require(type(n) is int and 1<=n<=24,'Use 1–24 samples')
    run_id = uuid.uuid4().hex
    projection=project(db,date.fromisoformat(cutoff),date.fromisoformat(snapshot))
    targets,_=tracking(db,cutoff,projection)
    options=catalog(db,cutoff,targets)
    if not options:
        audit(db,"no_options",dict(run_id=run_id,cutoff=cutoff,requested=n,forecast=projection.metadata))
        return []
    rng=random.SystemRandom()
    live=bool(os.getenv('OPENAI_API_KEY'))
    mode='OpenAI' if live else 'offline sampler'
    evidence = option_evidence(db, options, targets) if live else {}
    results=[]; valid=[]; feedback=[]; seen=set()
    for i in range(n):
        choices=sample_choices(options,rng)
        actions=None
        try:
            if live:
                proposal = model(dict(
                    task='Return {"indices":[...]} selecting 1–8 options with distinct drivers. '
                         'Use only the supplied choices. Prioritize recovery hours and balance group burden. '
                         'Avoid repeating previously validated actions.',
                    strategy=STRATEGIES[i % len(STRATEGIES)],
                    choices=[dict(index=j, **evidence[tuple(action.items())]) for j, action in enumerate(choices)],
                    previous_results=feedback[-3:],
                ))
                audit(db,'model_selection',dict(run_id=run_id,sample=i,choices=choices,response=proposal))
                ids=proposal.get('indices') if isinstance(proposal,dict) else None
                require(isinstance(ids,list) and 1<=len(ids)<=8 and all(type(j) is int and 0<=j<len(choices) for j in ids),'Unknown option reference')
                actions=[choices[j] for j in ids]
            else:
                actions=[]; drivers=set()
                for a in choices:
                    if a['driver'] in drivers:continue
                    drivers.add(a['driver']); actions.append(a)
                    if len(actions)>=3:break
            db.execute('savepoint trial')
            try:metrics=evaluate(db,actions,cutoff,targets,projection=projection)
            finally:
                db.execute('rollback to trial'); db.execute('release trial')
            signature=json.dumps(sorted(actions,key=lambda a:a['driver']),sort_keys=True)
            require(signature not in seen,'Duplicate plan')
            seen.add(signature)
            trainers=set()
            for action in actions:
                if 'trainer' in action: trainers.add(action['trainer'])
                else: trainers.add(db.execute('select trainer_id from session where id=?',(action['slot'],)).fetchone()[0])
                if 'from' in action: trainers.add(db.execute('select trainer_id from session where id=?',(action['from'],)).fetchone()[0])
            recipients=', '.join(db.execute('select name from trainer where id=?',(t,)).fetchone()[0] for t in sorted(trainers))
            facts=(f"For {recipients}: Moirai projects a net change of {metrics['expected_hours']:+.2f} "
                   f"training hours across {len(actions)} driver changes. The largest group burden gap "
                   f"is {metrics['burden_gap']:.3f} changes per driver.")
            alert='Please review this training adjustment. '+facts
            if live:
                # A bounded language grammar keeps free-text entities and unsupported numerical claims out of alerts.
                openers = ['Training shortfall projected.', 'Some drivers may miss their training target.']
                closings = ['Please review the schedule change details.', 'Please check the affected training sessions.']
                try:
                    phrase = model(dict(task='Choose an opener and closing for the trainer alert. Return JSON with opener and close copied from the supplied lists.',
                                        facts=facts, opener=openers, close=closings))
                    audit(db, 'model_alert', dict(run_id=run_id, sample=i, response=phrase))
                    require(isinstance(phrase,dict) and phrase.get('opener') in openers and
                            phrase.get('close') in closings, 'Unsupported alert language')
                    alert = phrase['opener'] + ' ' + facts + ' ' + phrase['close']
                except (OSError, ValueError, KeyError, IndexError, TypeError) as err:
                    audit(db, 'alert_fallback', dict(run_id=run_id, sample=i, reason=str(err)))
            pid=uuid.uuid4().hex
            db.execute('insert into plan(id,cutoff,actions,score,alert,forecast_key) values(?,?,?,?,?,?)',
                       (pid,cutoff,json.dumps(actions),metrics['score'],alert,projection.key))
            valid.append(dict(id=pid,actions=actions,alert=alert,**metrics))
            results.append(dict(status="Valid",score=metrics["score"]))
            feedback.append(dict(actions=actions, **metrics))
            audit(db,'candidate_valid',dict(run_id=run_id,sample=i,id=pid,mode=mode,cutoff=cutoff,actions=actions,**metrics))
        except (Invalid,ValueError,KeyError,IndexError,TypeError) as err:
            results.append(dict(status="Rejected",reason=str(err)))
            feedback.append(str(err))
            audit(db,'candidate_rejected',dict(run_id=run_id,sample=i,mode=mode,actions=actions,reason=str(err)))
        except OSError as err:
            results.append(dict(status='Provider error',reason=str(err)))
            audit(db,'provider_error',dict(run_id=run_id,sample=i,reason=str(err)))
            break
    valid.sort(key=lambda p:-p['score'])
    audit(db,'ranked',dict(run_id=run_id,mode=mode,requested=n,attempted=len(results),
                          cutoff=cutoff,forecast=projection.metadata,results=results,ordered_ids=[p['id'] for p in valid]))
    return valid

def accept(db,pid,snapshot):
    p=db.execute('select * from plan where id=?',(pid,)).fetchone()
    require(p,'Unknown plan')
    if p['state']=='accepted':return
    require(p['state']=='offered','Plan is closed')
    require(p['forecast_key'],'This plan predates Moirai. Generate fresh options.')
    projection=project(db,date.fromisoformat(p['cutoff']),date.fromisoformat(snapshot))
    require(p['forecast_key']==projection.key,'Moirai forecast changed. Generate fresh options.')
    targets,_=tracking(db,p['cutoff'],projection)
    metrics=evaluate(db,json.loads(p['actions']),p['cutoff'],targets,pid,projection=projection)
    require(metrics['score']==p['score'],'Schedule changed. Generate fresh options.')
    db.execute("update plan set state='accepted' where id=?",(pid,))
    db.execute("update plan set state='superseded' where state='offered'")
    audit(db,'accepted',dict(id=pid,forecast=projection.metadata,**metrics))
