import auth
from contextlib import closing
import argparse
import json
import os
import logins
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qs
from engine import connect,init,tracking,rows,audit
from planner import propose,accept
from integrations import publish

ROOT=Path(__file__).resolve().parent
class Handler(BaseHTTPRequestHandler):
    def password_login(self):
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=1024:raise ValueError
            body=json.loads(self.rfile.read(size))
            username,password=str(body.get('username','')),str(body.get('password',''))
        except (ValueError,AttributeError):
            return self.send(400,{'error':'Invalid request'})
        with closing(connect(self.server.db_path)) as db:
            token=logins.login(db,username,password)
        if not token:
            time.sleep(.5)
            return self.send(401,{'error':'Incorrect username or password'})
        data=b'{"ok":true}'
        self.send_response(200)
        self.send_header('Cache-Control','no-store');self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Set-Cookie',f'training_session={token}; Path=/; Max-Age=28800; HttpOnly; SameSite=Lax')
        self.end_headers();self.wfile.write(data)
    
    def send(self,code,value,mime='application/json'):
        data=json.dumps(value).encode() if mime=='application/json' else value
        self.send_response(code); self.send_header("Cache-Control","no-store"); self.send_header('Content-Type',mime); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
    def log_request(self, code="-", size="-"):
        self.log_message("%s %s %s",self.command,urlsplit(self.path).path,code)

    def redirect(self,url,name,token,age):
        self.send_response(303)
        self.send_header('Location',url)
        self.send_header('Cache-Control','no-store')
        self.send_header('Set-Cookie',f'{name}={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax')
        self.end_headers()

    def identity(self):
        with closing(connect(self.server.db_path)) as db:
            return auth.principal(db,self.headers)

    def do_GET(self):
        url=urlsplit(self.path)
        callback=f'http://127.0.0.1:{self.server.server_port}/auth/callback'
        if url.path in ('/auth/login','/auth/callback'):
            with closing(connect(self.server.db_path)) as db:
                try:
                    if url.path=='/auth/login':
                        if self.headers.get('Host')!=f'127.0.0.1:{self.server.server_port}':
                            self.send_response(303);self.send_header('Location',callback.replace('/callback','/login'));self.end_headers();return
                        state,target=auth.begin(db,callback)
                        return self.redirect(target,'training_state',state,600)
                    token,subject=auth.finish(db,callback,self.headers,parse_qs(url.query))
                    if not token:return self.send(403,{'message':'Ask the project administrator to assign your role using this Google subject ID.', 'subject':subject})
                    return self.redirect('/','training_session',token,28800)
                except ValueError as err:return self.send(400,{'error':str(err)})
                except (OSError,KeyError):return self.send(502,{'error':'Google sign-in could not be completed.'})
        user=self.identity()
        if url.path=='/':
            page='dashboard.html' if user and user['role']=='admin' else 'portal.html'
            return self.send(200,(ROOT/page).read_bytes(),'text/html; charset=utf-8')
        if not user:return self.send(401,{'error':'Sign in required'})
        if url.path=='/api/me':return self.send(200,{'role':user['role']})
        if url.path=='/api/workspace' and user['role'] in ('trainer','trainee'):
            with closing(connect(self.server.db_path)) as db:
                trainer=user['role']=='trainer'
                entity=user['entity']
                table='trainer' if trainer else 'driver'
                name=db.execute(f'select name from {table} where id=?',(entity,)).fetchone()[0]
                if trainer:
                    sessions=rows(db,"""select s.start,c.title,coalesce(group_concat(d.name,', '),'') roster from session s join course c on c.id=s.course_id
                       left join attendance a on a.session_id=s.id and a.status!='cancelled' left join driver d on d.id=a.driver_id
                       where s.trainer_id=? group by s.id order by s.start""",(entity,))
                    progress=[]
                else:
                    sessions=rows(db,"select s.start,c.title,a.status from attendance a join session s on s.id=a.session_id join course c on c.id=s.course_id where driver_id=? order by s.start",(entity,))
                    progress=rows(db,'select p.*,c.title from progress p join course c on c.id=p.course_id where p.driver_id=? order by year,c.title',(entity,))
                return self.send(200,dict(name=name,sessions=sessions,progress=progress,snapshot=self.server.snapshot))
        if user['role']!='admin':return self.send(403,{'error':'Admin access required'})
        return self.admin_get()

    def admin_get(self):
        url=urlsplit(self.path)
        if url.path=='/':return self.send(200,(ROOT/'dashboard.html').read_bytes(),'text/html; charset=utf-8')
        if url.path=='/api/vae':
            try:
                from roster_vae import roster,reference,encode,SHIFTS,NATIONS
                from calendar_vae import blocks,reference_calendar,WEEKDAYS
                seed=int(parse_qs(url.query).get('seed',['42'])[0])
                if not 0<=seed<=4294967295:raise ValueError('Choose a seed from 0 to 4294967295')
                dr,cal=[],[]
                drivers=[dict(id=i,shift=s,nationality=n) for i,(s,n) in enumerate(roster(seed,dr),1)]
                return self.send(200,dict(seed=seed,drivers=drivers,blocks=blocks(2026,seed,cal)+blocks(2027,seed,cal),
                    io=dict(driver=dict(labels=[SHIFTS,NATIONS],training=encode(reference(0)[:1])[0].tolist(),samples=dr),
                            calendar=dict(labels=[['Week 1','Week 2'],WEEKDAYS],training=encode(reference_calendar(0)[:1])[0].tolist(),samples=cal)),
                    evaluation={name:json.loads((ROOT/(name+'_evaluation.json')).read_text()) for name in ('calendar','roster')}))
            except (ValueError,ImportError,OSError) as err:return self.send(400,{'error':str(err)})
        db=connect(self.server.db_path)
        try:
            if url.path!='/api/state':return self.send(404,{'error':'Unknown route'})
            cutoff=parse_qs(url.query).get('date',[self.server.snapshot])[0]
            targets,curve=tracking(db,cutoff)
            self.send(200,dict(targets=targets,curve=curve,date=cutoff,snapshot=self.server.snapshot,mode='OpenAI' if os.getenv('OPENAI_API_KEY') else 'Offline sampler',
                audit=rows(db,'select * from decision order by id desc limit 60'),pending=db.execute('select count(*) from calendar_queue where revision>synced').fetchone()[0],
                sessions=rows(db,"select o.*,c.title,t.name trainer from open_seats o join course c on c.id=o.course_id join trainer t on t.id=o.trainer_id where substr(start,1,4)=? order by start,id",(cutoff[:4],)),
                plans=rows(db,"select * from plan where cutoff=? and state='offered' order by score desc limit 12",(cutoff,))))
        except ValueError as err:self.send(400,{'error':str(err)})
        finally:db.close()
    def do_POST(self):
        if self.headers.get('Content-Type')!='application/json' or self.headers.get('Origin') not in (None,f'http://127.0.0.1:{self.server.server_port}',f'http://localhost:{self.server.server_port}'):
            return self.send(403,{'error':'Local JSON requests only'})
        if self.path=='/auth/password':return self.password_login()
        user=self.identity()
        if not user:return self.send(401,{'error':'Sign in required'})
        if self.path=='/auth/logout':
            with closing(connect(self.server.db_path)) as db, db:
                db.execute('delete from login_session where key=?',(auth.digest(auth.cookie(self.headers,'training_session')),))
            return self.redirect('/','training_session','',0)
        if user['role']!='admin':return self.send(403,{'error':'Admin access required'})
        db=connect(self.server.db_path)
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=4096:raise ValueError('Invalid request size')
            body=json.loads(self.rfile.read(size))
            db.execute('begin immediate')
            if self.path=='/api/plan':
                cutoff=body['date']
                if cutoff<self.server.snapshot:raise ValueError('Choose the snapshot date or later to plan.')
                result=propose(db,cutoff,body.get('n',6))
            elif self.path=='/api/accept':
                accept(db,body['id']); result={'accepted':True}
            elif self.path=='/api/sync':result={'synced':publish(db)}
            else:raise ValueError('Unknown route')
            db.commit();self.send(200,result)
        except Exception as err:
            db.rollback()
            with db:audit(db,'request_failed',dict(route=self.path,reason=str(err)))
            self.send(400,{'error':str(err)})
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
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    server.db_path=args.db;server.snapshot=args.snapshot
    print(f'Open http://127.0.0.1:{args.port}',flush=True)
    server.serve_forever()
