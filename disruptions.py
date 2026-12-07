"""Sample roster-conditioned synthetic availability episodes and attendance impacts."""

from bisect import bisect_left
from collections import defaultdict
from datetime import date, timedelta
from random import Random


# Synthetic daily onset rates for drivers, trainers and site-wide closures.
PROFILES = {'routine': (0.006, 0.004, 0.002), 'stress': (0.018, 0.012, 0.009)}
DAY = timedelta(days=1)


def sample_episodes(rng, start, cutoff, probability, training_days=(), duty_days=(), site=False):
    """Sample half-open intervals with separate start, notification and duration draws."""
    day = start
    while day < cutoff:
        current = day.toordinal()
        week_end = current + 7
        training = bisect_left(training_days, week_end) - bisect_left(training_days, current)
        duty = bisect_left(duty_days, week_end) - bisect_left(duty_days, current)
        season = 1.5 if day.month in (1, 2, 9, 10) else 1.0
        illness = (0.72 if day.month in (1, 2, 9, 10) else 0.60) * (1 + 0.20 * training + 0.03 * duty)
        leave = 0.35 / (1 + 0.30 * training)
        risk = probability * season * (1 if site else illness + leave)
        if rng.random() >= min(1.0, risk):
            day += DAY
            continue

        if site:
            cause, duration, lead = 'site_closure', rng.choice((1, 1, 2)), rng.choice((0, 1))
        elif rng.random() < illness / (illness + leave):
            cause, duration, lead = 'illness', rng.choice((1, 1, 2, 3, 4)), rng.choice((0, 0, 1))
        else:
            cause, duration, lead = 'leave', rng.choice((1, 2, 3, 5, 7)), rng.choice((2, 4, 7, 14))
        segments = [(day, duration, max(start, day - lead * DAY))]
        if cause == 'illness':
            for stage in range(2):
                previous_start, previous_duration, _ = segments[-1]
                extension_start = previous_start + previous_duration * DAY
                probability_of_extension = min(0.45, 0.08 + 0.05 * previous_duration) / (stage + 1)
                if extension_start >= cutoff or rng.random() >= probability_of_extension:
                    break
                length = rng.choice((1, max(1, previous_duration - 1), previous_duration + 1))
                segments.append((extension_start, length, extension_start - DAY))

        for extension, (begin, length, known) in enumerate(segments):
            expected_end = begin + length * DAY
            end = expected_end
            return_known = None
            if extension == len(segments) - 1 and cause != 'site_closure' and expected_end <= cutoff:
                if length > 1 and rng.random() < 0.35:
                    end -= rng.randint(1, length - 1) * DAY
                return_known = (end - DAY).isoformat()
            end = min(cutoff, end)
            yield (cause, begin.isoformat(), end.isoformat(), known.isoformat(), extension,
                   expected_end.isoformat(), return_known)
        # The original booking is disrupted for the estimated spell. Recovery can
        # use the actual return date later.
        day = min(cutoff, expected_end)



def duty_by_entity(db, query):
    result = defaultdict(list)
    for entity, day in db.execute(query):
        result[entity].append(date.fromisoformat(day).toordinal())
    return result


def apply_disruptions(db, start, cutoff, profile, seed):
    """Preserve the roster and overlay disruption outcomes on historical bookings."""
    db.executescript("""CREATE TABLE disruption (
        id INTEGER PRIMARY KEY, kind TEXT NOT NULL, start_day TEXT NOT NULL, end_day TEXT NOT NULL,
        driver_id INTEGER REFERENCES driver, trainer_id INTEGER REFERENCES trainer,
        cause TEXT NOT NULL, known_day TEXT NOT NULL, extension INTEGER NOT NULL,
        expected_end_day TEXT NOT NULL, return_known_day TEXT
    );
    CREATE TABLE disruption_impact (
        driver_id INTEGER NOT NULL, session_id INTEGER NOT NULL, disruption_id INTEGER NOT NULL REFERENCES disruption,
        baseline_status TEXT NOT NULL, PRIMARY KEY(driver_id,session_id),
        FOREIGN KEY(driver_id,session_id) REFERENCES attendance(driver_id,session_id)
    );
    CREATE TABLE disruption_config(profile TEXT NOT NULL, seed INTEGER NOT NULL, cutoff TEXT NOT NULL);
    CREATE VIEW disrupted_session AS SELECT s.id, d.kind, d.cause, d.known_day
        FROM session s JOIN disruption d ON d.id=(
            SELECT min(x.id) FROM disruption x
            WHERE x.driver_id IS NULL AND (x.trainer_id IS NULL OR x.trainer_id=s.trainer_id)
              AND s.start>=x.start_day AND s.start<x.expected_end_day
              AND s.start<(SELECT cutoff FROM disruption_config)
        );
    """)
    db.execute("INSERT INTO disruption_config VALUES (?,?,?)", (profile, seed, cutoff.isoformat()))
    driver_classes = duty_by_entity(db, """SELECT DISTINCT a.driver_id,date(s.start)
        FROM attendance a JOIN session s ON s.id=a.session_id ORDER BY 1,2""")
    trainer_classes = duty_by_entity(db, "SELECT DISTINCT trainer_id,date(start) FROM session ORDER BY 1,2")
    driver_shifts = duty_by_entity(db, "SELECT DISTINCT driver_id,date(start) FROM shift ORDER BY 1,2")
    driver_rate, trainer_rate, site_rate = PROFILES[profile]
    # Site, trainer, driver ordering also determines precedence for overlapping effects.
    resources = [('site_closure', None, None, site_rate, (), ())]
    resources.extend(('trainer_unavailable', None, t, trainer_rate, trainer_classes[t], ())
                     for (t,) in db.execute("SELECT id FROM trainer ORDER BY id"))
    resources.extend(('driver_unavailable', d, None, driver_rate, driver_classes[d], driver_shifts[d])
                     for (d,) in db.execute("SELECT id FROM driver ORDER BY id"))
    for kind, driver, trainer, probability, training_days, duty_days in resources:
        rng = Random(f'{seed}/{kind}/{driver}/{trainer}')
        episodes = sample_episodes(rng, start, cutoff, probability, training_days, duty_days,
                                   site=kind == 'site_closure')
        db.executemany("""INSERT INTO disruption(kind,start_day,end_day,driver_id,trainer_id,cause,known_day,extension,expected_end_day,return_known_day)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ((kind, day, end, driver, trainer, cause, known, extension, expected_end, return_known)
             for cause, day, end, known, extension, expected_end, return_known in episodes))

    db.execute("""INSERT INTO disruption_impact(driver_id,session_id,disruption_id,baseline_status)
        SELECT a.driver_id,a.session_id,min(d.id),a.status
        FROM attendance a JOIN session s ON s.id=a.session_id JOIN disruption d
          ON s.start>=d.start_day AND s.start<d.expected_end_day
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
