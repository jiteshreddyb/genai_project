"""Generate independent, reproducible training scenarios using the bundled SQL schema."""
import argparse
from datetime import date, timedelta
from pathlib import Path
import random
import sqlite3
import tempfile

ROOT = Path(__file__).resolve().parent
SNAPSHOT = date(2026, 11, 26)

def generate(path, year, years, seed, as_of):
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
        profiles = dict(zip(drivers, roster(seed)))
        propensities = {d:rng.uniform(.68,.98) for d in drivers}
        for d in drivers:
            db.execute('INSERT INTO driver VALUES(?,?,?,?)',(d,f'Driver {d:02}', *profiles[d]))
        for k, title in enumerate(['Defensive driving','Hazard response'],1):
            db.execute('INSERT INTO course VALUES(?,?)',(k,title))
        for t in range(1,5):
            db.execute('INSERT INTO trainer VALUES(?,?)',(t,f'Trainer {t}'))
            db.executemany('INSERT INTO qualification VALUES(?,?)', [(t,1),(t,2)])
        for y in range(first.year,last.year+1):
            db.executemany('INSERT INTO target VALUES(?,?,?,?)',[(d,k,y,rng.choice([18,20,22])) for d in drivers for k in (1,2)])
            from calendar_vae import blocks
            for block in blocks(y,seed):
                k=block['course']
                day=date.fromisoformat(block['date'])
                rng.shuffle(drivers)
                for t in range(1,5):
                    start,end=f'{day} 15:00:00',f'{day} 17:00:00'
                    db.execute('INSERT INTO trainer_window VALUES(?,?,?)',(t,start,end))
                    sid=db.execute('INSERT INTO session(trainer_id,course_id,start,end,capacity) VALUES(?,?,?,?,12)',(t,k,start,end)).lastrowid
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
        db.commit()

        from logins import sync_logins
        new_logins = sync_logins(db)
        db.commit()
        db.close()
        import os
        os.link(stage,path)
        from logins import export_csv, ADMIN_USER, ADMIN_PASSWORD
        export_csv(path.with_suffix('.logins.csv'), [(ADMIN_USER, ADMIN_PASSWORD, 'admin', '')] + new_logins)
        
        db.close()
        import os
        os.link(stage,path)

if __name__=='__main__':
    ap=argparse.ArgumentParser()
    ap.add_argument('output',type=Path)
    ap.add_argument('--year',type=int,default=2026)
    ap.add_argument('--years',type=int,default=2)
    ap.add_argument('--seed',type=int,default=42)
    ap.add_argument('--as-of',type=date.fromisoformat,default=SNAPSHOT)
    args=ap.parse_args()
    generate(args.output,args.year,args.years,args.seed,args.as_of)
