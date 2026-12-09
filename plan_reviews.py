"""Participant review and administrator revisions for redistribution plans."""
import json
from uuid import uuid4

from engine import audit, catalog, evaluate, require, rows
from planner import current_plan_forecast, plan_forecast, trainer_alert


def plan_by_id(db, pid):
    require(isinstance(pid, str) and len(pid) <= 64, 'Invalid plan reference.')
    plan = db.execute('select * from plan where id=?', (pid,)).fetchone()
    require(plan, 'Unknown plan.')
    return plan


def describe_actions(db, actions):
    drivers = dict(db.execute('select id,name from driver'))
    courses = dict(db.execute('select id,title from course'))
    trainers = dict(db.execute('select id,name from trainer'))
    sessions = {row['id']: row for row in db.execute('select * from session')}

    def describe(slot):
        return dict(course=courses[slot['course_id']], trainer=trainers[slot['trainer_id']],
                    trainer_id=slot['trainer_id'], start=slot['start'], end=slot['end'])

    result = []
    for action in actions:
        source = sessions.get(action.get('from'))
        destination = sessions[action['slot']] if 'slot' in action else dict(
            trainer_id=action['trainer'], course_id=action['course'], start=action['start'], end=action['end'])
        result.append(dict(driver=drivers[action['driver']], driver_id=action['driver'],
                           kind='move' if source else 'book' if 'slot' in action else 'add',
                           source=describe(source) if source else None, destination=describe(destination)))
    return result


def recipients(change):
    result = {('trainee', change['driver_id']), ('trainer', change['destination']['trainer_id'])}
    if change['source']:
        result.add(('trainer', change['source']['trainer_id']))
    return result


def check_actions(db, actions, cutoff, projection, targets):
    db.execute('savepoint review_check')
    try:
        return evaluate(db, actions, cutoff, targets, projection=projection)
    finally:
        db.execute('rollback to review_check')
        db.execute('release review_check')


def offer(db, pid, snapshot, actor):
    plan = plan_by_id(db, pid)
    if plan['state'] == 'in_review':
        return
    require(plan['state'] == 'offered', 'Only a draft can be sent for review.')
    actions = json.loads(plan['actions'])
    projection, targets = plan_forecast(db, plan, snapshot)
    metrics = check_actions(db, actions, plan['cutoff'], projection, targets)
    require(metrics['score'] == plan['score'], 'The schedule changed. Revise the plan before sending it.')
    reviewers = set().union(*(recipients(change) for change in describe_actions(db, actions)))
    db.executemany('insert into plan_review(plan_id,role,entity) values(?,?,?)',
                   [(pid, role, entity) for role, entity in sorted(reviewers)])
    db.execute("update plan set state='in_review' where id=?", (pid,))
    audit(db, 'plan_sent_for_review', dict(id=pid, actor=actor, reviewers=sorted(reviewers)))


def respond(db, pid, user, response):
    require(isinstance(pid, str) and len(pid) <= 64, 'Invalid plan reference.')
    require(response in ('approved', 'declined'), 'Choose Approve or Decline.')
    key = (pid, user['role'], user['entity'])
    review = db.execute('''select r.response,p.state from plan_review r join plan p on p.id=r.plan_id
                           where r.plan_id=? and r.role=? and r.entity=?''', key).fetchone()
    require(review, 'This proposal is unavailable for your account.')
    if review['response'] == response:
        return
    require(review['state'] == 'in_review' and review['response'] is None, 'This proposal is closed for your account.')
    db.execute('update plan_review set response=?,responded_at=CURRENT_TIMESTAMP where plan_id=? and role=? and entity=?',
               (response, *key))
    if response == 'declined':
        db.execute("update plan set state='declined' where id=?", (pid,))
    audit(db, 'participant_response', dict(id=pid, role=user['role'], entity=user['entity'],
                                          actor=user.get('subject'), response=response))


def override_options(db, pid, snapshot):
    plan = plan_by_id(db, pid)
    require(plan['state'] in ('offered', 'in_review', 'declined'), 'This plan can no longer be revised.')
    _, targets = current_plan_forecast(db, plan['cutoff'], snapshot)
    actions = catalog(db, plan['cutoff'], targets)
    saved = json.loads(plan['actions'])
    choices = [action for action in actions if action not in saved]
    return dict(actions=saved, changes=describe_actions(db, saved),
                choices=[dict(action=action, change=change) for action, change in zip(choices, describe_actions(db, choices))])


def override(db, pid, actions, reason, snapshot, actor):
    plan = plan_by_id(db, pid)
    require(plan['state'] in ('offered', 'in_review', 'declined'), 'This plan can no longer be revised.')
    require(isinstance(reason, str) and 0 < len(reason.strip()) <= 300, 'Enter an override reason of up to 300 characters.')
    # Recalculate the revision from the current forecast and schedule.
    projection, targets = current_plan_forecast(db, plan['cutoff'], snapshot)
    metrics = check_actions(db, actions, plan['cutoff'], projection, targets)
    revision = uuid4().hex
    alert = trainer_alert(db, actions, metrics, False, revision, 0)
    db.execute('insert into plan(id,cutoff,actions,score,alert,forecast_key) values(?,?,?,?,?,?)',
               (revision, plan['cutoff'], json.dumps(actions), metrics['score'], alert, projection.key))
    db.execute("update plan set state='superseded' where id=?", (pid,))
    audit(db, 'admin_override', dict(id=revision, previous_id=pid, actor=actor, reason=reason.strip(),
                                    before=json.loads(plan['actions']), after=actions, **metrics))
    return revision


def participant_offers(db, user):
    role, entity = user['role'], user['entity']
    offers = rows(db, '''select p.id,p.cutoff,p.state,p.actions,r.response from plan_review r
                        join plan p on p.id=r.plan_id where r.role=? and r.entity=?
                        order by (p.state='in_review' and r.response is null) desc,p.rowid desc''', (role, entity))
    for plan in offers:
        plan['changes'] = [change for change in describe_actions(db, json.loads(plan.pop('actions')))
                           if (role, entity) in recipients(change)]
    return offers


def admin_reviews(db):
    plans = rows(db, '''select * from plan where state in ('in_review','declined','accepted','superseded')
        and exists (select 1 from plan_review where plan_id=plan.id)
        order by (state='in_review') desc,rowid desc''')
    for plan in plans:
        plan['reviewers'] = rows(db, '''select r.role,coalesce(d.name,t.name) name,r.response
            from plan_review r left join driver d on r.role='trainee' and r.entity=d.id
            left join trainer t on r.role='trainer' and r.entity=t.id
            where r.plan_id=? order by r.role,r.entity''', (plan['id'],))
        plan['changes'] = describe_actions(db, json.loads(plan['actions']))
    return plans
