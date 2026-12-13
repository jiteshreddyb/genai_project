"""Isolated synthetic Vercel preview. No access to operational accounts or databases."""
import io
import json
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from flask import Flask, request, redirect, make_response, send_file
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import app as local_app
from engine import connect, init
from simulate import generate, SNAPSHOT

app=Flask(__name__)

@app.route('/',defaults={'path':''},methods=['GET','POST'])
@app.route('/<path:path>',methods=['GET','POST'])
def dispatch(path):
    path=request.path
    if path in local_app.STATIC_ASSETS:return send_file(ROOT/path[1:],mimetype=local_app.STATIC_ASSETS[path])
    if path=='/':return (ROOT/'index.html').read_text().replace('<body>', '<body data-preview>', 1)
    if path.startswith('/demo/'):
        role=path[6:]
        if role not in ('trainer','trainee','admin'):return 'Unknown workspace',404
        response=make_response(redirect('/workspace'))
        response.set_cookie('preview_role',role,httponly=True,secure=True,samesite='Lax')
        return response
    role=request.cookies.get('preview_role')
    if path=='/auth/logout':return redirect('/')
    if role not in ('admin','trainer','trainee'):return redirect('/') if path=='/workspace' else ({'error':'Choose a preview role'},401)
    if path=='/workspace':
        page=(ROOT/('dashboard.html' if role=='admin' else 'portal.html')).read_text()
        return page.replace('<body class="workspace">','<body class="workspace" data-preview>',1).replace(
            '<!-- preview-controls -->','<a class="outline-button" href="/">Switch preview role</a>',1)
    if path=='/api/moirai':return {'error':'Moirai runs in the local research app.'},403
    if path in ('/api/trainee/calendar-sync','/api/forecast-message','/api/moirai-message'):
        return {'error':'Calendar sync and forecast drafts run in the local app.'},403
    if path in ('/api/plan','/api/accept','/api/plan/offer','/api/plan/override','/api/plan/options','/api/workspace/proposals/respond'):
        return {'error':'Run the local app with Moirai to generate and approve plans.'},503
    if path not in ('/api/me','/api/workspace','/api/workspace/shortfalls','/api/workspace/proposals',
                    '/api/state','/api/calendar','/api/vae','/api/scenario','/api/plan/reviews','/api/agent-log','/api/sync',
                    '/api/responsible-ai','/api/login-directory','/api/messages','/api/messages/archive'):
        return 'Unknown route',404
    if request.method=='POST' and (request.mimetype!='application/json' or request.content_length is None or request.content_length>4096 or (request.headers.get('Origin') and urlsplit(request.headers['Origin']).netloc!=request.host)):return {'error':'Invalid preview request'},403
    if path=='/api/sync':return {'error':'External calendar writes are disabled in this synthetic preview.'},403
    # Only server-issued directories are opened; the session cookie is an opaque capability.
    import re
    key=request.cookies.get('preview_session','')
    root=Path(tempfile.gettempdir())/'driver_training_demo'
    root.mkdir(exist_ok=True)
    directory=root/key if re.fullmatch('[0-9a-f]{48}',key) else None
    if directory is None or not (directory/'scenario.sqlite').is_file():
        key=secrets.token_hex(24)
        directory=root/key;directory.mkdir()
        generate(directory/'scenario.sqlite',2026,2,42,SNAPSHOT)
        with connect(directory/'scenario.sqlite') as db:init(db)
    handler=local_app.Handler.__new__(local_app.Handler)
    handler.path=request.full_path.rstrip('?')
    handler.server=SimpleNamespace(db_path=directory/'scenario.sqlite',snapshot=SNAPSHOT.isoformat(),server_port=8765,preview=True)
    handler.headers=dict(request.headers)
    handler.identity=lambda:dict(role=role,entity=1)
    handler.rfile=io.BytesIO(request.get_data())
    result=[]
    def send(status,value,mime='application/json'):
        result.append(make_response((json.dumps(value) if mime=='application/json' else value,status,{'Content-Type':mime,'Cache-Control':'no-store'})))
    handler.send=send
    if request.method=='POST':
        handler.headers.pop('Origin',None)
        handler.do_POST()
    else:handler.do_GET()
    response=result[0]
    response.set_cookie('preview_session',key,httponly=True,secure=True,samesite='Lax')
    return response
