"""A categorical VAE for monthly session timing, trained on synthetic calendars."""
from datetime import date,timedelta
import numpy as np
from roster_vae import ROOT,draw,train

WEIGHTS=ROOT/'calendar_weights.npz'
WEEKDAYS=('Mon','Tue','Wed','Thu','Fri')
COURSES=('Defensive driving','Hazard response')
SESSION_CAPACITY=12

def reference_calendar(seed):
    rng=np.random.default_rng(seed)
    # Each synthetic year supplies two monthly course blocks. Variation models
    # earlier/later weeks and a preference for midweek sessions.
    weeks=rng.integers(0,2,24)
    weekdays=rng.choice(5,24,p=[.12,.30,.28,.20,.10])
    return np.column_stack((weeks,weekdays))

def blocks(year,seed,traces=None):
    rng=np.random.default_rng([seed,year,3109])
    with np.load(WEIGHTS,allow_pickle=False) as model:
        samples=draw(model,rng,24,traces)
    result=[]
    for index,(week,weekday) in enumerate(samples):
        month=index//2+1
        course=index%2+1
        first=date(year,month,1)
        # The two courses use disjoint 14-day periods, avoiding collisions.
        day=first+timedelta(days=int((weekday-first.weekday())%7+7*week+14*(course-1)))
        raw=day
        if index==0:
            day=first+timedelta(days=7-first.weekday()) if first.weekday()>=5 else first
        if index==23:
            last=date(year,12,31)
            day=last-timedelta(days=max(0,last.weekday()-4))
        result.append(dict(course=course,date=day.isoformat(),sampled_date=raw.isoformat(),
                           weekday=WEEKDAYS[weekday],scheduled_weekday=WEEKDAYS[day.weekday()],
                           week=int(week)+1,boundary=index in (0,23)))
    return result

def session_slots(block, trainer_ids):
    anchor = date.fromisoformat(block['date'])
    first = anchor.replace(day=1) + timedelta(days=14 * (block['course'] - 1))
    weekdays = [first + timedelta(days=i) for i in range(14)
                if (first + timedelta(days=i)).weekday() < 5]
    # Keep the VAE-selected date and choose a second date in the other week.
    alternate = max(weekdays, key=lambda day: abs((day - anchor).days))
    days = sorted((anchor, alternate))
    trainers = list(trainer_ids)
    return [dict(trainer_id=trainer, course_id=block['course'],
                 start=f'{days[index * 2 // len(trainers)]} 15:00:00',
                 end=f'{days[index * 2 // len(trainers)]} 17:00:00',
                 capacity=SESSION_CAPACITY)
            for index, trainer in enumerate(trainers)]


if __name__=='__main__':
    train(reference_calendar,WEIGHTS,ROOT/'calendar_evaluation.json',
          ('week_within_period','weekday_order'),(('first','second'),WEEKDAYS))
