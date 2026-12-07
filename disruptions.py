"""Apply synthetic availability episodes to an observed training snapshot."""

from datetime import timedelta
from random import Random


# Daily episode onset probabilities for drivers, trainers and site-wide closures.
PROFILES = {'routine': (0.006, 0.004, 0.002), 'stress': (0.018, 0.012, 0.009)}


def sample_episodes(rng, start, cutoff, probability, durations):
    """Sample half-open day ranges. An ongoing episode prevents another onset."""
    day = start
    while day < cutoff:
        seasonal_factor = 1.5 if day.month in (1, 2, 9, 10) else 1.0
        if rng.random() < min(1.0, probability * seasonal_factor):
            end = min(cutoff, day + timedelta(days=rng.choice(durations)))
            yield day.isoformat(), end.isoformat()
            day = end
        else:
            day += timedelta(days=1)


def apply_disruptions(db, start, cutoff, profile, seed):
    """Preserve the roster and overlay disruption outcomes on historical bookings."""
    db.execute("""CREATE TABLE disruption (
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL, start_day TEXT NOT NULL, end_day TEXT NOT NULL,
        driver_id INTEGER REFERENCES driver, trainer_id INTEGER REFERENCES trainer
    )""")
    db.execute("""CREATE TABLE disruption_impact (
        driver_id INTEGER NOT NULL, session_id INTEGER NOT NULL, disruption_id INTEGER NOT NULL REFERENCES disruption,
        baseline_status TEXT NOT NULL, PRIMARY KEY(driver_id,session_id),
        FOREIGN KEY(driver_id,session_id) REFERENCES attendance(driver_id,session_id)
    )""")
    db.execute("CREATE TABLE disruption_config(profile TEXT NOT NULL, seed INTEGER NOT NULL)")
    db.execute("INSERT INTO disruption_config VALUES (?,?)", (profile, seed))

    driver_rate, trainer_rate, site_rate = PROFILES[profile]
    # Separate random streams keep the baseline calendar and the different episode types independent.
    resources = [('site_closure', None, None, site_rate, (1, 1, 2))]
    resources.extend(('trainer_unavailable', None, trainer, trainer_rate, (1, 2, 3, 4))
                     for (trainer,) in db.execute("SELECT id FROM trainer ORDER BY id"))
    resources.extend(('driver_unavailable', driver, None, driver_rate, (1, 2, 2, 3, 5))
                     for (driver,) in db.execute("SELECT id FROM driver ORDER BY id"))
    for kind, driver, trainer, probability, durations in resources:
        rng = Random(f'{seed}/{kind}/{driver}/{trainer}')
        db.executemany("INSERT INTO disruption(kind,start_day,end_day,driver_id,trainer_id) VALUES (?,?,?,?,?)",
                       ((kind, day, end, driver, trainer)
                        for day, end in sample_episodes(rng, start, cutoff, probability, durations)))

    # Site closures take precedence over trainer leave and driver absences.
    db.execute("""INSERT INTO disruption_impact(driver_id,session_id,disruption_id,baseline_status)
        SELECT a.driver_id,a.session_id,min(d.id),a.status
        FROM attendance a JOIN session s ON s.id=a.session_id JOIN disruption d
          ON s.start>=d.start_day AND s.start<d.end_day
          AND (d.driver_id IS NULL OR d.driver_id=a.driver_id)
          AND (d.trainer_id IS NULL OR d.trainer_id=s.trainer_id)
        WHERE a.status IN ('present','absent','cancelled')
        GROUP BY a.driver_id,a.session_id
    """)
    db.execute("""UPDATE attendance AS a SET status=CASE
            WHEN d.kind='driver_unavailable' AND a.status!='cancelled' THEN 'absent'
            ELSE 'cancelled' END
        FROM disruption_impact i JOIN disruption d ON d.id=i.disruption_id
        WHERE i.driver_id=a.driver_id AND i.session_id=a.session_id
    """)
