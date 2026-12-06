"""Replay the synthetic attendance snapshot as chronological newline-delimited JSON."""
import argparse
import json
from pathlib import Path
from engine import connect

def stream(db):
    for row in db.execute("""
        SELECT s.end AS observed_at,a.driver_id,a.session_id,a.status
        FROM attendance a JOIN session s ON s.id=a.session_id
        WHERE a.status IN ('present','absent','cancelled')
        ORDER BY s.end,s.id,a.driver_id"""):
        yield dict(row)

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--db',type=Path,default=Path(__file__).with_name('dual_vae_scenario.sqlite'))
    path=parser.parse_args().db
    if not path.is_file():parser.error('Database does not exist')
    db=connect(path)
    for event in stream(db): print(json.dumps(event))
    db.close()
