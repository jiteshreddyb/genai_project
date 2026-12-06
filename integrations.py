import hashlib
import json
import os
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request,urlopen

def request(url,token,payload,method='POST'):
    req=Request(url,data=json.dumps(payload).encode(),method=method,headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
    with urlopen(req,timeout=35) as response:return json.load(response)

def model(prompt):
    response=request('https://api.openai.com/v1/chat/completions',os.environ['OPENAI_API_KEY'],{
        'model':os.getenv('PLANNER_MODEL','gpt-4o-mini'),'temperature':.85,'response_format':{'type':'json_object'},
        'messages':[{'role':'system','content':'You plan synthetic driver training. Return only the requested JSON. Use only supplied evidence.'},{'role':'user','content':json.dumps(prompt)}]})
    return json.loads(response['choices'][0]['message']['content'])

def publish(db):
    token=os.getenv('GOOGLE_ACCESS_TOKEN')
    cal=os.getenv('GOOGLE_SANDBOX_CALENDAR_ID')
    if not token or not cal or cal=='primary':raise ValueError('Set a Google access token and dedicated sandbox calendar ID.')
    url='https://www.googleapis.com/calendar/v3/calendars/'+quote(cal,safe='')+'/events'
    namespace=db.execute("select value from setting where key='namespace'").fetchone()[0]
    count=0
    for q in db.execute('select * from calendar_queue where revision>synced order by session_id').fetchall():
        sid=q['session_id']
        r=db.execute('select s.*,c.title,t.name from session s join course c on c.id=s.course_id join trainer t on t.id=s.trainer_id where s.id=?',(sid,)).fetchone()
        names=[a[0] for a in db.execute("select name from driver join attendance on driver.id=driver_id where session_id=? and status in ('booked','present') order by driver.id",(sid,))]
        event=dict(summary=r['title']+' — '+r['name'],description='Synthetic roster: '+', '.join(names),
            start=dict(dateTime=r['start'].replace(' ','T')+'+04:00'),end=dict(dateTime=r['end'].replace(' ','T')+'+04:00'))
        eid=hashlib.sha256(f'{namespace}/{sid}'.encode()).hexdigest()
        try:request(url,token,dict(event,id=eid))
        except HTTPError as err:
            if err.code!=409:raise
            request(url+'/'+eid,token,event,'PATCH')
        db.execute('update calendar_queue set synced=? where session_id=?',(q['revision'],sid))
        from engine import audit
        audit(db,'calendar_synced',dict(session=sid,revision=q['revision']))
        count+=1
    return count
