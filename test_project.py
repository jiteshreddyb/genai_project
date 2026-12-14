import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
import engine
import integrations
import planner
import plan_reviews
from moirai_forecast import ForecastUnavailable, Projection
from simulate import generate,ROOT,validate_schedule

class Workflow(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/'scenario.sqlite'
        with sqlite3.connect(self.path) as fixture:
            fixture.executescript((ROOT / 'rebuild.sql').read_text())
        fixture.close()
        self.db=engine.connect(self.path);self.addCleanup(self.db.close)
        engine.init(self.db);self.day='2026-11-26'
        self.targets,self.curve=engine.tracking(self.db,self.day)
        self.options=engine.catalog(self.db,self.day,self.targets)
        self.projection = Projection(date.fromisoformat(self.day), ((.5,)*4, (.7,)*4, (.9,)*4), 'Zero-shot')
    def trial(self,actions):
        self.db.execute('savepoint validation_trial')
        try:return engine.evaluate(self.db,actions,self.day,self.targets)
        finally:self.db.execute('rollback to validation_trial');self.db.execute('release validation_trial')
    def test_hallucinated_references(self):
        a=next(a for a in self.options if 'trainer' in a)
        for bad in [dict(a,driver=-10),dict(driver=a['driver'],slot=99999),dict(a,trainer=-1),dict(a,course=-2),dict(a,start='2026-12-32'),dict(driver=a['driver'],slot=89,**{'from':-5})]:
            with self.subTest(bad=bad),self.assertRaises(engine.Invalid):self.trial([bad])
    def test_catalog_offers_only_conflict_free_actions(self):
        from datetime import date as _d
        path=Path(self.path).with_name('seed42.sqlite')
        generate(path,2026,2,42,_d.fromisoformat(self.day),demo_logins=False)
        db=engine.connect(path);self.addCleanup(db.close);engine.init(db)
        targets,_=engine.tracking(db,self.day)
        for a in engine.catalog(db,self.day,targets):
            db.execute('savepoint c')
            try:
                try:engine.evaluate(db,[a],self.day,targets)
                except engine.Invalid as exc:self.assertIn('burden',str(exc),a)
            finally:db.execute('rollback to c');db.execute('release c')
    def test_offline_sampler_respects_prior_burden(self):
        import os
        # Existing day-shift burden leaves little room; the sampler must steer toward feasible drivers.
        day=[t['driver_id'] for t in self.targets if t['shift_group']=='day']
        with self.db:
            self.db.execute("insert into plan(id,state) values('prior','accepted')")
            self.db.executemany("insert into burden values(?,2026,'prior')",[(d,) for d in sorted(set(day))[:3]])
        with patch.dict(os.environ,{},clear=False):
            for key in ('OPENAI_API_KEY','OLLAMA_BASE_URL'):os.environ.pop(key,None)
            with patch.object(planner,'project',side_effect=ForecastUnavailable('offline')):
                plans=planner.propose(self.db,self.day,6,self.day)
        self.assertGreaterEqual(len(plans),4)
        for plan in plans:self.assertLessEqual(plan['burden_gap'],engine.BURDEN_LIMIT)
    def test_shift_capacity_fairness(self):
        a=next(a for a in self.options if 'trainer' in a)
        with self.db:self.db.execute('insert into shift(driver_id,start,end) values(?,?,?)',(a['driver'],a['start'],a['end']))
        with self.assertRaisesRegex(engine.Invalid,'rest'):self.trial([a])
        b=dict(driver=a['driver'],slot=89)
        with self.db:self.db.execute('update session set capacity=1 where id=?',(b['slot'],))
        with self.assertRaisesRegex(engine.Invalid,'Capacity'):self.trial([b])
        nation=next(t['nationality'] for t in self.targets if t['driver_id']==a['driver'])
        group=list({v['driver']:v for v in self.options if 'trainer' in v and v['course']==a['course'] and v['driver']!=a['driver'] and any(t['driver_id']==v['driver'] and t['nationality']==nation for t in self.targets)}.values())
        with self.assertRaisesRegex(engine.Invalid,'burden'):self.trial(group[:3])
    def test_simulate_runs_review_to_apply_and_audits(self):
        env=dict(OPENAI_API_KEY='',GROQ_API_KEY='',OLLAMA_BASE_URL='')
        with patch('planner.project',return_value=self.projection),patch.dict('os.environ',env),self.db:
            result=plan_reviews.simulate(self.db,self.day,6,2,self.day,'admin')
        self.assertTrue(result['rounds'])
        self.assertLessEqual(result['after']['hours'],result['before']['hours'])
        first=result['rounds'][0]
        state=self.db.execute('select state from plan where id=?',(first['id'],)).fetchone()[0]
        self.assertEqual(state,'accepted')
        self.assertEqual(self.db.execute("select count(*) from plan_review where plan_id=? and response='approved'",(first['id'],)).fetchone()[0],first['reviewers'])
        actors={json.loads(r[0]).get('actor') for r in self.db.execute("select detail from decision where kind in ('accepted','participant_response','plan_sent_for_review')")}
        self.assertEqual(actors,{'simulation:admin'})
        self.assertTrue(self.db.execute('select 1 from calendar_queue where revision>synced').fetchone())
        with self.assertRaises(engine.Invalid):plan_reviews.simulate(self.db,self.day,6,9,self.day,'admin')
        with patch('planner.project',return_value=self.projection),patch.dict('os.environ',env),self.db:
            slow=plan_reviews.simulate(self.db,self.day,6,3,self.day,'admin',start_limit=-1)
        self.assertEqual((len(slow['rounds']),slow['stopped']),(1,'time_budget'))
    def test_auto_apply_applies_plan_and_drafts_notice(self):
        env=dict(OPENAI_API_KEY='',GROQ_API_KEY='',OLLAMA_BASE_URL='')
        with patch('planner.project',return_value=self.projection),patch.dict('os.environ',env),self.db:
            result=plan_reviews.auto_apply(self.db,self.day,6,self.day,'admin',audience='trainer')
            message=result['message']
            self.assertEqual(self.db.execute('select state from plan where id=?',(result['id'],)).fetchone()[0],'accepted')
            self.assertEqual(message['audience'],'trainer')
            self.assertIn('approved and applied',message['body'])
            self.assertIn('net change',message['body'])
            self.assertNotIn('Please review this training adjustment',message['body'])
            self.assertLessEqual(len(message['title']),120)
            self.assertLessEqual(len(message['body']),4000)
            self.assertTrue(self.db.execute("select 1 from decision where kind='auto_applied'").fetchone())
            actors={json.loads(r[0]).get('actor') for r in self.db.execute("select detail from decision where kind in ('accepted','participant_response')")}
            self.assertEqual(actors,{'auto_apply:admin'})
            with self.assertRaises(engine.Invalid):plan_reviews.auto_apply(self.db,self.day,6,self.day,'admin',audience='everyone')
            with self.assertRaises(engine.Invalid):plan_reviews.auto_apply(self.db,self.day,6,self.day,'admin',pid='nope')
    def test_intersection_burden_catches_what_single_axes_miss(self):
        db=sqlite3.connect(':memory:');db.row_factory=sqlite3.Row
        db.executescript('create table driver(id,name,shift_group,nationality);create table burden(driver_id,year,plan_id)')
        # 40 drivers: shift by parity and nationality by i%5 give ten cells of four drivers.
        db.executemany('insert into driver values(?,?,?,?)',[(i,f'D{i}',('day','night')[i%2],f'N{i%5}') for i in range(1,41)])
        # Nationality N0 takes 3 changes, all on night drivers; each other nationality takes 1 on a day driver.
        db.executemany('insert into burden values(?,2026,?)',[(d,f'p{d}') for d in (5,15,25,6,2,8,4)])
        b=engine.group_burden(db,2026)
        self.assertAlmostEqual(b['gap'],.25)
        self.assertAlmostEqual(b['intersection_gap'],.75)
        self.assertFalse(engine.burden_ok(b))
        self.assertEqual(len(b['shift_nationality']['groups']),10)
        db.execute('delete from burden where driver_id in (15,25)')
        self.assertTrue(engine.burden_ok(engine.group_burden(db,2026)))
    def test_local_sandbox_calendar_when_google_is_not_configured(self):
        env=dict(GOOGLE_ACCESS_TOKEN='',GOOGLE_SANDBOX_CALENDAR_ID='',OPENAI_API_KEY='',GROQ_API_KEY='',OLLAMA_BASE_URL='')
        with patch('planner.project',return_value=self.projection),patch.dict('os.environ',env),self.db:
            self.assertEqual(integrations.calendar_target(),'Local sandbox')
            plan_reviews.auto_apply(self.db,self.day,6,self.day,'admin')
            queued=self.db.execute('select count(*) from calendar_queue where revision>synced').fetchone()[0]
            with patch('integrations.request') as api:
                self.assertEqual(integrations.publish(self.db),queued)
            api.assert_not_called()
            events=self.db.execute('select * from sandbox_event').fetchall()
            self.assertEqual(len(events),queued)
            self.assertTrue(all(e['start'].endswith('+04:00') and e['description'].startswith('Synthetic roster') for e in events))
            self.assertEqual(integrations.publish(self.db),0)
            # A later revision of the same session replaces its event instead of duplicating it.
            sid=events[0]['session_id'];self.db.execute('update calendar_queue set revision=revision+1 where session_id=?',(sid,))
            self.assertEqual(integrations.publish(self.db),1)
            self.assertEqual(self.db.execute('select count(*) from sandbox_event').fetchone()[0],queued)
    def test_redistribute_to_underfilled_slot(self):
        target=next(t for t in self.targets if t['gap']>0 and self.db.execute(
            "select 1 from attendance a join session s on s.id=a.session_id where driver_id=? and course_id=? and s.start>=? and s.start<'2027' and status='booked'",
            (t['driver_id'],t['course_id'],self.day)).fetchone())
        src=self.db.execute("select s.* from attendance a join session s on s.id=a.session_id where driver_id=? and course_id=? and s.start>=? and s.start<'2027' and status='booked' limit 1",(target['driver_id'],target['course_id'],self.day)).fetchone()
        dest=self.db.execute('select id from session where start=? and course_id=? and id!=? limit 1',(src['start'],src['course_id'],src['id'])).fetchone()[0]
        self.db.execute("update attendance set status='cancelled' where session_id=?",(dest,))
        move={'driver':target['driver_id'],'slot':dest,'from':src['id']}
        self.assertIn(move,engine.catalog(self.db,self.day,self.targets))
        self.assertEqual(self.trial([move])['moves'],1)
    def test_night_shift_burden_accumulates_across_plans(self):
        night_driver_by_nation = {t['nationality']:t['driver_id'] for t in self.targets if t['shift_group']=='night'}
        prior_drivers = set(night_driver_by_nation.values())
        self.assertEqual(len(prior_drivers),5)
        candidate = next(a for a in self.options if 'trainer' in a and
                         any(t['driver_id']==a['driver'] and t['shift_group']=='night' for t in self.targets))
        self.trial([candidate])
        with self.db:
            self.db.execute("insert into plan(id,state) values('prior','accepted')")
            self.db.executemany("insert into burden values(?,2026,'prior')", [(driver,) for driver in prior_drivers])
        self.assertAlmostEqual(engine.group_burden(self.db, 2026)['shift_group']['gap'], .25)
        self.assertAlmostEqual(engine.group_burden(self.db, 2026, {candidate['driver']})['shift_group']['gap'], .30)
        self.assertEqual(engine.group_burden(self.db, 2027)['gap'], 0)
        with self.assertRaisesRegex(engine.Invalid,'burden'):
            self.trial([candidate])
    def test_forecast(self):
        self.assertEqual(sum(r['actual'] for r in self.targets),1274)
        for r in self.targets:self.assertAlmostEqual(r['forecast'],r['actual']+r['rate']*r['booked'],places=2)
    def test_live_protocol_and_calendar_retry(self):
        option=next(a for a in self.options if 'trainer' in a)
        with patch('planner.project',return_value=self.projection):
            with patch.dict('os.environ',OPENAI_API_KEY='test'),patch('planner.catalog',return_value=[option]),patch('planner.select_plan',side_effect=[({'indices':[222]}, None), ({'indices':[0]}, {'total_tokens':42})]) as agent, patch('planner.model',return_value={'opener':'Training shortfall projected.','close':'Please review the schedule change details.'}):
                with self.db:valid=planner.propose(self.db,self.day,2,self.day)
                first, second = [call.args[0] for call in agent.call_args_list]
                self.assertNotEqual(first['strategy'], second['strategy'])
                self.assertEqual(second['previous_results'], ['Unknown option reference'])
                self.assertGreater(first['choices'][0]['forecast_gap_hours'], 0)
            self.assertEqual(len(valid),1)
            self.assertIn('Moirai',valid[0]['alert'])
            with self.db:
                plan_reviews.offer(self.db,valid[0]['id'],self.day,'admin')
                for role, entity in [('trainee', option['driver']), ('trainer', option['trainer'])]:
                    plan_reviews.respond(self.db,valid[0]['id'],dict(role=role,entity=entity),'approved')
            changed = Projection(self.projection.anchor, ((.5,)*4, (.8,)*4, (.9,)*4), 'Zero-shot')
            with patch('planner.project',return_value=changed), self.assertRaisesRegex(engine.Invalid,'forecast changed'), self.db:
                planner.accept(self.db,valid[0]['id'],self.day)
            with self.db:
                planner.accept(self.db,valid[0]['id'],self.day)
                planner.accept(self.db,valid[0]['id'],self.day)
        self.assertEqual(self.db.execute('select count(*) from burden').fetchone()[0],1)
        with patch.dict('os.environ',GOOGLE_ACCESS_TOKEN='test',GOOGLE_SANDBOX_CALENDAR_ID='sandbox'),patch('integrations.request',side_effect=[HTTPError('mock',409,'exists',{},None),{}]) as api:
            with self.db:self.assertEqual(integrations.publish(self.db),1)
            self.assertEqual(api.call_args.args[-1],'PATCH')
            self.assertEqual(integrations.publish(self.db),0)
    def test_graph_repairs_a_rejected_plan_without_changing_the_schedule(self):
        adds=[a for a in self.options if 'trainer' in a]
        bad=adds[0]; good=next(a for a in adds if a['driver']!=bad['driver'])
        # A duty shift over the first option makes the checker reject it; the model then repairs the plan.
        with self.db:self.db.execute('insert into shift(driver_id,start,end) values(?,?,?)',(bad['driver'],bad['start'],bad['end']))
        before = self.db.execute('select count(*) from session').fetchone()[0]
        def pick(payload, timeout):
            wanted = bad if not payload['rejected_actions'] else good
            return {'indices': [next(c['index'] for c in payload['choices'] if c['action']==wanted)]}, None
        with patch('planner.project', return_value=self.projection), \
             patch('planner.catalog', return_value=[bad, good]), patch.dict('os.environ', OPENAI_API_KEY='test', GROQ_API_KEY='', OLLAMA_BASE_URL=''), \
             patch('planner.select_plan', side_effect=pick) as selector, \
             patch('planner.model', return_value={}), self.db:
            plans = planner.propose(self.db, self.day, 2, self.day)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]['actions'], [good])
        repair = selector.call_args.args[0]
        self.assertEqual(repair['rejected_actions'], [bad])
        self.assertEqual(repair['previous_results'], ['Shift or rest conflict'])
        self.assertEqual(self.db.execute('select count(*) from session').fetchone()[0], before)

    def test_model_selection_is_repaired_for_duplicates_and_burden(self):
        adds=[a for a in self.options if 'trainer' in a]
        first=adds[0]
        with patch('planner.project', return_value=self.projection), \
             patch('planner.catalog', return_value=[first]), patch.dict('os.environ', OPENAI_API_KEY='test', GROQ_API_KEY='', OLLAMA_BASE_URL=''), \
             patch('planner.select_plan', return_value=({'indices': [0, 0]}, None)), \
             patch('planner.model', return_value={}), self.db:
            plans = planner.propose(self.db, self.day, 1, self.day)
        self.assertEqual(plans[0]['actions'], [first])
        repaired = json.loads(self.db.execute("select detail from decision where kind='selection_repaired'").fetchone()[0])
        self.assertEqual(repaired['dropped_indices'], [0])

    def test_model_selection_drops_trainer_double_booking(self):
        adds=[a for a in self.options if 'trainer' in a]
        first=adds[0]
        clash=next((dict(a, trainer=first['trainer'], start=first['start'], end=first['end'])
                    for a in adds if a['driver']!=first['driver'] and a['course']!=first['course']), None)
        self.assertTrue(planner.trainer_clash(clash, [first]) if clash else True)
        shared=next(a for a in adds if a['driver']!=first['driver'])
        shared=dict(shared, trainer=first['trainer'], course=first['course'], start=first['start'], end=first['end'])
        self.assertFalse(planner.trainer_clash(shared, [first]))  # same class is shared, not a clash
        self.assertFalse(planner.trainer_clash({'driver': 1, 'slot': 5}, [first]))

    def test_ollama_planner_takes_priority_without_openai_alert_calls(self):
        option = next(a for a in self.options if 'trainer' in a)
        with patch.dict('os.environ', OLLAMA_BASE_URL='http://ollama:11434', OPENAI_API_KEY='test'), \
             patch('planner.project', return_value=self.projection), patch('planner.catalog', return_value=[option]), \
             patch('planner.select_plan', return_value=({'indices': [0]}, {'total_tokens': 20})), \
             patch('planner.model') as alert_model, self.db:
            self.assertEqual(planner.planner_mode(), 'Ollama')
            self.assertEqual(len(planner.propose(self.db, self.day, 1, self.day)), 1)
        alert_model.assert_not_called()
        ranked = self.db.execute("select detail from decision where kind='ranked'").fetchone()
        self.assertEqual(json.loads(ranked[0])['mode'], 'Ollama')

    def test_alert_provider_failure_keeps_valid_plan_and_audits_fallback(self):
        option = next(a for a in self.options if 'trainer' in a)
        with patch('planner.project',return_value=self.projection), patch('planner.catalog',return_value=[option]), \
             patch.dict('os.environ',OPENAI_API_KEY='test'), \
             patch('planner.select_plan',return_value=({'indices':[0]}, None)), \
             patch('planner.model',side_effect=OSError('Provider timed out')), self.db:
            valid = planner.propose(self.db,self.day,1,self.day)
        self.assertEqual(len(valid),1)
        self.assertIn('Moirai projects',valid[0]['alert'])
        decisions = {row['kind']:json.loads(row['detail']) for row in self.db.execute('select * from decision')}
        self.assertEqual(decisions['model_selection']['run_id'],decisions['alert_fallback']['run_id'])
        self.assertEqual(decisions['alert_fallback']['run_id'],decisions['ranked']['run_id'])
        self.assertEqual(decisions['ranked']['attempted'],1)
    def test_trainee_calendar_retry_and_cancellation(self):
        first = 'driver1@group.calendar.google.com'
        second = 'driver2@group.calendar.google.com'
        settings = dict(GOOGLE_ACCESS_TOKEN='test', GOOGLE_TRAINEE_CALENDARS=json.dumps({'1':first,'2':second}))
        bookings = self.db.execute("""select s.id from attendance a join session s on s.id=a.session_id
            where a.driver_id=1 and a.status='booked' and s.start>=? order by s.start,s.id""",(self.day,)).fetchall()
        self.assertTrue(bookings)
        with patch.dict('os.environ',settings),patch('integrations.request') as api:
            api.side_effect = [OSError('response interrupted')]
            with self.assertRaises(OSError):
                integrations.publish_trainee(self.db,1,self.day)
            first_id = api.call_args.args[2]['id']
            api.side_effect = [HTTPError('mock',409,'exists',{},None)] + [{}]*(len(bookings))
            api.reset_mock()
            self.assertEqual(integrations.publish_trainee(self.db,1,self.day),{'added':len(bookings),'removed':0})
            self.assertEqual(api.call_args_list[0].args[2]['id'],first_id)
            self.assertTrue(all('driver1%40group.calendar.google.com' in call.args[0] for call in api.call_args_list))
            self.assertNotIn('roster',str(api.call_args_list))
            api.reset_mock()
            api.side_effect = None
            self.assertEqual(integrations.publish_trainee(self.db,1,self.day),{'added':0,'removed':0})
            api.assert_not_called()
            with self.db:
                self.db.execute("update attendance set status='cancelled' where driver_id=1 and session_id=?",(bookings[0][0],))
            self.assertEqual(integrations.publish_trainee(self.db,1,self.day),{'added':0,'removed':1})
            self.assertTrue(api.call_args.args[0].endswith(first_id))
            self.assertEqual(api.call_args.args[-1],'DELETE')
        with patch.dict('os.environ',GOOGLE_TRAINEE_CALENDARS=json.dumps({'1':first,'2':first})):
            with self.assertRaisesRegex(ValueError,'different'):
                integrations.trainee_calendar(1)
    def test_offline_dashboard_routes(self):
        from app import Handler
        from io import BytesIO
        from types import SimpleNamespace
        def call(method,path,body=None,expected=200,role='admin',entity=None):
            h=Handler.__new__(Handler)
            h.identity=lambda: dict(role=role,entity=entity,subject=f'{role}:{entity}')
            h.server=SimpleNamespace(db_path=self.path,snapshot=self.day,server_port=8765)
            h.path=path;data=json.dumps(body).encode()
            h.headers={'Content-Type':'application/json','Content-Length':str(len(data))}
            h.rfile=BytesIO(data); response=[]
            h.send=lambda status,value,*args:response.append((status,value))
            getattr(h,'do_'+method)()
            self.assertEqual(response[0][0],expected,response)
            return response[0][1]
        first_action=next(a for a in self.options if 'trainer' in a)
        with patch.dict('os.environ',OPENAI_API_KEY='',OLLAMA_BASE_URL=''), patch('app.project',return_value=self.projection), patch('planner.project',return_value=self.projection), patch('planner.catalog',return_value=[first_action]):
            self.assertIn(b'Training calendar',call('GET','/'))
            state=call('GET','/api/state')
            self.assertEqual(len(state['targets']),80)
            self.assertEqual(state['forecast']['model'],'Salesforce/moirai-2.0-R-small')
            for target in state['targets']:
                self.assertAlmostEqual(target['forecast'],target['actual']+.7*target['booked'],places=2)
            calendar=call('GET','/api/calendar')
            self.assertEqual(calendar['years'],[2026,2027])
            self.assertEqual(len(calendar['series']),24)
            self.assertEqual({r['start'][:4] for r in calendar['sessions']},{'2026','2027'})
            self.assertIsNone(calendar['series'][-1]['completed'])
            plans=call('POST','/api/plan',{'date':self.day,'n':1})
            self.assertTrue(plans)
            plan_id=plans[0]['id']
            driver=dict(role='trainee',entity=first_action['driver'])
            trainer=dict(role='trainer',entity=first_action['trainer'])
            offers='/api/workspace/proposals'
            response=f'{offers}/respond'
            self.assertEqual(call('GET',offers,**driver),[])
            call('POST','/api/accept',{'id':plan_id},expected=400)
            call('POST','/api/plan/offer',{'id':plan_id})
            self.assertEqual(call('GET',offers,**driver)[0]['id'],plan_id)
            self.assertEqual(call('GET',offers,**trainer)[0]['id'],plan_id)
            self.assertEqual(call('GET',offers,role='trainee',entity=-1),[])
            call('POST',response,{'id':plan_id,'response':'approved'},expected=400,role='trainee',entity=-1)
            call('GET','/api/agent-log',expected=403,**trainer)
            call('POST',response,{'id':plan_id,'response':'approved'},**driver)
            call('POST','/api/accept',{'id':plan_id},expected=400)
            choices=call('GET','/api/plan/options?id='+plan_id)
            self.assertTrue(choices['choices'])
            revision=call('POST','/api/plan/override',{'id':plan_id,'actions':[{'driver':1,'slot':-1}],'reason':'Invalid slot'},expected=400)
            self.assertIn('Unknown slot',revision['error'])
            self.assertEqual(call('GET',offers,**driver)[0]['state'],'in_review')
            call('POST',response,{'id':plan_id,'response':'declined'},**trainer)
            self.assertEqual(call('GET',offers,**driver)[0]['state'],'declined')
            revision=call('POST','/api/plan/override',{'id':plan_id,'actions':[first_action],'reason':'Confirm with trainer after availability changed'})['id']
            self.assertEqual(call('GET',offers,**driver)[0]['state'],'superseded')
            self.assertEqual(call('GET','/api/state')['pending'],0)
            call('POST','/api/plan/offer',{'id':revision})
            current=next(row for row in call('GET',offers,**driver) if row['id']==revision)
            self.assertIsNone(current['response'])
            for user in (driver,trainer):
                call('POST',response,{'id':revision,'response':'approved'},**user)
            call('POST','/api/accept',{'id':revision})
            events={event['kind'] for event in call('GET','/api/agent-log')['events']}
            self.assertTrue({'candidate_valid','ranked','admin_override','participant_response','accepted'} <= events)
            self.assertGreater(call('GET','/api/state')['pending'],0)
        with patch('app.project',side_effect=ForecastUnavailable('Model unavailable')), patch('planner.project',side_effect=ForecastUnavailable('Model unavailable')):
            state=call('GET','/api/state')
            self.assertIsNone(state['forecast'])
            self.assertTrue(all(target['gap'] is None for target in state['targets']))
            fallback = call('POST','/api/plan',{'date':self.day,'n':1})
            self.assertEqual(len(fallback), 1)
            self.assertIn('observed attendance baseline', fallback[0]['alert'])
    def test_reproducible_simulator(self):
        p=self.path.parent/'new.sqlite';q=self.path.parent/'again.sqlite'
        with patch('reschedule.seed_fallout') as seed_fallout:
            for dest in [p,q]: generate(dest,2026,2,123,date(2026,11,26), demo_fallout=False)
            seed_fallout.assert_not_called()
        db=engine.connect(p)
        other=engine.connect(q)
        self.addCleanup(db.close)
        self.addCleanup(other.close)
        for name in ('driver','trainer','course','qualification','target','shift','trainer_window','session','attendance','account'):
            self.assertEqual(db.execute(f'select * from {name} order by rowid').fetchall(),
                             other.execute(f'select * from {name} order by rowid').fetchall(),name)
        self.assertNotEqual(db.execute('select salt from credential where username="admin"').fetchone()[0],
                            other.execute('select salt from credential where username="admin"').fetchone()[0])
        self.assertEqual(tuple(db.execute('select count(*),min(date(start)),max(date(end)) from session').fetchone()),(192,'2026-01-01','2027-12-31'))
        self.assertFalse(db.execute('pragma foreign_key_check').fetchall())
        validate_schedule(db)
        with db:
            sid=db.execute('select session_id from attendance limit 1').fetchone()[0]
            db.execute('update session set capacity=1 where id=?',(sid,))
        with self.assertRaisesRegex(ValueError,'capacity'):
            validate_schedule(db)
    def test_forecast_remembers_attendance_across_new_year(self):
        with self.db:
            source=self.db.execute("""select a.driver_id,a.session_id,s.course_id,s.start,s.end from attendance a
                join session s on s.id=a.session_id where s.start like '2026-12%' limit 1""").fetchone()
            self.db.execute('update attendance set status=\'present\' where driver_id=? and session_id=?',source[:2])
        driver,_,course,_,_=source
        targets,_=engine.tracking(self.db,'2027-01-01')
        target=next(r for r in targets if (r['driver_id'],r['course_id'])==(driver,course))
        counts=self.db.execute("""select count(*),sum(a.status='present') from attendance a join session s on s.id=a.session_id
             where a.driver_id=? and s.course_id=? and date(s.start) between '2026-10-03' and '2026-12-31'
             and a.status in ('present','absent','cancelled')""",(driver,course)).fetchone()
        self.assertGreater(counts[0],0)
        self.assertEqual(target['actual'],0)
        self.assertAlmostEqual(target['rate'],(2+counts[1])/(3+counts[0]))
if __name__=='__main__':unittest.main()
