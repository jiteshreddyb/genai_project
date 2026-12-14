"""Tracking, reference resolution, transaction-safe plan validation and audit."""
import math
from collections import defaultdict
from datetime import date, timedelta
import json
import sqlite3
import uuid

def rows(db,sql,args=()):
    return [dict(r) for r in db.execute(sql,args)]

def connect(path):
    db=sqlite3.connect(path,timeout=30)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db

def init(db):
    from reschedule import init_reschedule
    init_reschedule(db)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS decision(id INTEGER PRIMARY KEY,ts TEXT DEFAULT CURRENT_TIMESTAMP,kind TEXT,detail TEXT);
    CREATE TABLE IF NOT EXISTS plan(id TEXT PRIMARY KEY,cutoff TEXT,actions TEXT,score REAL,alert TEXT,state TEXT DEFAULT 'offered',forecast_key TEXT);
    CREATE TABLE IF NOT EXISTS burden(driver_id INTEGER REFERENCES driver,year INTEGER,plan_id TEXT REFERENCES plan);
    CREATE TABLE IF NOT EXISTS calendar_queue(session_id INTEGER PRIMARY KEY REFERENCES session,revision INTEGER DEFAULT 1,synced INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS trainee_calendar_event(
        driver_id INTEGER REFERENCES driver, calendar_id TEXT, session_id INTEGER REFERENCES session,
        event_id TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(driver_id,calendar_id,session_id));
    CREATE TABLE IF NOT EXISTS sandbox_event(
        id TEXT PRIMARY KEY, session_id INTEGER NOT NULL, summary TEXT NOT NULL, description TEXT NOT NULL,
        start TEXT NOT NULL, end TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS setting(key TEXT PRIMARY KEY,value TEXT);
    CREATE TABLE IF NOT EXISTS message(
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        audience TEXT NOT NULL CHECK(audience IN ('all','trainer','trainee')),
        published INTEGER NOT NULL DEFAULT 1,
        created_by TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        archived_at TEXT
    );
    CREATE INDEX IF NOT EXISTS message_audience ON message(audience,published,created_at);
    """)
    with db:
        db.execute('begin immediate')
        if 'forecast_key' not in {column['name'] for column in db.execute('pragma table_info(plan)')}:
            db.execute('alter table plan add column forecast_key TEXT')
        init_plan_reviews(db)
    if not db.execute("select 1 from setting where key='namespace'").fetchone():
        with db:
            db.execute("insert into setting values('namespace',?)",(uuid.uuid4().hex,))
            # Explicit synthetic reserve availability, every Wednesday during the planning horizon.
            years=[r[0] for r in db.execute('select distinct year from target')]
            for y in years:
                day=date(y,1,1)
                day+=timedelta((2-day.weekday())%7)
                while day.year==y:
                    db.execute("insert or ignore into trainer_window select id,?,? from trainer",(f'{day} 15:00:00',f'{day} 17:00:00'))
                    day+=timedelta(7)

def init_plan_reviews(db):
    db.execute("""CREATE TABLE IF NOT EXISTS plan_review(
        plan_id TEXT NOT NULL REFERENCES plan(id),
        role TEXT NOT NULL CHECK(role IN ('trainer','trainee')),
        entity INTEGER NOT NULL,
        response TEXT CHECK(response IN ('approved','declined')),
        responded_at TEXT,
        PRIMARY KEY(plan_id,role,entity))""")
    db.execute('CREATE INDEX IF NOT EXISTS plan_review_account ON plan_review(role,entity)')

def audit(db,kind,data):
    db.execute('insert into decision(kind,detail) values(?,?)',(kind,json.dumps(data)))

def trainer_alerts(db, trainer_id):
    """Return approved alerts for trainers on either side of a booking change."""
    return rows(db, """select p.cutoff, p.alert from plan p
        where p.state='accepted' and not exists (select 1 from plan_review where plan_id=p.id) and exists (
            select 1 from json_each(p.actions) a
            left join session source on source.id=json_extract(a.value,'$.from')
            left join session destination on destination.id=json_extract(a.value,'$.slot')
            where ? in (source.trainer_id, destination.trainer_id, json_extract(a.value,'$.trainer'))
        ) order by p.rowid desc limit 20""", (trainer_id,))

def calendar_years(db):
    return [r[0] for r in db.execute('select distinct year from target order by year')]

def calendar_sessions(db, year=None):
    where, bounds = ('', ()) if year is None else (
        'where o.start>=? and o.start<?', (f'{year}-01-01', f'{year+1}-01-01'))
    sessions = rows(db, f"""select o.*,c.title,t.name trainer from open_seats o
        join course c on c.id=o.course_id join trainer t on t.id=o.trainer_id
        {where} order by o.start,o.id""", bounds)
    annotate_disrupted_classes(db, sessions)
    return sessions


def annotate_disrupted_classes(db, sessions):
    cancelled = {r['session_id']: dict(status='cancelled', disruption=r['reason'])
                 for r in db.execute('SELECT session_id,reason FROM session_cancellation')}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='disrupted_session'").fetchone():
        cancelled.update({r['id']: dict(status='cancelled', disruption=r['cause'], disruption_known_at=r['known_day'])
                          for r in db.execute('SELECT * FROM disrupted_session')})
    for session in sessions:
        session.update(cancelled.get(session['id'], {}))

def calendar_series(db, snapshot):
    """Monthly seat-hours at the attendance snapshot, across all scenario years."""
    cutoff = date.fromisoformat(snapshot)
    attendance = {row['month']: row for row in rows(db, """
        select substr(s.start,1,7) month,
          sum(case when a.status='present' and s.start<? then (unixepoch(s.end)-unixepoch(s.start))/3600.0 else 0 end) completed,
          sum(case when a.status='booked' and s.start>=? then (unixepoch(s.end)-unixepoch(s.start))/3600.0 else 0 end) booked
        from session s join attendance a on a.session_id=s.id group by month
    """, (snapshot, snapshot))}
    series = []
    for year, hours in db.execute('select year,sum(hours) from target group by year order by year'):
        first, end = date(year, 1, 1), date(year + 1, 1, 1)
        starts = [date(year, month, 1) for month in range(1, 13)] + [end]
        for start, next_start in zip(starts, starts[1:]):
            month = start.isoformat()[:7]
            observed = attendance.get(month, {})
            series.append(dict(month=month, target=round(hours*(next_start-start).days/(end-first).days, 2),
                               completed=observed.get('completed', 0) if start < cutoff else None,
                               booked=observed.get('booked', 0)))
    return series

SESSION_HOURS = 2.0
AT_RISK_HOURS = SESSION_HOURS  # short by up to one 2-hour session is "at risk"; more is "off track"


def progress_status(row):
    """Plain-language status for one driver-course target.

    Uses the forecast gap when a forecast exists, otherwise the hours not covered by completed plus
    booked sessions. Sessions to book divides the gap by the expected attendance rate, because an
    extra 2-hour booking only yields 2 x rate expected hours."""
    target, done = row['hours'], row['actual']
    gap = row['gap'] if row['gap'] is not None else max(0.0, target - done - row['booked'])
    if done >= target:
        status = 'complete'
    elif gap <= 0:
        status = 'on_track'
    elif gap <= AT_RISK_HOURS:
        status = 'at_risk'
    else:
        status = 'off_track'
    rate = row['rate'] if row.get('rate') else 1.0
    sessions = math.ceil(round(gap / (SESSION_HOURS * max(rate, 0.1)), 6)) if gap > 0 else 0
    return dict(status=status, shortfall=round(gap, 2), sessions_needed=sessions,
                pct_complete=round(min(1.0, done / target), 4) if target else 1.0)


def tracking(db,cutoff,projection=None, *, observed_only=False):
    review=date.fromisoformat(cutoff)
    year=review.year
    start=date(year,1,1)
    end=date(year+1,1,1)
    targets=rows(db,'select t.*,d.name,d.shift_group,d.nationality,c.title from target t join driver d on d.id=t.driver_id join course c on c.id=t.course_id where year=? order by d.id,c.id',(year,))
    if not targets: raise ValueError('No targets for this year')
    history=defaultdict(list)
    recent=(review-timedelta(days=90)).isoformat()
    for r in rows(db,"""select a.*,s.course_id,date(s.start) day,(unixepoch(s.end)-unixepoch(s.start))/3600.0 hours from attendance a join session s on s.id=a.session_id where s.start>=? and s.start<? order by s.start""",(min(start.isoformat(),recent),end.isoformat())):
        history[r['driver_id'],r['course_id']].append(r)
    dates=[date(year,m,1) for m in range(1,13)]+[end]
    dates=sorted(set(dates+[review]))
    curves=[dict(day=d.isoformat(),target=0,actual=0 if d.isoformat()<=cutoff else None) for d in dates]
    snapshot_row=db.execute("select value from setting where key='snapshot'").fetchone()
    snapshot=snapshot_row[0] if snapshot_row else '2026-11-26'
    # Include unobserved bookings after the snapshot in later Moirai year-end outlooks.
    observation_cutoff = min(cutoff, snapshot) if projection or observed_only else cutoff
    for t in targets:
        hist=history[t['driver_id'],t['course_id']]
        past=[r for r in hist if start.isoformat()<=r['day']<observation_cutoff and r['status']=='present']
        observed=[r for r in hist if recent<=r['day']<cutoff and r['status'] in ('present','absent','cancelled')]
        rate=(2+sum(r['status']=='present' for r in observed))/(3+len(observed))
        # At historical cutoffs later outcomes are hidden; the recorded roster approximates advance bookings.
        remaining=[r for r in hist if r['day']>=max(start.isoformat(), observation_cutoff)
                   and (cutoff<snapshot or r['status']=='booked')]
        booked=sum(r['hours'] for r in remaining)
        actual=sum(r['hours'] for r in past)
        expected = [(r['day'], r['hours'] * (projection.rate_on(r['day']) if projection else rate))
                    for r in remaining] if not observed_only else []
        predicted=actual+sum(hours for _, hours in expected)
        t.update(actual=actual,booked=booked,
                 rate=None if observed_only else (projection.rate_on(cutoff) if projection else rate),
                 forecast=None if observed_only else round(predicted,2),
                 gap=None if observed_only else round(max(0,t['hours']-predicted),2))
        # Pace to date: the share of the annual target due by the last observed day.
        observed_day=date.fromisoformat(min(observation_cutoff, end.isoformat())[:10])
        t['pace_to_date']=round(t['hours']*max(0,(observed_day-start).days)/(end-start).days,2)
        t.update(progress_status(t))
        # Monthly view for the review year: completed (observed), scheduled after the observation
        # cutoff, and expected hours from those bookings (None without a forecast).
        t['monthly']=[]
        for m in range(1,13):
            key=f'{year}-{m:02d}'
            t['monthly'].append(dict(
                month=key,
                completed=sum(r['hours'] for r in past if r['day'][:7]==key),
                booked=sum(r['hours'] for r in remaining if r['day'][:7]==key),
                expected=None if observed_only else round(sum(h for d,h in expected if d[:7]==key),2)))
        t['curve']=[]
        for pt,d in zip(curves,dates):
            day=d.isoformat()
            pace=t['hours']*(d-start).days/(end-start).days
            earned=sum(r['hours'] for r in past if r['day']<day) if day<=observation_cutoff else None
            forecast=actual+sum(hours for booked_day, hours in expected if booked_day<day) if not observed_only and day>=observation_cutoff else None
            t['curve'].append(dict(target=pace,actual=earned,forecast=forecast))
            pt['target']+=pace
            if earned is not None:pt['actual']+=earned
            else:pt['actual']=None
    return targets,curves

def training_shortfalls(targets):
    """Return positive year-end gaps, using booked coverage if there is no forecast."""
    shortfalls = []
    for target in targets:
        gap = target['gap']
        if gap is None:
            gap = round(target['hours'] - target['actual'] - target['booked'], 2)
        if gap > 0:
            shortfalls.append(dict(driver_id=target['driver_id'], course_id=target['course_id'],
                                   name=target['name'], title=target['title'], target=target['hours'],
                                   completed=target['actual'], booked=target['booked'],
                                   forecast=target['forecast'], gap=gap))
    return sorted(shortfalls, key=lambda row: -row['gap'])

class Invalid(ValueError): pass

def require(condition,message):
    if not condition: raise Invalid(message)

def catalog(db,cutoff,targets):
    year=int(cutoff[:4])
    slots=rows(db,"select * from open_seats where start>=? and start<? and seats_left>0 and id not in (select session_id from session_cancellation) order by seats_left desc,start",(cutoff,f'{year+1}-01-01'))
    windows=rows(db,"""select w.*,q.course_id from trainer_window w join qualification q using(trainer_id)
      where w.start>=? and w.start<? and not exists(select 1 from session s where s.trainer_id=w.trainer_id and s.start<w.end and s.end>w.start) order by w.start""",(cutoff,f'{year+1}-01-01'))
    options=[]
    for t in sorted(targets,key=lambda t:-t['gap']):
        if t['gap']<=0: continue
        d,k=t['driver_id'],t['course_id']
        for s in slots:
            if s['course_id']!=k: continue
            if db.execute('select 1 from shift where driver_id=? and datetime(start,"-2 hours")<? and datetime(end,"+2 hours")>?',
                          (d,s['end'],s['start'])).fetchone():continue
            active=db.execute("select session_id,x.course_id from attendance a join session x on x.id=a.session_id where driver_id=? and x.start<? and x.end>? and status in ('booked','present')",(d,s['end'],s['start'])).fetchone()
            if active and (active[0]==s['id'] or active[1]!=k):continue
            a=dict(driver=d,slot=s['id'])
            if active:
                # Moves must improve occupancy balance.
                src=db.execute('select capacity-seats_left from open_seats where id=?',(active[0],)).fetchone()[0]
                if src<=s['capacity']-s['seats_left']+1:continue
                a['from']=active[0]
            options.append(a)
            if not active:
                source=db.execute("""select x.id from open_seats x join attendance a on a.session_id=x.id
                    where a.driver_id=? and a.status='booked' and x.course_id=? and x.start>=?
                    and x.start<? and x.capacity-x.seats_left>? order by x.capacity-x.seats_left desc,x.start limit 1""",
                    (d,k,cutoff,f'{year+1}-01-01',s['capacity']-s['seats_left']+1)).fetchone()
                if source: options.append(dict(a,**{'from':source[0]}))
        for w in windows[:32]:
            if w['course_id']!=k: continue
            # Mirror the checker: skip windows that clash with the driver's shifts (incl. rest buffer) or bookings.
            if db.execute('select 1 from shift where driver_id=? and datetime(start,"-2 hours")<? and datetime(end,"+2 hours")>?',
                          (d,w['end'],w['start'])).fetchone():continue
            if db.execute("select 1 from attendance a join session x on x.id=a.session_id where driver_id=? and status in ('booked','present') and x.start<? and x.end>?",
                          (d,w['end'],w['start'])).fetchone():continue
            options.append(dict(driver=d,trainer=w['trainer_id'],course=k,start=w['start'],end=w['end']))
    return options

def apply_action(db,a,cutoff):
    keys=set(a)
    add=keys=={'driver','trainer','course','start','end'}
    require(add or keys in ({'driver','slot'},{'driver','slot','from'}),'Unknown action fields')
    for key in keys-{'start','end'}:require(type(a[key]) is int,'Expected integer reference')
    d=a['driver']
    require(db.execute('select 1 from driver where id=?',(d,)).fetchone(),'Unknown driver')
    if add:
        t,k,s,e=(a[n] for n in ('trainer','course','start','end'))
        require(db.execute('select 1 from trainer_window join qualification using(trainer_id) where trainer_id=? and course_id=? and start=? and end=?',(t,k,s,e)).fetchone(),'Unknown qualified trainer window')
        same=db.execute('select id from session where trainer_id=? and course_id=? and start=? and end=?',(t,k,s,e)).fetchone()
        if same: sid=same[0]
        else:
            require(not db.execute('select 1 from session where trainer_id=? and start<? and end>?',(t,e,s)).fetchone(),'Trainer overlap')
            sid=db.execute('insert into session(trainer_id,course_id,start,end,capacity) values(?,?,?,?,12)',(t,k,s,e)).lastrowid
    else: sid=a['slot']
    require(not db.execute('select 1 from session_cancellation where session_id=?',(sid,)).fetchone(),
            'Session was cancelled')
    row=db.execute('select * from open_seats where id=?',(sid,)).fetchone()
    require(row,'Unknown slot')
    s,e,k=row['start'],row['end'],row['course_id']
    require(cutoff<=s and s[:4]==cutoff[:4],'Outside planning horizon')
    require(row['seats_left']>0,'Capacity exceeded')
    require(db.execute('select 1 from trainer_window w join qualification q using(trainer_id) where w.trainer_id=? and q.course_id=? and w.start<=? and w.end>=?',(row['trainer_id'],k,s,e)).fetchone(),'Trainer unavailable')
    if 'from' in a:
        source=db.execute("select x.* from attendance a join open_seats x on x.id=a.session_id where driver_id=? and session_id=? and status='booked'",(d,a['from'])).fetchone()
        require(source and source['course_id']==k and source['start']>=cutoff and source['start'][:4]==s[:4] and source['id']!=sid,'Invalid move source')
        require(source['capacity']-source['seats_left']>row['capacity']-row['seats_left']+1,'Move does not improve load balance')
        db.execute("update attendance set status='cancelled' where driver_id=? and session_id=?",(d,a['from']))
    require(not db.execute('select 1 from shift where driver_id=? and datetime(start,"-2 hours")<? and datetime(end,"+2 hours")>?',(d,e,s)).fetchone(),'Shift or rest conflict')
    require(not db.execute("select 1 from attendance a join session x on x.id=a.session_id where driver_id=? and status in ('present','booked') and x.start<? and x.end>?",(d,e,s)).fetchone(),'Driver overlap')
    db.execute("insert into attendance values(?,?,'booked') on conflict(driver_id,session_id) do update set status='booked'",(d,sid))
    return sid

BURDEN_LIMIT = 0.25


# Intersection cells (shift x nationality) hold about 4 drivers, so one change is already 0.25 per driver.
INTERSECTION_LIMIT = 0.5
SINGLE_AXES = ('shift_group', 'nationality')


def group_burden(db, year, affected=()):
    drivers = rows(db, """select d.id,d.shift_group,d.nationality,count(b.plan_id) accepted
        from driver d left join burden b on b.driver_id=d.id and b.year=? group by d.id""", (year,))
    groups = {'shift_group': defaultdict(list), 'nationality': defaultdict(list), 'shift_nationality': defaultdict(list)}
    for driver in drivers:
        count = driver['accepted'] + int(driver['id'] in affected)
        for field, distribution in groups.items():
            key = f"{driver['shift_group']} · {driver['nationality']}" if field == 'shift_nationality' else driver[field]
            distribution[key].append(count)
    summaries = {}
    for field, distribution in groups.items():
        items = [dict(group=name, drivers=len(counts), changes=sum(counts), rate=sum(counts)/len(counts))
                 for name, counts in sorted(distribution.items())]
        rates = [item['rate'] for item in items] or [0]
        summaries[field] = dict(groups=items, gap=max(rates)-min(rates))
    # `gap` stays the larger single-axis gap; the intersection gap has its own limit.
    return dict(summaries, gap=max(summaries[f]['gap'] for f in SINGLE_AXES), limit=BURDEN_LIMIT,
                intersection_gap=summaries['shift_nationality']['gap'], intersection_limit=INTERSECTION_LIMIT)


def burden_ok(burden):
    return burden['gap'] <= BURDEN_LIMIT + 1e-9 and burden['intersection_gap'] <= INTERSECTION_LIMIT + 1e-9


def evaluate(db,actions,cutoff,targets,commit_id=None, *, projection=None):
    require(isinstance(actions,list) and 1<=len(actions)<=8,'Plan must contain 1–8 actions')
    lookup={(r['driver_id'],r['course_id']):r for r in targets}
    seen=set(); touched=set(); gain=0; moves=0
    before=db.execute('select count(*) from session').fetchone()[0]
    for a in actions:
        require(isinstance(a,dict),'Malformed action')
        sid=apply_action(db,a,cutoff)
        k,h,day=db.execute('select course_id,(unixepoch(end)-unixepoch(start))/3600.0,date(start) from session where id=?',(sid,)).fetchone()
        t=lookup.get((a['driver'],k))
        require(t and t['gap']>0,'No forecast shortfall')
        require(a['driver'] not in seen,'Repeated driver in proposal')
        seen.add(a['driver']); touched.add(sid)
        recovered = h * (projection.rate_on(day) if projection else t['rate'])
        if 'from' in a:
            moves+=1
            touched.add(a['from'])
            if not projection:
                continue
            old_day,old_hours=db.execute('select date(start),(unixepoch(end)-unixepoch(start))/3600.0 from session where id=?',(a['from'],)).fetchone()
            recovered -= old_hours * projection.rate_on(old_day)
        gain+=min(t['gap'],recovered)
    burden=group_burden(db,int(cutoff[:4]),seen)
    disparity=burden['gap']
    require(disparity<=BURDEN_LIMIT+1e-9,f'Group burden disparity above {BURDEN_LIMIT:g} changes per driver')
    require(burden['intersection_gap']<=INTERSECTION_LIMIT+1e-9,
            f'Intersectional burden disparity above {INTERSECTION_LIMIT:g} changes per driver')
    added=db.execute('select count(*) from session').fetchone()[0]-before
    score=round(gain+.3*moves-.15*added-disparity,3)
    if commit_id:
        db.executemany('insert into burden values(?,?,?)',[(d,int(cutoff[:4]),commit_id) for d in seen])
        db.executemany('insert into calendar_queue(session_id) values(?) on conflict(session_id) do update set revision=revision+1',[(s,) for s in touched])
    return dict(score=score,expected_hours=round(gain,2),moves=moves,new_sessions=added,burden_gap=round(disparity,3),intersection_gap=round(burden['intersection_gap'],3))
