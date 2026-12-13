"""Persist the active training scenario independently of accounts and sessions."""

from contextlib import closing
from datetime import date
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from disruptions import PROFILES
from logins import revoke_view_logins, reset_roster_logins
from engine import calendar_years, connect, init, init_plan_reviews
from simulate import generate


def selected(base):
    """Resolve the active dataset once at the start of a request."""
    with closing(connect(base)) as db, db:
        row = db.execute("SELECT value FROM setting WHERE key='active_scenario'").fetchone()
        if row is None:
            ensure_plan_reviews(db)
            return base, None
    scenario = json.loads(row[0])
    key = scenario['id']
    if not re.fullmatch('[0-9a-f]{64}', key):
        raise RuntimeError('Invalid active scenario identifier.')
    path = Path(base).parent / f'{Path(base).name}.{key}.sqlite'
    if not path.is_file():
        raise RuntimeError('The active scenario database is missing.')
    with closing(connect(path)) as db, db:
        ensure_plan_reviews(db)
    return path, scenario


def ensure_plan_reviews(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_review'").fetchone():
        init_plan_reviews(db)


def activate(base, snapshot, body):
    """Build a complete dataset before publishing it to every portal."""
    if not isinstance(body, dict):
        raise ValueError('Enter a JSON object.')
    with closing(connect(base)) as registry, registry:
        registry.execute('BEGIN IMMEDIATE')
        revoke_view_logins(registry)  # Rolled back if activation fails.
        if body == {'default': True}:
            registry.execute("DELETE FROM setting WHERE key='active_scenario'")
            return None
        seed = body.get('seed')
        profile = body.get('profile', 'routine')
        if type(seed) is not int or not 0 <= seed <= 4294967295:
            raise ValueError('Choose a whole-number seed from 0 to 4294967295.')
        if not isinstance(profile, str) or profile not in (*PROFILES, 'none'):
            raise ValueError('Choose Routine, Stress or No disruptions.')
        years = calendar_years(registry)
        identity = ['v4', years, snapshot, seed, profile]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        base = Path(base)
        path = base.parent / f'{base.name}.{key}.sqlite'
        if not path.is_file():
            with TemporaryDirectory(dir=base.parent) as folder:
                stage = Path(folder) / 'generated.sqlite'
                generate(stage, years[0], years[-1] - years[0] + 1, seed, date.fromisoformat(snapshot),
                         demo_logins=False, disruptions=None if profile == 'none' else profile,
                         demo_fallout=profile != 'none')
                with closing(connect(stage)) as db:
                    init(db)
                    with db:
                        db.execute("INSERT INTO setting VALUES ('snapshot', ?)", (snapshot,))
                stage.replace(path)
        with closing(connect(path)) as db:
            has_disruptions = profile != 'none'
            causes = dict(db.execute('SELECT cause,count(*) FROM disruption WHERE extension=0 GROUP BY cause').fetchall()) if has_disruptions else {}
            impacted = db.execute('SELECT count(*) FROM disruption_impact').fetchone()[0] if has_disruptions else 0
            cancelled = 0
            if has_disruptions:
                cancelled = db.execute('''SELECT count(*) FROM (
                    SELECT id FROM disrupted_session UNION SELECT session_id FROM session_cancellation
                )''').fetchone()[0]
                impacted += db.execute('SELECT count(*) FROM reschedule_notice').fetchone()[0]
        result = dict(id=key, seed=seed, profile=profile, snapshot=snapshot, causes=causes,
                      affected_bookings=impacted, cancelled_classes=cancelled)
        reset_roster_logins(registry)
        registry.execute("INSERT OR REPLACE INTO setting VALUES ('active_scenario', ?)", (json.dumps(result),))
        return result
