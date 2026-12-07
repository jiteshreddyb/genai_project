"""Replay the synthetic attendance snapshot as chronological newline-delimited JSON."""
import argparse
import json
from pathlib import Path
from engine import connect

def stream(db):
    has_disruptions = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='disruption_impact'").fetchone()
    fields, joins = ('', '')
    if has_disruptions:
        fields = ',d.kind AS disruption,d.start_day AS disruption_start,d.end_day AS disruption_end'
        joins = """LEFT JOIN disruption_impact i ON i.driver_id=a.driver_id AND i.session_id=a.session_id
                   LEFT JOIN disruption d ON d.id=i.disruption_id"""
    for row in db.execute(f"""
        SELECT s.end AS observed_at,a.driver_id,a.session_id,a.status{fields}
        FROM attendance a JOIN session s ON s.id=a.session_id
        {joins}
        WHERE a.status IN ('present','absent','cancelled')
        ORDER BY s.end,s.id,a.driver_id"""):
        event = dict(row)
        if has_disruptions and event['disruption'] is None:
            for key in ('disruption','disruption_start','disruption_end'):
                del event[key]
        yield event

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--db',type=Path,default=Path(__file__).with_name('dual_vae_scenario.sqlite'))
    path=parser.parse_args().db
    if not path.is_file():parser.error('Database does not exist')
    db=connect(path)
    for event in stream(db): print(json.dumps(event))
    db.close()
