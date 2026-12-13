"""Class fall-out handling.

When a trainer drops out of a session, the session is cancelled, every booked trainee gets a
notice, and each notice carries the alternative slots that trainee may move to. A slot is only
offered when all of these hold:
  * same course. Same-year slots are listed first; if the year has none left, later-year slots
    are offered too and carry their `year`, because hours count toward that year's target
  * it starts after the cutoff (the snapshot date) and is not itself cancelled
  * it has a free seat
  * the trainee is not already booked on it and has no overlapping class
  * the trainee's shift leaves a two-hour buffer either side
  * the trainer is free: scheduled in a trainer window, and not double-booked

Cancelling a session also opens one make-up class (same course, another qualified trainer, a
day when that trainer and every affected trainee are free), so there are always enough seats.

Works with any sqlite3 connection (row_factory or not).
"""

BUFFER = '2 hours'
DEFAULT_REASON = 'Trainer unavailable'


def _rows(db, sql, params=()):
    cur = db.execute(sql, params)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def _audit(db, kind, data):
    """Record fall-out events in the shared decision log (same table as planner decisions)."""
    import json
    db.execute('insert into decision(kind,detail) values(?,?)', (kind, json.dumps(data)))


def init_reschedule(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS decision(id INTEGER PRIMARY KEY,ts TEXT DEFAULT CURRENT_TIMESTAMP,kind TEXT,detail TEXT);
    CREATE TABLE IF NOT EXISTS session_cancellation(
        session_id INTEGER PRIMARY KEY,
        reason TEXT NOT NULL,
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS reschedule_notice(
        id INTEGER PRIMARY KEY,
        driver_id INTEGER NOT NULL,
        session_id INTEGER NOT NULL,
        reason TEXT NOT NULL,
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','rebooked')),
        new_session_id INTEGER,
        UNIQUE(driver_id, session_id));""")


def cancel_session(db, session_id, reason=DEFAULT_REASON):
    """Cancel a session and notify its booked trainees. Returns the notified driver ids."""
    init_reschedule(db)
    if not db.execute('select 1 from session where id=?', (session_id,)).fetchone():
        raise ValueError('Unknown session')
    if db.execute('select 1 from session_cancellation where session_id=?', (session_id,)).fetchone():
        return []
    with db:
        riders = [r[0] for r in db.execute(
            "select driver_id from attendance where session_id=? and status='booked' order by driver_id",
            (session_id,))]
        db.execute('insert into session_cancellation(session_id,reason) values(?,?)', (session_id, reason))
        db.execute("update attendance set status='cancelled' where session_id=? and status='booked'",
                   (session_id,))
        db.executemany('insert or ignore into reschedule_notice(driver_id,session_id,reason) values(?,?,?)',
                       [(d, session_id, reason) for d in riders])
        makeup = _open_makeup(db, session_id, riders)
        _audit(db, 'fallout_cancel', dict(session_id=session_id, reason=reason, notified=riders,
                                          makeup_session_id=makeup))
    return riders


def _open_makeup(db, session_id, riders):
    """Add a make-up class in a trainer's free time. Returns the new session id or None."""
    from datetime import datetime, timedelta
    course, trainer, start, end = db.execute(
        'select course_id,trainer_id,start,"end" from session where id=?', (session_id,)).fetchone()
    fmt = '%Y-%m-%d %H:%M:%S'
    t0, t1 = datetime.strptime(start, fmt), datetime.strptime(end, fmt)
    trainers = [r[0] for r in db.execute(
        'select trainer_id from qualification where course_id=? and trainer_id!=? order by trainer_id',
        (course, trainer))]
    marks = ','.join('?' * len(riders))
    for days in range(1, 15):
        s0, s1 = (t0 + timedelta(days=days)).strftime(fmt), (t1 + timedelta(days=days)).strftime(fmt)
        for t in trainers:
            if db.execute(f'''select 1 from session x where x.trainer_id=? and x.start<? and x."end">?
                              and not exists(select 1 from session_cancellation c where c.session_id=x.id)''',
                          (t, s1, s0)).fetchone():
                continue
            if riders and db.execute(f"""select 1 from attendance a join session x on x.id=a.session_id
                    where a.driver_id in ({marks}) and a.status!='cancelled' and x.start<? and x."end">?""",
                    (*riders, s1, s0)).fetchone():
                continue
            if riders and db.execute(f"""select 1 from shift h where h.driver_id in ({marks})
                    and h.start<datetime(?,'+{BUFFER}') and h."end">datetime(?,'-{BUFFER}')""",
                    (*riders, s1, s0)).fetchone():
                continue
            db.execute('insert into trainer_window values(?,?,?)', (t, s0, s1))
            return db.execute('insert into session(trainer_id,course_id,start,"end",capacity) values(?,?,?,?,?)',
                              (t, course, s0, s1, max(12, len(riders)))).lastrowid
    return None


def alternatives(db, driver_id, session_id, cutoff, limit=6):
    """Slots this trainee could move to instead of cancelled session `session_id`."""
    return _rows(db, f"""
        select s.id session_id, s.start, s."end" "end", t.name trainer,
               substr(s.start,1,4) year,
               substr(s.start,1,4)=substr(o.start,1,4) same_year,
               s.capacity-(select count(*) from attendance a
                           where a.session_id=s.id and a.status!='cancelled') seats_left
        from session s
        join session o on o.id=:orig
        join trainer t on t.id=s.trainer_id
        where s.id!=o.id
          and s.course_id=o.course_id
          and s.start>:cutoff
          and not exists(select 1 from session_cancellation c where c.session_id=s.id)
          and s.capacity>(select count(*) from attendance a where a.session_id=s.id and a.status!='cancelled')
          and not exists(select 1 from attendance a where a.session_id=s.id and a.driver_id=:d and a.status!='cancelled')
          and not exists(select 1 from attendance a join session x on x.id=a.session_id
                         where a.driver_id=:d and a.status!='cancelled' and x.start<s."end" and x."end">s.start)
          and not exists(select 1 from shift h where h.driver_id=:d
                         and h.start<datetime(s."end",'+{BUFFER}') and h."end">datetime(s.start,'-{BUFFER}'))
          and exists(select 1 from trainer_window w where w.trainer_id=s.trainer_id
                     and w.start<=s.start and w."end">=s."end")
          and not exists(select 1 from session x where x.trainer_id=s.trainer_id and x.id!=s.id
                         and x.start<s."end" and x."end">s.start
                         and not exists(select 1 from session_cancellation c where c.session_id=x.id))
        order by same_year desc, s.start, s.id
        limit :limit""", dict(orig=session_id, cutoff=cutoff, d=driver_id, limit=limit))


def notices_for(db, driver_id, cutoff):
    """Open notices for one trainee, each with its alternative slots."""
    init_reschedule(db)
    out = _rows(db, """select n.id, n.session_id, n.reason, n.created, s.start original_start,
                              s."end" original_end, c.title course
                       from reschedule_notice n join session s on s.id=n.session_id
                       join course c on c.id=s.course_id
                       where n.driver_id=? and n.state='open' order by s.start""", (driver_id,))
    for n in out:
        n['options'] = alternatives(db, driver_id, n['session_id'], cutoff)
    return out


def rebook(db, driver_id, notice_id, new_session_id, cutoff):
    """Move the trainee to a chosen slot. Revalidates inside a write transaction."""
    init_reschedule(db)
    db.execute('begin immediate')
    try:
        n = db.execute('select session_id,state from reschedule_notice where id=? and driver_id=?',
                       (notice_id, driver_id)).fetchone()
        if not n or n[1] != 'open':
            raise ValueError('This notice is no longer open')
        valid = {o['session_id'] for o in alternatives(db, driver_id, n[0], cutoff, limit=100000)}
        if new_session_id not in valid:
            raise ValueError('That slot is no longer available')
        db.execute("delete from attendance where driver_id=? and session_id=? and status='cancelled'",
                   (driver_id, new_session_id))
        db.execute("insert into attendance values(?,?,'booked')", (driver_id, new_session_id))
        db.execute("update reschedule_notice set state='rebooked', new_session_id=? where id=?",
                   (new_session_id, notice_id))
        _audit(db, 'fallout_rebook', dict(driver_id=driver_id, notice_id=notice_id,
                                          from_session_id=n[0], to_session_id=new_session_id))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return {'rebooked': True, 'session_id': new_session_id}


def seed_fallout(db, as_of, reason=DEFAULT_REASON):
    """Create one demo fall-out after the snapshot. Idempotent: does nothing if one already exists.

    Picks the earliest upcoming session with trainees booked, so every generated scenario
    (and every rerun) has a real notification to show.
    """
    init_reschedule(db)
    if db.execute('select 1 from session_cancellation').fetchone():
        return []
    row = db.execute("""select s.id from session s
        where s.start>=? and not exists(select 1 from session_cancellation c where c.session_id=s.id)
          and exists(select 1 from attendance a where a.session_id=s.id and a.status='booked')
        order by s.start,
                 (select count(*) from attendance a where a.session_id=s.id and a.status='booked') desc,
                 s.id limit 1""", (str(as_of),)).fetchone()
    return cancel_session(db, row[0], reason) if row else []


if __name__ == '__main__':
    import argparse
    import sqlite3
    from pathlib import Path
    ap = argparse.ArgumentParser(description='Create a trainer fall-out and notify the affected trainees')
    ap.add_argument('--db', type=Path, required=True)
    ap.add_argument('--session', type=int, help='session id to cancel (default: first upcoming class)')
    ap.add_argument('--as-of', default='2026-11-26', help='snapshot date used to pick the default class')
    args = ap.parse_args()
    if not args.db.is_file():
        ap.error('Database does not exist')
    conn = sqlite3.connect(args.db)
    notified = cancel_session(conn, args.session) if args.session else seed_fallout(conn, args.as_of)
    conn.close()
    print(f'{len(notified)} trainees notified.')
