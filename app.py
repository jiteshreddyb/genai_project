import auth
from collections import defaultdict
from contextlib import closing
import argparse
from datetime import date
import json
import os
import sqlite3
import logins
import logging
import time
import reschedule
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs
from engine import calendar_series,calendar_sessions,calendar_years,connect,init,tracking,rows,audit,trainer_alerts,annotate_disrupted_classes,training_shortfalls
from planner import propose,accept,planner_mode
from engine import group_burden
import plan_reviews
import observability
import scenarios
from integrations import calendar_target, publish, publish_trainee, trainee_calendar
from moirai_forecast import ForecastUnavailable, compare, project

ROOT=Path(__file__).resolve().parent
STATIC_ASSETS={'/theme.css':'text/css', '/training-calendar.js':'text/javascript',
               '/agent-workspace.js':'text/javascript'}

class Handler(BaseHTTPRequestHandler):
    def password_login(self):
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=1024:raise ValueError
            body=json.loads(self.rfile.read(size))
            username,password=str(body.get('username','')),str(body.get('password',''))
            role=body.get('role')
            if role is not None and role not in ('admin','trainer','trainee'):raise ValueError
        except (ValueError,AttributeError):
            return self.send(400,{'error':'Invalid request'})
        allowed_roles = getattr(self.server, 'allowed_roles', None)
        if allowed_roles is not None and role is not None and role not in allowed_roles:
            return self.send(403, {'error':'Use the sign-in page for your account role.'})
        with closing(connect(self.server.db_path)) as db:
            token=logins.login(db,username,password,role=role,allowed_roles=allowed_roles)
        if not token:
            time.sleep(.5)
            return self.send(401,{'error':'Incorrect username or password'})
        data=b'{"ok":true}'
        self.send_response(200)
        self.send_header('Cache-Control','no-store');self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(data)))
        self.session_cookie(token, 28800)
        self.end_headers();self.wfile.write(data)
    
    def send(self,code,value,mime='application/json'):
        data=json.dumps(value).encode() if mime=='application/json' else value
        self.send_response(code); self.send_header("Cache-Control","no-store"); self.send_header('Content-Type',mime); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
    def log_request(self, code="-", size="-"):
        self.log_message("%s %s %s",self.command,urlsplit(self.path).path,code)

    def session_cookie(self, token, age):
        secure = '; Secure' if getattr(self.server, 'origin', None) else ''
        self.send_header('Set-Cookie',f'training_session={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax{secure}')

    def redirect(self,url,token,age):
        self.send_response(303)
        self.send_header('Location',url)
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Type','text/plain; charset=utf-8')
        self.send_header('Content-Length','0')
        self.session_cookie(token, age)
        self.end_headers()

    def identity(self):
        with closing(connect(self.server.db_path)) as db:
            user = auth.principal(db,self.headers)
        allowed_roles = getattr(self.server, 'allowed_roles', None)
        return user if user and (allowed_roles is None or user['role'] in allowed_roles) else None

    def data_context(self):
        path, scenario = scenarios.selected(self.server.db_path)
        snapshot = scenario['snapshot'] if scenario else self.server.snapshot
        return path, scenario, snapshot

    def messages(self, role=None, include_archived=False):
        """Read messages from the account database shared by all scenarios."""
        with closing(connect(self.server.db_path)) as db:
            where = []
            args = []
            if not include_archived:
                where.append('published=1 AND archived_at IS NULL')
            if role in ('trainer', 'trainee'):
                where.append("audience IN ('all',?)")
                args.append(role)
            clause = (' WHERE ' + ' AND '.join(where)) if where else ''
            return rows(db, 'select id,title,body,audience,published,created_by,created_at,archived_at '
                           'from message' + clause + ' order by id desc limit 100', args)

    def tracking_state(self, db, review, snapshot):
        projection, forecast_error = None, None
        try:
            if getattr(self.server, 'preview', False):
                raise ForecastUnavailable('Open the local app for Moirai forecasts and redistribution.')
            projection = project(db, review, snapshot)
        except ForecastUnavailable as err:
            forecast_error = str(err)
        targets, curve = tracking(db, review.isoformat(), projection, observed_only=projection is None)
        return targets, curve, projection, forecast_error

    def workspace_shortfalls(self, user):
        path, _, snapshot = self.data_context()
        review = date.fromisoformat(snapshot)
        with closing(connect(path)) as db, db:
            db.execute('begin')
            targets, _, projection, _ = self.tracking_state(db, review, review)
            entity = user['entity']
            if user['role'] == 'trainer':
                assignments = {tuple(row) for row in db.execute("""
                    select distinct a.driver_id, s.course_id
                    from attendance a join session s on s.id=a.session_id
                    where s.trainer_id=? and a.status!='cancelled' and s.start>=? and s.start<?
                """, (entity, f'{review.year}-01-01', f'{review.year+1}-01-01'))}
                targets = [row for row in targets if (row['driver_id'], row['course_id']) in assignments]
            else:
                targets = [row for row in targets if row['driver_id'] == entity]
        return self.send(200, dict(date=snapshot, basis='forecast' if projection else 'bookings',
                                   shortfalls=training_shortfalls(targets)))

    def do_GET(self):
        url=urlsplit(self.path)
        if url.path in STATIC_ASSETS:
            return self.send(200,(ROOT/url.path[1:]).read_bytes(),STATIC_ASSETS[url.path]+'; charset=utf-8')
        user=self.identity()
        if url.path=='/':
            page='index.html' if not user else ('dashboard.html' if user['role']=='admin' else 'portal.html')
            html = (ROOT/page).read_bytes()
            portal = getattr(self.server, 'portal', None)
            if not user and portal:
                html = html.replace(b'<body>', f'<body data-portal="{portal}">'.encode(), 1)
            return self.send(200,html,'text/html; charset=utf-8')
        if not user:return self.send(401,{'error':'Sign in required'})
        if url.path=='/api/me':
            info = {'role': user['role']}
            if user.get('subject','').startswith('viewer:'):
                info['read_only'] = True
            return self.send(200, info)
        if url.path=='/api/messages':
            return self.send(200, {'messages': self.messages(user['role'], user['role']=='admin')})
        if url.path=='/api/workspace/proposals' and user['role'] in ('trainer','trainee'):
            path, _, _ = self.data_context()
            with closing(connect(path)) as db, db:
                db.execute('begin')
                return self.send(200, plan_reviews.participant_offers(db, user))
        if url.path=='/api/workspace/shortfalls' and user['role'] in ('trainer','trainee'):
            try:
                return self.workspace_shortfalls(user)
            except ValueError as err:
                return self.send(400, {'error':str(err)})
        if url.path=='/api/notices' and user['role']=='trainee':
            path, _, as_of = self.data_context()
            with closing(connect(path)) as db:
                return self.send(200,reschedule.notices_for(db,user['entity'],as_of))
        if url.path=='/api/workspace' and user['role'] in ('trainer','trainee'):
            path, scenario, snapshot = self.data_context()
            with closing(connect(path)) as db:
                trainer=user['role']=='trainer'
                entity=user['entity']
                table='trainer' if trainer else 'driver'
                name=db.execute(f'select name from {table} where id=?',(entity,)).fetchone()[0]
                if trainer:
                    sessions=rows(db,"""select s.id,s.start,s.end,s.capacity,c.title,coalesce(group_concat(d.name,', '),'') roster from session s join course c on c.id=s.course_id
                       left join attendance a on a.session_id=s.id and a.status!='cancelled' left join driver d on d.id=a.driver_id
                       where s.trainer_id=? group by s.id order by s.start""",(entity,))
                    annotate_disrupted_classes(db, sessions)
                    progress=[]
                else:
                    sessions=rows(db,"select s.id,s.start,s.end,c.title,a.status from attendance a join session s on s.id=a.session_id join course c on c.id=s.course_id where driver_id=? order by s.start",(entity,))
                    if scenario and scenario['profile'] != 'none':
                        impacts = {r['session_id']: r for r in db.execute("""SELECT i.session_id,d.cause,d.known_day
                            FROM disruption_impact i JOIN disruption d ON d.id=i.disruption_id
                            WHERE i.driver_id=?""", (entity,))}
                        for session in sessions:
                            event = impacts.get(session['id'])
                            if event:
                                session.update(disruption=event['cause'], disruption_known_at=event['known_day'])
                    progress=rows(db,'select p.*,c.title from progress p join course c on c.id=p.course_id where p.driver_id=? order by year,c.title',(entity,))
                google_sandbox = None
                if not trainer and not getattr(self.server, 'preview', False):
                    try:
                        calendar = trainee_calendar(entity)
                        ready = bool(calendar and os.getenv('GOOGLE_ACCESS_TOKEN'))
                        message = ('Sync your booked sessions to your assigned test calendar.' if ready else
                                   'Ask the project administrator to assign a Google test calendar and configure Calendar access.')
                    except ValueError as err:
                        ready, message = False, str(err)
                    google_sandbox = dict(ready=ready, message=message)
                return self.send(200,dict(name=name,sessions=sessions,progress=progress,
                    years=calendar_years(db),snapshot=snapshot,scenario=scenario,google_sandbox=google_sandbox,
                    alerts=trainer_alerts(db,entity) if trainer else []))
        if user['role']!='admin':return self.send(403,{'error':'Admin access required'})
        return self.admin_get()

    def login_directory(self, db):
        preview = getattr(self.server, 'preview', False)
        credentials = defaultdict(list)
        if not preview:
            with closing(connect(self.server.db_path)) as accounts:
                for account in logins.roster_logins(accounts):
                    credentials[account['role'], account['entity']].append(account)
        drivers = rows(db, 'select id,name,shift_group,nationality from driver order by id')
        trainers = rows(db, 'select id,name from trainer order by id')
        qualifications = defaultdict(list)
        for trainer_id, title in db.execute('''select q.trainer_id,c.title from qualification q
                join course c on c.id=q.course_id order by c.title'''):
            qualifications[trainer_id].append(title)
        for trainer in trainers:
            trainer['courses'] = qualifications[trainer['id']]
        for role, roster in (('trainee', drivers), ('trainer', trainers)):
            for member in roster:
                accounts = credentials[role, member['id']]
                member['usernames'] = [account['username'] for account in accounts]
                member['passwords'] = [account['password'] for account in accounts]
                member['demo_access'] = preview and member['id'] == 1
        return dict(drivers=drivers, trainers=trainers, preview=preview)

    def admin_get(self):
        url=urlsplit(self.path)
        if url.path=='/':return self.send(200,(ROOT/'dashboard.html').read_bytes(),'text/html; charset=utf-8')
        if url.path=='/api/vae':
            try:
                from roster_vae import roster,reference,encode,SHIFTS,NATIONS
                from calendar_vae import blocks,reference_calendar,session_slots,COURSES,WEEKDAYS
                seed=int(parse_qs(url.query).get('seed',['42'])[0])
                if not 0<=seed<=4294967295:raise ValueError('Choose a seed from 0 to 4294967295')
                dr,cal=[],[]
                drivers=[dict(id=i,shift=s,nationality=n) for i,(s,n) in enumerate(roster(seed,dr),1)]
                years=[2026,2027]
                if hasattr(self, 'server'):
                    with closing(connect(self.server.db_path)) as db:
                        base_years = calendar_years(db)
                    years = list(range(base_years[0], base_years[-1] + 1))
                dates=[block for year in years for block in blocks(year,seed,cal)]
                sessions=[dict(slot,title=COURSES[slot['course_id']-1],trainer=f"Trainer {slot['trainer_id']}")
                          for block in dates for slot in session_slots(block,range(1,5))]
                sessions.sort(key=lambda slot: (slot['start'], slot['trainer_id']))
                return self.send(200,dict(seed=seed,years=years,drivers=drivers,blocks=dates,sessions=sessions,
                    io=dict(driver=dict(labels=[SHIFTS,NATIONS],training=encode(reference(0)[:1])[0].tolist(),samples=dr),
                            calendar=dict(labels=[['Week 1','Week 2'],WEEKDAYS],training=encode(reference_calendar(0)[:1])[0].tolist(),samples=cal)),
                    evaluation={name:json.loads((ROOT/(name+'_evaluation.json')).read_text()) for name in ('calendar','roster')}))
            except (ValueError,ImportError,OSError) as err:return self.send(400,{'error':str(err)})
        path, scenario, as_of = self.data_context()
        db=connect(path)
        try:
            if url.path=='/api/sandbox-events':
                with db:
                    db.execute('begin')
                    return self.send(200, dict(target=calendar_target(), events=rows(db,'select * from sandbox_event order by start,id limit 200')))
            if url.path=='/api/login-directory':
                with db:
                    db.execute('begin')
                    return self.send(200, self.login_directory(db))
            if url.path=='/api/responsible-ai':
                with db:
                    db.execute('begin')
                    return self.send(200, dict(snapshot=as_of,
                        years={year: group_burden(db, year) for year in calendar_years(db)},
                        events=dict(db.execute('select kind,count(*) from decision group by kind'))))
            if url.path=='/api/observability':
                return self.send(200, dict(observability.overview(db), agent=dict(
                    mode=planner_mode(), model=observability.model_label(planner_mode()))))
            if url.path=='/api/observability/trace':
                return self.send(200, observability.spans(db, parse_qs(url.query).get('run', [''])[0]))
            if url.path=='/api/agent-log':
                cursor = parse_qs(url.query).get('before')
                events = rows(db, 'select id,ts,kind,detail from decision '
                              + ('where id<? ' if cursor else '') + 'order by id desc limit 41',
                              (int(cursor[0]),) if cursor else ())
                return self.send(200, dict(events=events[:40], next=events[39]['id'] if len(events)>40 else None))
            if url.path=='/api/plan/reviews':
                with db:
                    db.execute('begin')
                    return self.send(200, plan_reviews.admin_reviews(db))
            if url.path=='/api/plan/options':
                pid = parse_qs(url.query).get('id', [''])[0]
                with db:
                    db.execute('begin')
                    return self.send(200, plan_reviews.override_options(db, pid, as_of))
            if url.path=='/api/moirai':
                try:
                    snapshot=date.fromisoformat(as_of)
                    review=date.fromisoformat(parse_qs(url.query).get('date',[as_of])[0])
                    with db:
                        db.execute('begin')
                        return self.send(200,compare(db,review,snapshot))
                except ValueError as err:
                    return self.send(400,{'error':str(err)})
                except ForecastUnavailable as err:
                    return self.send(503,{'error':str(err)})
            if url.path=='/api/calendar':
                with db:
                    db.execute('begin')
                    return self.send(200,dict(years=calendar_years(db),sessions=calendar_sessions(db),
                        series=calendar_series(db,as_of),snapshot=as_of,scenario=scenario))
            if url.path!='/api/state':return self.send(404,{'error':'Unknown route'})
            cutoff=parse_qs(url.query).get('date',[as_of])[0]
            review = date.fromisoformat(cutoff)
            cutoff = review.isoformat()
            snapshot = date.fromisoformat(as_of)
            with db:
                db.execute('begin')
                targets,curve,projection,forecast_error=self.tracking_state(db,review,snapshot)
                payload = dict(targets=targets,curve=curve,date=cutoff,snapshot=as_of,scenario=scenario,
                    forecast=projection.metadata if projection else None,forecast_error=forecast_error,
                    shortfalls=training_shortfalls(targets),
                    mode=planner_mode(),
                    audit=rows(db,'select * from decision order by id desc limit 60'),
                    pending=db.execute('select count(*) from calendar_queue where revision>synced').fetchone()[0],
                    sessions=calendar_sessions(db,review.year),
                    plans=rows(db,"""select p.* from plan p where p.cutoff=? and p.state='offered'
                        order by exists (select 1 from decision where kind='admin_override' and json_extract(detail,'$.id')=p.id) desc,
                        (p.forecast_key=?) desc, p.score desc, p.rowid desc limit 12""",
                               (cutoff, projection.key if projection else f'observed:{as_of}:{cutoff}'))
                    )
                for plan in payload['plans']:
                    plan['changes'] = plan_reviews.describe_actions(db, json.loads(plan['actions']))
            return self.send(200,payload)
        except ValueError as err:self.send(400,{'error':str(err)})
        except ForecastUnavailable as err:self.send(503,{'error':str(err)})
        finally:db.close()
    def forecast_or_trainee_action(self, user):
        route = self.path
        role = user['role']
        allowed = {
            '/api/trainee/calendar-sync': ('trainee',),
            '/api/forecast-message': ('admin', 'trainee'),
            '/api/moirai-message': ('admin',),
        }
        if role not in allowed[route]:
            return self.send(403, {'error': 'This action is unavailable for your role.'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 4096:
                raise ValueError('Invalid request size.')
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError('Enter a JSON object.')
            path, _, as_of = self.data_context()
            with closing(connect(path)) as db:
                if route == '/api/trainee/calendar-sync':
                    if body:
                        raise ValueError('Calendar sync uses your signed-in trainee account.')
                    return self.send(200, publish_trainee(db, user['entity'], as_of))
                if role == 'trainee':
                    if body:
                        raise ValueError('Your forecast uses your account and the attendance snapshot.')
                    driver, review = user['entity'], as_of
                else:
                    review = body.get('date', as_of)
                    if not isinstance(review, str):
                        raise ValueError('Choose a review date.')
                    driver = body.get('driver')
                review = date.fromisoformat(review)
                snapshot = date.fromisoformat(as_of)
                if route == '/api/moirai-message':
                    with db:
                        db.execute('begin')
                        evidence = compare(db, review, snapshot)
                else:
                    if type(driver) is not int:
                        raise ValueError('Select a trainee.')
                    with db:
                        db.execute('begin')
                        projection = project(db, review, snapshot)
                        targets, _ = tracking(db, review.isoformat(), projection)
                    evidence = [row for row in targets if row['driver_id'] == driver]
            from forecast_messages import moirai_message, trainee_message
            result = moirai_message(evidence) if route == '/api/moirai-message' else trainee_message(evidence, review.isoformat())
            return self.send(200, result)
        except ValueError as err:
            return self.send(400, {'error': str(err)})
        except OSError as err:
            if route == '/api/trainee/calendar-sync':
                status = getattr(err, 'code', None)
                message = ('Google Calendar refused access. Check the access token and the assigned calendar’s write permissions.'
                           if status in (401, 403, 404) else 'Google Calendar sync failed. Try again.')
                return self.send(502, {'error': message})
            return self.send(503, {'error': str(err)})
        except (RuntimeError, ImportError) as err:
            return self.send(503, {'error': str(err)})

    def do_POST(self):
        origin = getattr(self.server, 'origin', None)
        port = self.server.server_port
        allowed = (origin,) if origin else (None,f'http://127.0.0.1:{port}',f'http://localhost:{port}')
        if self.headers.get('Content-Type')!='application/json' or self.headers.get('Origin') not in allowed:
            return self.send(403,{'error':'Same-site JSON requests only'})
        if self.path=='/auth/password':return self.password_login()
        user=self.identity()
        if not user:return self.send(401,{'error':'Sign in required'})
        if self.path=='/auth/logout':
            with closing(connect(self.server.db_path)) as db, db:
                db.execute('delete from login_session where key=?',(auth.digest(auth.cookie(self.headers,'training_session')),))
            return self.redirect('/','',0)

        if user.get('subject','').startswith('viewer:') and self.path != '/api/workspace/proposals/respond':
            return self.send(403, {'error':'Read-only portal preview. Sign in with a regular account to make changes.'})
        if self.path=='/api/reschedule' and user['role']=='trainee':
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=1024:raise ValueError('Invalid request size')
                body=json.loads(self.rfile.read(size))
                path, _, as_of = self.data_context()
                with closing(connect(path)) as db:
                    return self.send(200,reschedule.rebook(db,user['entity'],int(body['notice_id']),int(body['session_id']),as_of))
            except (ValueError,KeyError,TypeError) as err:
                return self.send(400,{'error':str(err)})
        if self.path in ('/api/trainee/calendar-sync', '/api/forecast-message', '/api/moirai-message'):
            return self.forecast_or_trainee_action(user)
        if self.path=='/api/workspace/proposals/respond' and user['role'] in ('trainer','trainee'):
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=4096:raise ValueError('Invalid request size')
                body=json.loads(self.rfile.read(size))
                if not isinstance(body, dict):raise ValueError('Enter a JSON object.')
                path, _, _ = self.data_context()
                with closing(connect(path)) as db, db:
                    db.execute('begin immediate')
                    plan_reviews.respond(db,body.get('id'),user,body.get('response'))
                return self.send(200,{'recorded':True})
            except ValueError as err:
                return self.send(400,{'error':str(err)})
        if user['role']!='admin':return self.send(403,{'error':'Admin access required'})
        if self.path=='/api/portal-passes':
            if getattr(self.server, 'preview', False):
                return self.send(403, {'error':'Use the authenticated admin site for temporary logins.'})
            with closing(connect(self.server.db_path)) as accounts, accounts:
                accounts.execute('begin immediate')
                path, scenario, _ = self.data_context()
                with closing(connect(path)) as db:
                    directory = self.login_directory(db)
                logins.issue_view_logins(accounts, directory)
                directory['scenario'] = scenario
            return self.send(200, directory)
        if self.path in ('/api/messages', '/api/messages/archive'):
            try:
                size = int(self.headers.get('Content-Length','0'))
                if not 0 < size <= 8192:
                    raise ValueError('Invalid message request size')
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError('Enter a JSON object')
                with closing(connect(self.server.db_path)) as messages_db, messages_db:
                    messages_db.execute('begin immediate')
                    if self.path == '/api/messages/archive':
                        message_id = int(body.get('id'))
                        changed = messages_db.execute(
                            "update message set published=0,archived_at=CURRENT_TIMESTAMP where id=?",
                            (message_id,)).rowcount
                        if not changed:
                            raise ValueError('Message was not found')
                        audit(messages_db, 'message_archived', {'id': message_id})
                        result = {'archived': True}
                    else:
                        title = str(body.get('title','')).strip()
                        text = str(body.get('body','')).strip()
                        audience = body.get('audience','all')
                        if not title or len(title) > 120:
                            raise ValueError('Title must contain 1 to 120 characters')
                        if not text or len(text) > 4000:
                            raise ValueError('Message must contain 1 to 4000 characters')
                        if audience not in ('all','trainer','trainee'):
                            raise ValueError('Choose all, trainer, or trainee')
                        created_by = user.get('subject')
                        cur = messages_db.execute(
                            'insert into message(title,body,audience,created_by) values(?,?,?,?)',
                            (title,text,audience,created_by))
                        audit(messages_db, 'message_published', {'id': cur.lastrowid, 'audience': audience})
                        result = {'id': cur.lastrowid, 'published': True}
                return self.send(200, result)
            except (ValueError, TypeError, json.JSONDecodeError) as err:
                return self.send(400, {'error': str(err)})
        if self.path=='/api/scenario':
            try:
                size = int(self.headers.get('Content-Length','0'))
                if not 0 < size <= 4096:
                    raise ValueError('Invalid request size.')
                body = json.loads(self.rfile.read(size))
                return self.send(200, {'scenario': scenarios.activate(self.server.db_path, self.server.snapshot, body)})
            except ValueError as err:
                return self.send(400, {'error': str(err)})
            except (OSError, RuntimeError, ImportError, sqlite3.Error) as err:
                logging.getLogger(__name__).error('Scenario generation failed: %s', err)
                return self.send(503, {'error': 'Scenario generation failed. The active dataset was preserved.'})
        path, _, as_of = self.data_context()
        db=connect(path)
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=4096:raise ValueError('Invalid request size')
            body=json.loads(self.rfile.read(size))
            if not isinstance(body, dict):raise ValueError('Enter a JSON object.')
            db.execute('begin immediate')
            notice=None
            if self.path=='/api/plan':
                cutoff=body['date']
                if cutoff<as_of:raise ValueError('Choose the snapshot date or later to plan.')
                result=propose(db,cutoff,body.get('n',6),as_of)
            elif self.path=='/api/accept':
                accept(db,body['id'],as_of,user.get('subject')); result={'accepted':True}
            elif self.path=='/api/plan/offer':
                plan_reviews.offer(db,body.get('id'),as_of,user.get('subject')); result={'offered':True}
            elif self.path=='/api/plan/override':
                pid=plan_reviews.override(db,body.get('id'),body.get('actions'),body.get('reason'),as_of,user.get('subject'))
                result={'id':pid}
            elif self.path=='/api/auto-apply':
                cutoff=body['date']
                if cutoff<as_of:raise ValueError('Choose the snapshot date or later to apply a plan.')
                result=plan_reviews.auto_apply(db,cutoff,body.get('n',6),as_of,user.get('subject'),body.get('id'),body.get('audience','all'))
                notice=result.pop('message')
            elif self.path=='/api/simulate':
                cutoff=body['date']
                if cutoff<as_of:raise ValueError('Choose the snapshot date or later to simulate.')
                result=plan_reviews.simulate(db,cutoff,body.get('n',6),body.get('rounds',3),as_of,user.get('subject'))
                if body.get('sync'):
                    try:result['sync']=dict(status='synced',events=publish(db),target=calendar_target())
                    except (ValueError,OSError) as err:result['sync']=dict(status='skipped',reason=str(err))
            elif self.path=='/api/sync':result={'synced':publish(db),'target':calendar_target()}
            else:raise ValueError('Unknown route')
            db.commit()
            if notice:
                # Messages live in the shared account database, so post after the plan transaction has committed.
                try:
                    with closing(connect(self.server.db_path)) as mdb, mdb:
                        mdb.execute('begin immediate')
                        cur=mdb.execute('insert into message(title,body,audience,created_by) values(?,?,?,?)',
                                        (notice['title'],notice['body'],notice['audience'],user.get('subject')))
                        audit(mdb,'message_published',{'id':cur.lastrowid,'audience':notice['audience'],'auto':True})
                    result['message']=dict(status='published',id=cur.lastrowid,audience=notice['audience'])
                except sqlite3.Error as err:
                    result['message']=dict(status='failed',reason=str(err))
            self.send(200,result)
        except Exception as err:
            db.rollback()
            with db:audit(db,'request_failed',dict(route=self.path,reason=str(err)))
            self.send(503 if isinstance(err, ForecastUnavailable) else 400,{'error':str(err)})
        finally:db.close()

if __name__=='__main__':
    ap=argparse.ArgumentParser()
    ap.add_argument('--db',type=Path,default=ROOT/'dual_vae_scenario.sqlite')
    ap.add_argument('--port',type=int,default=8765)
    ap.add_argument('--snapshot',default='2026-11-26')
    args=ap.parse_args()
    if not args.db.is_file():ap.error('Database does not exist')
    db=connect(args.db);init(db);auth.init_auth(db)
    with db:db.execute("insert or replace into setting values('snapshot',?)",(args.snapshot,))
    db.close()
    import logins
    made=logins.setup_logins(args.db)
    if made:print(f'Created {len(made)} logins; see {args.db.with_suffix(".logins.csv")}',flush=True)
    conn=connect(args.db);reschedule.seed_fallout(conn,args.snapshot);conn.commit();conn.close()
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    server.db_path=args.db;server.snapshot=args.snapshot
    print(f'Open http://127.0.0.1:{args.port}',flush=True)
    server.serve_forever()
