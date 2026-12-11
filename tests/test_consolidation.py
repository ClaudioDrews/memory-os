"""Offline regression contracts; all writes are confined to temporary paths."""
import asyncio
import datetime
import importlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch, AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1]
configured_root = os.environ.get('MEMORY_OS_ROOT', '').strip()
if configured_root and Path(configured_root).expanduser().resolve() != ROOT:
    raise RuntimeError(
        'MEMORY_OS_ROOT points outside the checkout under test. '
        'Run python scripts/test_offline.py to use an isolated environment, '
        'or unset MEMORY_OS_ROOT before running unittest directly.'
    )
sys.path[:0] = [str(ROOT), str(ROOT/'scripts'), str(ROOT/'docker/worker')]
from tasks import reflection as r
from services import llm
from tasks.file_ingestion import get_tags_from_frontmatter
from icarus import hooks, state, lifecycle
from scripts import wiki_continuous_ingest as wi
from scripts import context_enhancer as ce
import hermes_env

class JsonTests(unittest.TestCase):
    def test_valid_wrapped_fenced_and_braces_in_strings(self):
        verdict = {'contradiction_found': False, 'severity': 'low', 'explanation': 'quoted } and { braces'}
        for value in (verdict, {'result': verdict}):
            self.assertEqual(r._extract_json_object('prose ```json\n'+json.dumps(value)+'```'), verdict)

    def test_invalid_schema_is_not_a_verdict(self):
        for obj in ({}, {'contradiction_found':'false'}, {'contradiction_found':0},
                    {'contradiction_found':False,'severity':'invented','explanation':'ok'},
                    {'contradiction_found':False,'severity':'low','explanation':''}):
            self.assertIsNone(r._extract_json_object(json.dumps(obj)))
        self.assertIsNone(r._extract_json_object('reasoning without any verdict'))

    def test_yaml_scalars(self):
        self.assertEqual(get_tags_from_frontmatter({'tags':['one',datetime.date(2026,6,12),3,False,None]}), ['one','2026-06-12','3','False'])

class ReflectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_repair_then_abstention(self):
        good = json.dumps({'contradiction_found':False,'severity':'low','explanation':'supported'})
        with patch.object(r,'ollama_chat',AsyncMock(side_effect=['invalid',good])) as call:
            verdict, attempt = await r._analyze_chunk('prompt')
            self.assertEqual(attempt,2); self.assertFalse(verdict['contradiction_found'])
            self.assertEqual(call.call_count,2)
        with patch.object(r,'ollama_chat',AsyncMock(return_value='invalid')):
            self.assertEqual(await r._analyze_chunk('prompt'),(None,0))

    async def test_batch_invalid_json_creates_no_points(self):
        q=NS(scroll=AsyncMock(return_value=([NS(id=42,payload={'text':'memory'})],None)), upsert=AsyncMock(), set_payload=AsyncMock())
        with patch.object(r,'ollama_chat',AsyncMock(return_value='reasoning only')), patch.object(r,'get_embedding',AsyncMock()) as embedding:
            out=await r.reflect_on_memories(q)
        self.assertEqual(out['processed'],0); q.upsert.assert_not_called(); q.set_payload.assert_not_called(); embedding.assert_not_called()

    async def test_batch_fenced_json_is_structured(self):
        q=NS(scroll=AsyncMock(return_value=([NS(id=42,payload={'text':'memory'})],None)), upsert=AsyncMock(), set_payload=AsyncMock())
        data={k:['supported'] for k in ('patterns','connections','insights','actions')}
        with patch.object(r,'ollama_chat',AsyncMock(return_value='```json\n'+json.dumps(data)+'\n```')), patch.object(r,'get_embedding',AsyncMock(return_value=[0.1]*3)):
            out=await r.reflect_on_memories(q)
        self.assertEqual(out['reflection'],data); self.assertEqual(out['processed'],1)
        q.upsert.assert_awaited_once()

    async def test_selector_pages_and_prefers_unseen(self):
        def p(i,count,**kw): return NS(id=i,payload={'reflection_count':count,**kw})
        q=NS(scroll=AsyncMock(side_effect=[([p('old',2),p('archived',0,archived=True)],'next'),([p('new',0)],None)]))
        selected=await r._select_chunks(q,1)
        self.assertEqual([p.id for p in selected],['new']); self.assertEqual(q.scroll.call_count,2)

    async def _micro(self, verdict, payload=None):
        point=NS(id='first-id',payload={'text':'fact','confidence_score':0.8,**(payload or {})})
        q=NS(retrieve=AsyncMock(return_value=[NS(vector={'dense':[0.1]})]),set_payload=AsyncMock())
        response=Mock(); response.raise_for_status.return_value=None
        response.json.return_value={'result':[{'id':str(i),'payload':{'text':'neighbor'}} for i in range(2)]}
        client=NS(post=AsyncMock(return_value=response))
        cm=AsyncMock(); cm.__aenter__.return_value=client
        with patch.object(r,'_select_chunks',AsyncMock(return_value=[point])), patch.object(r,'get_budget_for_hour',return_value=0), patch.object(r,'increment_budget'), patch.object(r,'_analyze_chunk',AsyncMock(return_value=(verdict,1 if verdict else 0))), patch('httpx.AsyncClient',return_value=cm):
            result=await r.micro_reflection(q)
        return result,q

    async def test_unanalyzed_never_mutates_confidence(self):
        result,q=await self._micro(None)
        self.assertEqual(result['unanalyzed'],1); self.assertEqual(result['consistencies'],0); q.set_payload.assert_not_called()

    async def test_contradiction_stays_frozen_across_consistent_cycles(self):
        good={'contradiction_found':False,'severity':'low','explanation':'ok'}
        for old in ({'reflection_notes':'[CONTRADICTION HIGH] conflict'}, {'reflection_notes':'[CONSISTENT frozen] ok'}, {'contradiction_unresolved':True}):
            result,q=await self._micro(good,old)
            payload=q.set_payload.call_args.kwargs['payload']
            self.assertEqual(payload['confidence_score'],0.8); self.assertTrue(payload['contradiction_unresolved']); self.assertEqual(result['frozen'],1)

    async def test_high_contradiction_reduces_confidence(self):
        _,q=await self._micro({'contradiction_found':True,'severity':'high','explanation':'conflict'})
        self.assertEqual(q.set_payload.call_args.kwargs['payload']['confidence_score'],0.6)

    async def test_explicit_resolution_allows_consistent_reflection(self):
        from scripts.resolve_contradiction import resolution_payload
        previous = {'confidence_score': 0.8, 'reflection_count': 3,
                    'contradiction_unresolved': True,
                    'reflection_notes': '[CONSISTENT frozen] old conflict'}
        resolved = {**previous, **resolution_payload(previous, actor='reviewer', reason='source checked')}
        good = {'contradiction_found': False, 'severity': 'low', 'explanation': 'supported'}
        result, q = await self._micro(good, resolved)
        update = q.set_payload.call_args.kwargs['payload']
        self.assertFalse(update['contradiction_unresolved'])
        self.assertEqual(update['confidence_score'], 0.85)
        self.assertEqual(update['reflection_count'], 1)
        self.assertEqual(result['frozen'], 0)

class LlmTests(unittest.IsolatedAsyncioTestCase):
    def test_explicit_backend_and_missing_key(self):
        with patch.object(llm,'LLM_BACKEND','ollama'),patch.object(llm,'OPENROUTER_API_KEY','test'):
            self.assertFalse(llm._use_openrouter())
        with patch.object(llm,'LLM_BACKEND','openrouter'),patch.object(llm,'OPENROUTER_API_KEY',''):
            with self.assertRaises(ValueError):llm._use_openrouter()

    async def test_ollama_thinking_fallback(self):
        response=Mock(status_code=200);response.json.return_value={'response':'','thinking':'fenced JSON'}
        client=NS(post=AsyncMock(return_value=response));cm=AsyncMock();cm.__aenter__.return_value=client
        with patch.object(llm,'LLM_BACKEND','ollama'),patch.object(llm.httpx,'AsyncClient',return_value=cm):
            self.assertEqual(await llm.ollama_chat('prompt',json_mode=True),'fenced JSON')
        self.assertEqual(client.post.call_args.kwargs['json']['format'],'json')

    async def test_json_mode_400_retries_once(self):
        sent=[]
        async def post(url,**kw):
            sent.append(json.loads(json.dumps(kw['json'])))
            response=Mock(status_code=400 if len(sent)==1 else 200)
            response.json.return_value={'choices':[{'message':{'content':'{}'}}]}
            return response
        cm=AsyncMock();cm.__aenter__.return_value=NS(post=post)
        with patch.object(llm.httpx,'AsyncClient',return_value=cm):await llm._openrouter_chat('prompt',10,True)
        self.assertIn('response_format',sent[0]);self.assertNotIn('response_format',sent[1]);self.assertEqual(len(sent),2)

class ExtractionTests(unittest.TestCase):
    """The extraction reply must be diagnosable when it yields no entries."""

    def _call(self,body,logs):
        class Resp:
            def read(self_inner): return json.dumps(body).encode()
        with patch.object(hooks.urllib.request,'urlopen',return_value=Resp()),\
             patch.object(hooks,'_resolve_llm_api_key',return_value='test-key'),\
             self.assertLogs('icarus.hooks',level='WARNING') as captured:
            result=hooks._llm_extract_entries('User:\nrequest\nAssistant:\nanswer')
        logs.extend(captured.output)
        return result

    def test_truncated_reply_is_reported(self):
        body={'choices':[{'message':{'content':'[{"type": "note", "summ'},'finish_reason':'length'}]}
        logs=[]
        self.assertEqual(self._call(body,logs),[])
        self.assertTrue(any('truncated' in m for m in logs),logs)

    def test_reply_with_wrong_shape_is_reported(self):
        body={'choices':[{'message':{'content':json.dumps([{'category':'x','value':'y'}])},'finish_reason':'stop'}]}
        logs=[]
        self.assertEqual(self._call(body,logs),[])
        self.assertTrue(any('all rejected' in m for m in logs),logs)

    def test_extraction_budget_covers_reasoning_models(self):
        self.assertGreaterEqual(hooks._EXTRACTION_MAX_TOKENS,4096)


class ProfileTests(unittest.TestCase):
    def test_missing_profile_db_never_reads_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(state,'hermes_home',return_value=Path(tmp)/'missing'),patch.object(Path,'exists',lambda p: str(p).endswith('/.hermes/state.db')):
                self.assertIsNone(hooks._resolve_state_db())

    def test_custom_home_gets_own_fabric(self):
        with patch.dict(os.environ,{'HERMES_HOME':'/tmp/custom-profile','FABRIC_DIR':''}):
            self.assertEqual(hermes_env.fabric_dir(),Path('/tmp/custom-profile/fabric'))

class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name)
        # _STATE_FILE is resolved at import: without it the creative state of
        # the real ~/.hermes is bumped by every run of this file (F7).
        for attr,value in [('HERMES_HOME',self.home),('FABRIC_DIR',self.home/'fabric'),('AGENT_NAME','test'),('_STATE_FILE',self.home/'.icarus-state.json')]:
            p=patch.object(state,attr,value);p.start();self.addCleanup(p.stop)
        p=patch.object(state,'hermes_home',return_value=self.home);p.start();self.addCleanup(p.stop)
        lifecycle._sessions.clear()

    def turn(self,sid,user='A substantive request about backups',turn='one'):
        lifecycle.on_session_start(sid)
        lifecycle.post_llm_call(sid,user,'Detailed result for '+sid+': '+'evidence '*30,turn_id=turn)
        lifecycle.on_session_end(sid)

    def test_interleaved_capture_and_restart_dedup(self):
        seen=[]
        def extract(text):
            seen.append(text);return [{'type':'note','content':text,'summary':text[-80:]}]
        with patch.object(hooks,'_llm_extract_entries',side_effect=extract):
            for sid in ('alice','bob'):
                lifecycle.post_llm_call(sid,'request for '+sid,('specific '+sid+' ')*30,turn_id='one')
            lifecycle.on_session_end('bob');lifecycle.on_session_end('alice');lifecycle.on_session_end('alice')
            lifecycle._sessions.clear()
            self.turn('alice')
        self.assertEqual(len(seen),2)
        for text in seen:self.assertNotEqual('alice' in text,'bob' in text)
        self.assertEqual(len(list((self.home/'fabric').glob('*.md'))),2)

    def test_opt_out_cron_and_interrupted_capture(self):
        with patch.object(hooks,'_llm_extract_entries') as extract:
            self.turn('alice','Não memorize esta conversa sobre infraestrutura')
            self.turn('cron_job')
            lifecycle.post_llm_call('bob','specific request','evidence '*30)
            lifecycle.on_session_end('bob',interrupted=True);lifecycle.on_session_end('bob')
            extract.assert_not_called()

    def test_daily_cap_and_normalized_content(self):
        with patch.dict(os.environ,{'ICARUS_MAX_DAILY_ENTRIES':'1'}):
            a=state.write_entry('note','specific first content','summary',automatic=True)
            b=state.write_entry('note',' SPECIFIC first   content ','other',automatic=True)
            self.assertEqual(a,b)
            with self.assertRaises(RuntimeError):state.write_entry('note','different content','second',automatic=True)
            self.assertTrue(state.write_entry('note','manual content','manual'))

    def _captured_status(self,exc):
        entry=[{'type':'note','content':'x'*80,'summary':'y'*20}]
        with patch.object(hooks,'_llm_extract_entries',return_value=entry),\
             patch.object(state,'write_entry',side_effect=exc):
            self.turn('alice')
        return sqlite3.connect(self.home/'icarus-capture.sqlite3').execute('select status from turns').fetchone()[0]

    def test_daily_budget_is_reported_not_hidden(self):
        # A deliberate budget stop must not be indistinguishable from a failure.
        self.assertEqual(self._captured_status(RuntimeError('Daily automatic capture budget reached')),'budget_reached')

    def test_other_capture_errors_stay_failed(self):
        self.assertEqual(self._captured_status(RuntimeError('Event loop is closed')),'failed')

    def test_recall_gate_is_per_session(self):
        item={'id':'item','summary':'backups on Tuesday','agent':'test'}
        with patch.object(state,'recall',return_value=[item]),patch.object(state,'log_recall'),patch.object(hooks,'_semantic_recall',return_value=([],None,[])),patch.object(hooks,'_search_sessions',return_value=[]):
            a=lifecycle.pre_llm_call('a','find Tuesday backups')
            b=lifecycle.pre_llm_call('b','find Tuesday backups')
            self.assertIsNotNone(a);self.assertIsNotNone(b)
            self.assertIsNone(lifecycle.pre_llm_call('a','find Tuesday backups'))

class IngestTests(unittest.IsolatedAsyncioTestCase):
    async def _run_ingest(self,result,mode='/wiki'):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);wiki=root/'wiki';wiki.mkdir();(wiki/'one.md').write_text('sample')
            job=NS(job_id='testjob',result=AsyncMock(return_value=result))
            redis=NS(enqueue_job=AsyncMock(return_value=job),aclose=AsyncMock())
            with patch.object(wi,'WIKI_ROOT',wiki),patch.object(wi,'STATE_FILE',root/'state.json'),patch.object(wi,'FAILURES_FILE',root/'failed.json'),patch.object(wi,'redis_ready',AsyncMock(return_value=True)),patch.object(wi,'create_pool',AsyncMock(return_value=redis)),patch.dict(os.environ,{'WORKER_WIKI_ROOT':mode}):
                await wi.main(); saved=json.loads((root/'state.json').read_text())
            return saved,redis

    async def test_worker_error_does_not_advance_checkpoint(self):
        saved,_=await self._run_ingest({'status':'error'})
        self.assertIsNone(saved['one.md']['ingested_at'])

    async def test_success_and_worker_path_mapping(self):
        for root in ('/wiki','/native/wiki'):
            saved,redis=await self._run_ingest({'status':'upserted'},root)
            self.assertIsNotNone(saved['one.md']['ingested_at'])
            self.assertEqual(redis.enqueue_job.call_args.kwargs['file_path'],root+'/one.md')

class RecallTests(unittest.TestCase):
    def test_dimension_mismatch_is_visible(self):
        response=Mock();response.json.return_value={'data':[{'embedding':[1,2]}]}
        with patch.object(ce,'EMBEDDING_API_BASE','http://localhost/v1'),patch.object(ce,'EMBEDDING_DIMS',3),patch.object(ce,'EMBEDDING_REQUEST_RETRIES',0),patch.object(ce.requests,'post',return_value=response):
            self.assertIsNotNone(ce.embed_query_with_status('test').error)

    def test_fabric_context_includes_bounded_body_evidence(self):
        entry = {'id': 'memory-1', 'summary': 'Backup policy',
                 '_body': ' '.join(['Unrelated detail.'] * 80) +
                          ' The archive runs every Tuesday at 03:00 UTC.'}
        with patch.object(state, 'recall', return_value=[entry]), \
             patch.object(state, 'log_recall'), \
             patch.object(hooks, '_semantic_recall', return_value=([], None, [])), \
             patch.object(hooks, '_search_sessions', return_value=[]), \
             patch.object(hooks, '_apply_collapse', side_effect=lambda q, f, d, s, facts: (f, d, s, facts)):
            hooks._last_query_tokens = set()
            hooks._injected_fabric.clear()
            result = hooks.pre_llm_call('fabric-body-test', 'when does the archive run')
        self.assertIn('Backup policy', result['context'])
        self.assertIn('Tuesday at 03:00 UTC', result['context'])
        self.assertLess(len(result['context']), 700)

    def test_state_loader_keeps_fabric_retriever_package_imports_working(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fabric = home / 'fabric'
            with patch.object(state, 'FABRIC_DIR', fabric), \
                 patch.dict(os.environ, {'HERMES_HOME': str(home),
                                         'FABRIC_DIR': str(fabric),
                                         'STATE_DB_PATH': str(home / 'state.db')}):
                state.write_entry(
                    'decision',
                    'The release marker for the handoff is MEMORY-731.',
                    'Confirmed release marker MEMORY-731',
                )
                retriever = state._load_retriever()
                self.assertIsNotNone(retriever)
                hits = retriever.retrieve(
                    'What release marker was confirmed for the handoff?',
                    max_results=5,
                    agent=state.AGENT_NAME or None,
                )
            self.assertTrue(hits)
            self.assertIn('MEMORY-731', hits[0][1].get('_body', ''))


    def test_fabric_excerpt_keeps_the_value_when_an_earlier_sentence_ties(self):
        # The extractor often restates the request in ## Context. That line
        # matches the query exactly as well as the line holding the value, and
        # comes first; the value must still reach the context.
        entry = {'summary': '',
                 '_body': '## Context\nThe user asked to record the vault code for project Garca.\n\n'
                          '## Decision\nThe vault code for project Garca is GARCA-8205.\n'}
        excerpt = hooks._fabric_context_excerpt(entry, 'What is the vault code for project Garca?')
        self.assertIn('GARCA-8205', excerpt)
        self.assertNotIn('##', excerpt)
        self.assertLess(excerpt.index('asked to record'), excerpt.index('GARCA-8205'))

    def test_fabric_excerpt_stays_bounded_and_falls_back_without_overlap(self):
        long_sentence = 'Vault code detail ' * 40 + '.'
        entry = {'summary': 'Label', '_body': long_sentence + ' ' + long_sentence}
        excerpt = hooks._fabric_context_excerpt(entry, 'vault code')
        self.assertLessEqual(len(excerpt), len('Label\n  ') + 400)
        unrelated = {'summary': 'Label', '_body': 'Nothing in common here.'}
        self.assertEqual(hooks._fabric_context_excerpt(unrelated, 'vault code'),
                         'Label\n  Nothing in common here.')

    def _retriever_in(self, home):
        fabric = home / 'fabric'
        env = {'HERMES_HOME': str(home), 'FABRIC_DIR': str(fabric),
               'STATE_DB_PATH': str(home / 'state.db')}
        return fabric, env

    def test_fabric_retriever_indexes_tagged_entries_with_their_summary(self):
        # Icarus writes tags as a list; sqlite3 cannot bind a list, and one
        # tagged entry used to abort the index rebuild, so recall fell back
        # to read_recent for every query.
        with tempfile.TemporaryDirectory() as tmp:
            fabric, env = self._retriever_in(Path(tmp))
            with patch.object(state, 'FABRIC_DIR', fabric), patch.dict(os.environ, env):
                state.write_entry('decision', 'The vault code for project Garca is GARCA-8205.',
                                  'Vault code for project Garca', tags='garca,vault')
                retriever = state._load_retriever()
                hits = retriever.retrieve('What is the vault code for project Garca?',
                                          max_results=5, agent=state.AGENT_NAME or None)
            self.assertTrue(hits)
            entry = hits[0][1]
            self.assertEqual(entry.get('summary'), 'Vault code for project Garca')
            self.assertEqual(entry.get('tags'), ['garca', 'vault'])
            self.assertIn('GARCA-8205', entry.get('_body', ''))

    def test_fabric_retriever_forgets_a_deleted_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            fabric, env = self._retriever_in(Path(tmp))
            with patch.object(state, 'FABRIC_DIR', fabric), patch.dict(os.environ, env):
                old = Path(state.write_entry('decision', 'The vault code for Garca is GARCA-8205.',
                                             'Vault code for Garca'))
                state.write_entry('decision', 'The lamp colour for Mirante is teal.',
                                  'Lamp colour for Mirante')
                retriever = state._load_retriever()
                self.assertTrue(retriever.retrieve('vault code Garca', max_results=5))
                old.unlink()
                hits = retriever.retrieve('vault code Garca', max_results=5)
            self.assertFalse([e for _, e in hits if 'GARCA-8205' in e.get('_body', '')])

    def test_fabric_retriever_rebuilds_an_index_from_the_older_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fabric, env = self._retriever_in(home)
            conn = sqlite3.connect(str(home / 'state.db'))
            conn.executescript("""
                CREATE TABLE fabric_index (entry_id TEXT PRIMARY KEY, agent TEXT NOT NULL,
                    type TEXT, title TEXT, body TEXT, timestamp TEXT, tags TEXT, project TEXT,
                    tier TEXT, status TEXT, assigned_to TEXT, refs TEXT, mtime REAL NOT NULL,
                    file_path TEXT NOT NULL);
                INSERT INTO fabric_index VALUES ('x:stale','x','note','','stale row','', '', '',
                    '', '', '', '', 9e12, 'gone.md');
            """)
            conn.close()
            with patch.object(state, 'FABRIC_DIR', fabric), patch.dict(os.environ, env):
                state.write_entry('decision', 'The vault code for Garca is GARCA-8205.',
                                  'Vault code for Garca')
                hits = state._load_retriever().retrieve('vault code Garca', max_results=5)
            bodies = [e.get('_body', '') for _, e in hits]
            self.assertTrue(any('GARCA-8205' in b for b in bodies))
            self.assertFalse(any('stale row' in b for b in bodies))


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_uses_sorted_set_and_detects_running_jobs(self):
        import reflection_trigger as trigger
        class Redis:
            def __init__(self, pending=0,running=False):self.pending=pending;self.running=running;self.aclose=AsyncMock()
            async def scan_iter(self,match):
                if match=='arq:queue*':yield 'arq:queue'
                elif self.running:yield 'arq:in-progress:one'
            async def type(self,key):return 'zset'
            async def zcard(self,key):return self.pending
        for pending,running,expected in ((0,False,True),(1,False,False),(0,True,False)):
            redis=Redis(pending,running)
            with patch.object(trigger.aioredis,'Redis',return_value=redis):self.assertEqual(await trigger.is_idle(),expected)
            redis.aclose.assert_awaited()

class HybridTests(unittest.TestCase):
    def test_rrf_scores_are_not_cosine_thresholded(self):
        response=Mock();response.json.return_value={'result':{'points':[{'id':'one','score':0.25,'payload':{'text':'memory','source':'wiki'}}]}}
        # The gate query answers with the dense cosine of that point, not its RRF score.
        gate=Mock();gate.json.return_value={'result':{'points':[{'id':'one','score':0.71}]}}
        with patch.object(ce.requests,'post',side_effect=[response,gate]):
            hybrid=ce.search_knowledge_base([0.1],([1],[0.5]),score_threshold=0.55)
        with patch.object(ce.requests,'post',return_value=response):
            dense=ce.search_knowledge_base([0.1],None,score_threshold=0.55)
        self.assertEqual(len(hybrid),1);self.assertEqual(len(dense),0)

class MissingEmbeddingTests(unittest.TestCase):
    def test_missing_embedding_never_queries_qdrant(self):
        with patch.object(ce.requests,'post') as post, patch.object(ce,'lexical_search_in_vault',return_value=[{'id':'lexical'}]),patch.object(ce,'sqlite_keyword_search',return_value=[]):
            results,level,_,_=ce.search_with_fallback(None,([1],[1.0]),'query')
            self.assertEqual(level,'lexical');self.assertEqual(results,[{'id':'lexical'}]);post.assert_not_called()

if __name__=='__main__':unittest.main()
