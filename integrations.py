import hashlib
import json
import os
from uuid import uuid4
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request,urlopen

# Some APIs sit behind Cloudflare, which rejects urllib's default "Python-urllib" user agent with 403.
USER_AGENT = 'driver-training-optimiser/1.0 (+https://admin.f437.xyz)'


def request(url,token,payload,method='POST'):
    data = None if payload is None else json.dumps(payload).encode()
    req=Request(url,data=data,method=method,headers={'Authorization':'Bearer '+token,'Content-Type':'application/json',
                                                      'User-Agent':USER_AGENT,'Accept':'application/json'})
    with urlopen(req,timeout=35) as response:
        return None if response.status == 204 else json.load(response)

GROQ_DEFAULT_MODEL = 'openai/gpt-oss-20b'


def llm_provider():
    """The hosted LLM for wording helpers: Groq when GROQ_API_KEY is set, else OpenAI, else None."""
    if os.getenv('GROQ_API_KEY'):
        return dict(name='Groq', url='https://api.groq.com/openai/v1/chat/completions',
                    key=os.environ['GROQ_API_KEY'], model=os.getenv('GROQ_MODEL', GROQ_DEFAULT_MODEL))
    if os.getenv('OPENAI_API_KEY'):
        return dict(name='OpenAI', url='https://api.openai.com/v1/chat/completions',
                    key=os.environ['OPENAI_API_KEY'], model=os.getenv('PLANNER_MODEL', 'gpt-4o-mini'))
    return None


def model(prompt):
    """One JSON-mode chat completion. Both providers use the OpenAI chat-completions format."""
    provider = llm_provider()
    if not provider:
        raise OSError('No LLM provider configured')
    response=request(provider['url'],provider['key'],{
        'model':provider['model'],'temperature':.85,'response_format':{'type':'json_object'},
        'messages':[{'role':'system','content':'You plan synthetic driver training. Return only the requested JSON. Use only supplied evidence.'},{'role':'user','content':json.dumps(prompt)}]})
    return json.loads(response['choices'][0]['message']['content'])

def calendar_target():
    """'Google' when a dedicated sandbox calendar is configured, otherwise the built-in local sandbox calendar."""
    token=os.getenv('GOOGLE_ACCESS_TOKEN')
    cal=os.getenv('GOOGLE_SANDBOX_CALENDAR_ID')
    return 'Google' if token and cal and cal!='primary' else 'Local sandbox'


def publish(db):
    google=calendar_target()=='Google'
    if google:
        token=os.environ['GOOGLE_ACCESS_TOKEN']
        url='https://www.googleapis.com/calendar/v3/calendars/'+quote(os.environ['GOOGLE_SANDBOX_CALENDAR_ID'],safe='')+'/events'
    namespace=db.execute("select value from setting where key='namespace'").fetchone()[0]
    count=0
    for q in db.execute('select * from calendar_queue where revision>synced order by session_id').fetchall():
        sid=q['session_id']
        r=db.execute('select s.*,c.title,t.name from session s join course c on c.id=s.course_id join trainer t on t.id=s.trainer_id where s.id=?',(sid,)).fetchone()
        names=[a[0] for a in db.execute("select name from driver join attendance on driver.id=driver_id where session_id=? and status in ('booked','present') order by driver.id",(sid,))]
        event=dict(summary=r['title']+' — '+r['name'],description='Synthetic roster: '+', '.join(names),
            start=dict(dateTime=r['start'].replace(' ','T')+'+04:00'),end=dict(dateTime=r['end'].replace(' ','T')+'+04:00'))
        eid=hashlib.sha256(f'{namespace}/{sid}'.encode()).hexdigest()
        if google:
            try:request(url,token,dict(event,id=eid))
            except HTTPError as err:
                if err.code!=409:raise
                request(url+'/'+eid,token,event,'PATCH')
        else:
            # Local sandbox: same event payload and stable id as the Google call, upserted so a re-sync replaces it.
            db.execute('''insert into sandbox_event(id,session_id,summary,description,start,end) values(?,?,?,?,?,?)
                on conflict(id) do update set summary=excluded.summary,description=excluded.description,
                start=excluded.start,end=excluded.end,updated_at=CURRENT_TIMESTAMP''',
                (eid,sid,event['summary'],event['description'],event['start']['dateTime'],event['end']['dateTime']))
        db.execute('update calendar_queue set synced=? where session_id=?',(q['revision'],sid))
        from engine import audit
        audit(db,'calendar_synced',dict(session=sid,revision=q['revision']))
        count+=1
    return count


def trainee_calendar(driver_id):
    """Look up the dedicated calendar on the server, using the authenticated driver ID."""
    try:
        calendars = json.loads(os.getenv('GOOGLE_TRAINEE_CALENDARS', '{}'))
    except ValueError as err:
        raise ValueError('GOOGLE_TRAINEE_CALENDARS must be a JSON object.') from err
    if not isinstance(calendars, dict):
        raise ValueError('GOOGLE_TRAINEE_CALENDARS must be a JSON object.')
    admin_calendar = os.getenv('GOOGLE_SANDBOX_CALENDAR_ID', '').strip().lower()
    normalized = {}
    for driver, calendar in calendars.items():
        if not isinstance(calendar, str):
            raise ValueError('Every trainee calendar ID must be a string.')
        calendar = calendar.strip()
        if not calendar.lower().endswith('@group.calendar.google.com') or calendar.lower() == admin_calendar:
            raise ValueError('Use separate secondary Google test calendars for trainees.')
        normalized[driver] = calendar
    if len(set(value.lower() for value in normalized.values())) != len(normalized):
        raise ValueError('Each trainee needs a different Google test calendar.')
    return normalized.get(str(driver_id))


def publish_trainee(db, driver_id, snapshot):
    calendar = trainee_calendar(driver_id)
    token = os.getenv('GOOGLE_ACCESS_TOKEN')
    if not calendar or not token:
        raise ValueError('Your Google sandbox calendar has not been configured.')
    url = 'https://www.googleapis.com/calendar/v3/calendars/' + quote(calendar, safe='') + '/events'
    scope = (driver_id, calendar)
    added = removed = 0

    # Reserve IDs before talking to Google so an interrupted response can be retried.
    with db:
        db.execute('begin immediate')
        for row in db.execute("""select s.id from attendance a join session s on s.id=a.session_id
                where a.driver_id=? and a.status='booked' and s.start>=?""", (driver_id, snapshot)):
            db.execute("""insert or ignore into trainee_calendar_event
                (driver_id,calendar_id,session_id,event_id) values(?,?,?,?)""", (*scope, row['id'], uuid4().hex))

    with db:
        db.execute('begin immediate')
        events = db.execute("""select e.*,s.start,s.end,c.title,a.status
            from trainee_calendar_event e join session s on s.id=e.session_id
            join course c on c.id=s.course_id
            left join attendance a on a.session_id=s.id and a.driver_id=e.driver_id
            where e.driver_id=? and e.calendar_id=? and s.start>=? order by s.start,s.id""",
            (*scope, snapshot)).fetchall()
        for event in events:
            link = url + '/' + event['event_id']
            key = (*scope, event['session_id'])
            if event['status'] != 'booked':
                try:
                    request(link, token, None, 'DELETE')
                except HTTPError as err:
                    if err.code not in (404, 410):
                        raise
                db.execute("""delete from trainee_calendar_event
                    where driver_id=? and calendar_id=? and session_id=?""", key)
                removed += 1
            elif not event['published']:
                payload = dict(
                    summary=event['title'], description='Synthetic driver training booking.',
                    start=dict(dateTime=event['start'].replace(' ', 'T') + '+04:00'),
                    end=dict(dateTime=event['end'].replace(' ', 'T') + '+04:00'),
                )
                try:
                    request(url, token, dict(payload, id=event['event_id']))
                except HTTPError as err:
                    if err.code != 409:
                        raise
                    request(link, token, payload, 'PATCH')
                db.execute("""update trainee_calendar_event set published=1
                    where driver_id=? and calendar_id=? and session_id=?""", key)
                added += 1
    return dict(added=added, removed=removed)
