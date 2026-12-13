"""Generate independent, reproducible training scenarios using the bundled SQL schema."""
import argparse
from datetime import date, timedelta
from pathlib import Path
import random
import sqlite3
import tempfile

ROOT = Path(__file__).resolve().parent
SNAPSHOT = date(2026, 11, 26)

def validate_schedule(db):
    """Check the initial roster before making the generated database available."""
    problems = db.execute("""
        SELECT 'Session exceeds capacity' FROM session s
        WHERE (SELECT count(*) FROM attendance a WHERE a.session_id=s.id) > s.capacity
        UNION ALL
        SELECT 'Trainer outside availability' FROM session s
        WHERE NOT EXISTS (SELECT 1 FROM trainer_window w
            WHERE w.trainer_id=s.trainer_id AND w.start<=s.start AND w.end>=s.end)
        UNION ALL
        SELECT 'Trainer has overlapping sessions' FROM session s JOIN session x
        ON x.id>s.id AND x.trainer_id=s.trainer_id AND x.start<s.end AND x.end>s.start
        UNION ALL
        SELECT 'Driver has overlapping sessions'
        FROM attendance a JOIN session s ON s.id=a.session_id
        JOIN attendance b ON b.driver_id=a.driver_id AND b.session_id>a.session_id
        JOIN session x ON x.id=b.session_id AND x.start<s.end AND x.end>s.start
        UNION ALL
        SELECT 'Driver shift or rest conflict' FROM attendance a JOIN session s ON s.id=a.session_id
        WHERE EXISTS (SELECT 1 FROM shift w WHERE w.driver_id=a.driver_id
            AND w.start<datetime(s.end,'+2 hours') AND w.end>datetime(s.start,'-2 hours'))
        LIMIT 1
    """).fetchone()
    if problems:
        raise ValueError(problems[0])

def generate(path, year, years, seed, as_of, *, demo_logins=True, disruptions=None, disruption_seed=None, demo_fallout=True):
    rng = random.Random(seed)
    first = date(year, 1, 1)
    last = date(year + years - 1, 12, 31)
    if years < 1 or path.exists():
        raise ValueError('Choose a new database path and a positive year count.')
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        stage = Path(tmp) / 'scenario.sqlite'
        db = sqlite3.connect(stage)
        db.executescript((ROOT / 'schema.sql').read_text())
        db.execute('PRAGMA foreign_keys=ON')
        drivers = list(range(1, 41))
        from roster_vae import roster
        from calendar_vae import blocks,COURSES,session_slots
        profiles = dict(zip(drivers, roster(seed)))
        propensities = {d:rng.uniform(.68,.98) for d in drivers}
        for d in drivers:
            db.execute('INSERT INTO driver VALUES(?,?,?,?)',(d,f'Driver {d:02}', *profiles[d]))
        for k, title in enumerate(COURSES,1):
            db.execute('INSERT INTO course VALUES(?,?)',(k,title))
        for t in range(1,5):
            db.execute('INSERT INTO trainer VALUES(?,?)',(t,f'Trainer {t}'))
            db.executemany('INSERT INTO qualification VALUES(?,?)', [(t,1),(t,2)])
        for y in range(first.year,last.year+1):
            db.executemany('INSERT INTO target VALUES(?,?,?,?)',[(d,k,y,rng.choice([18,20,22])) for d in drivers for k in (1,2)])
            for block in blocks(y,seed):
                rng.shuffle(drivers)
                for slot in session_slots(block,range(1,5)):
                    t,start,end=slot['trainer_id'],slot['start'],slot['end']
                    day=date.fromisoformat(start[:10])
                    db.execute('INSERT INTO trainer_window VALUES(?,?,?)',(t,start,end))
                    sid=db.execute('''INSERT INTO session(trainer_id,course_id,start,end,capacity)
                        VALUES(:trainer_id,:course_id,:start,:end,:capacity)''',slot).lastrowid
                    for d in drivers[(t-1)*10:t*10]:
                        if rng.random()<.09: continue
                        status='booked'
                        if day < as_of:
                            status='present' if rng.random()<propensities[d] else rng.choice(['absent','cancelled'])
                        db.execute('INSERT INTO attendance VALUES(?,?,?)',(d,sid,status))
        day=first
        while day<=last:
            if day.weekday()<5:
                db.executemany('INSERT INTO shift(driver_id,start,end) VALUES(?,?,?)',
                    [(d,f'{day} 06:00:00',f'{day} 12:00:00') if profiles[d][0] == "day" else
                     (d,f'{day} 21:00:00',f'{day+timedelta(days=1)} 03:00:00') for d in drivers])
            day+=timedelta(days=1)
        validate_schedule(db)

        if disruptions is not None:
            from disruptions import apply_disruptions
            apply_disruptions(db, first, min(as_of, last + timedelta(days=1)),
                              disruptions, seed if disruption_seed is None else disruption_seed)

        if demo_logins:
            from logins import sync_logins
            new_logins = sync_logins(db)
            from reschedule import seed_fallout
            seed_fallout(db, as_of)
        if demo_fallout:
            from reschedule import seed_fallout
            seed_fallout(db, as_of)
        db.commit()
        db.close()
        import os
        os.link(stage,path)
        if demo_logins:
            from logins import export_csv, ADMIN_USER, ADMIN_PASSWORD
            export_csv(path.with_suffix('.logins.csv'), [(ADMIN_USER, ADMIN_PASSWORD, 'admin', '')] + new_logins)
        

if __name__=='__main__':
    ap=argparse.ArgumentParser()
    ap.add_argument('output',type=Path)
    ap.add_argument('--year',type=int,default=2026)
    ap.add_argument('--years',type=int,default=2)
    ap.add_argument('--seed',type=int,default=42)
    ap.add_argument('--as-of',type=date.fromisoformat,default=SNAPSHOT)
    ap.add_argument('--disruptions', choices=('routine','stress'), help='Apply synthetic disruptions to observed attendance')
    ap.add_argument('--disruption-seed', type=int, help='Replay different disruptions on the same seeded schedule')
    args=ap.parse_args()
    if args.disruption_seed is not None and args.disruptions is None:
        ap.error('--disruption-seed requires --disruptions')
    generate(args.output,args.year,args.years,args.seed,args.as_of,
             disruptions=args.disruptions,disruption_seed=args.disruption_seed)
