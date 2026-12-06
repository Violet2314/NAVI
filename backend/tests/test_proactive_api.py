"""Isolated FastAPI tests exercise the actual feedback endpoints and desktop history."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import closing

from fastapi import FastAPI
from fastapi.testclient import TestClient
from api.proactive_feedback_routes import router
from api.chat_routes import router as chat_router, save_message, ensure_session
from api.routes import router as config_router
from proactive import constants as C
from proactive.settings import FIELDS
from proactive.engine import ProactiveEngine
from tests.test_proactive_feedback import Clock


class ProactiveApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / 'app.db')
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.executescript('''
                CREATE TABLE chat_sessions(id TEXT PRIMARY KEY,title TEXT,system_prompt TEXT,created_at TEXT,updated_at TEXT,message_count INTEGER DEFAULT 0,last_preview TEXT);
                CREATE TABLE chat_messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,tool_name TEXT,images TEXT,created_at TEXT);
            ''')
        self.engine = ProactiveEngine(self.path)
        self.engine.gate.now = Clock()
        self.engine.gate.quiet_hours = (0, 0)
        self.engine.experience.register_proactive_event('event', 'long_work', 'care')
        self.engine.experience.delivered('event', 'local_ws', '__proactive__')
        self.addCleanup(patch.stopall)
        patch('api.proactive_feedback_routes.engine', return_value=self.engine).start()
        patch('api.chat_routes.get_config', return_value=SimpleNamespace(data_dir=self.directory.name)).start()
        patch('api.routes._proactive_engine_ref', self.engine).start()
        patch('collector.idle_detector.get_idle_seconds', return_value=0).start()
        patch('api.routes.NAVI_HOME', Path(self.directory.name)).start()
        for constant in FIELDS.values():
            patch.object(C, constant, getattr(C, constant)).start()
        app = FastAPI()
        app.include_router(router)
        app.include_router(chat_router)
        app.include_router(config_router)
        self.client = TestClient(app)

    def test_seen_then_feedback_and_duplicate_http_retry(self):
        self.assertIsNotNone(self.client.post('/api/proactive/events/event/seen').json()['seen_at'])
        body = {'feedback': 'accept'}
        first = self.client.post('/api/proactive/events/event/feedback', json=body)
        second = self.client.post('/api/proactive/events/event/feedback', json=body)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()['applied'])
        self.assertFalse(second.json()['applied'])
        self.assertEqual(self.client.get('/api/proactive/events/event').json()['status'], 'accept')

    def test_invalid_body_and_unknown_id_have_no_policy_effect(self):
        for body in ({'feedback':'typo'}, {'feedback':'reject','quiet_hours':False}, {'feedback':'reject','quiet_hours':25},
                     {'feedback':'accept','quiet_hours':2}, {'feedback':'reject','chat_id':'other'}):
            self.assertEqual(self.client.post('/api/proactive/events/event/feedback',json=body).status_code, 422, body)
        self.assertEqual(self.client.post('/api/proactive/events/missing/seen').status_code, 404)
        self.assertEqual(self.engine.gate.get_stats()['threshold_offsets'], {})

    def test_quiet_and_resume_preserve_feedback_pause(self):
        self.client.post('/api/proactive/events/event/feedback', json={'feedback':'reject'})
        self.assertTrue(self.client.post('/api/proactive/quiet',json={'duration_minutes':120}).json()['is_silent'])
        result = self.client.delete('/api/proactive/quiet').json()
        self.assertFalse(result['is_silent'])
        self.assertIn('long_work',result['topic_pauses'])
        for duration in (-1, 0, 1441, True):
            self.assertEqual(self.client.post('/api/proactive/quiet',json={'duration_minutes':duration}).status_code,422)

    def test_quiet_feedback_is_not_a_content_rejection(self):
        response = self.client.post('/api/proactive/events/event/feedback', json={'feedback':'reject','quiet_hours':2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['feedback_source'], 'quiet')
        self.assertTrue(self.engine.gate.is_silent)
        self.assertEqual(self.engine.gate.get_stats()['threshold_offsets'], {})
        self.assertEqual(self.engine.gate.get_stats()['topic_pauses'], {})
        self.client.delete('/api/proactive/quiet')
        self.assertFalse(self.engine.gate.is_silent)

    def test_reload_keeps_message_identity_and_outcome(self):
        ensure_session('__proactive__')
        message_id = save_message('__proactive__','assistant','要休息一下吗？')
        self.engine.experience.delivered('event','local_ws','__proactive__',message_id=message_id)
        self.client.post('/api/proactive/events/event/feedback',json={'feedback':'reject'})
        response = self.client.get('/api/chat/sessions/__proactive__/messages')
        self.assertEqual(response.status_code, 200)
        metadata = response.json()[0]['proactive_feedback']
        self.assertEqual(metadata['event_id'],'event')
        self.assertEqual(metadata['status'],'reject')

    def test_partial_config_save_keeps_existing_fields_and_applies_next_decision(self):
        import yaml
        path = Path(self.directory.name) / 'config.yaml'
        path.write_text('unrelated: kept\nproactive:\n  gate_quiet_hours_start: 22\n', encoding='utf-8')
        self.assertEqual(self.client.post('/api/proactive/config', json={'gate_quiet_hours_start':22}).status_code, 200)
        self.assertEqual(self.client.post('/api/proactive/config', json={'feedback_ignore_pause_step_sec':600}).status_code, 200)
        config = yaml.safe_load(path.read_text(encoding='utf-8'))
        self.assertEqual(config['unrelated'], 'kept')
        self.assertEqual(config['proactive']['gate_quiet_hours_start'], 22)
        self.assertEqual(C.FEEDBACK_IGNORE_PAUSE_STEP_SEC, 600)
        self.assertEqual(self.engine.gate.quiet_hours[0], 22)

    def test_invalid_policy_weights_do_not_write_or_apply(self):
        path = Path(self.directory.name) / 'config.yaml'
        for body in ({'feedback_timeout_delta': .25}, {'feedback_ignore_pause_max_sec':60},
                     {'feedback_offset_half_life_sec':0}, {'feedback_ignore_streak_reset_sec':-1},
                     {'gate_base_threshold':True}, {'patrol_interval_sec':0}, {'unknown_parameter':2}):
            response = self.client.post('/api/proactive/config', json=body)
            self.assertEqual(response.status_code, 422, body)
        self.assertFalse(path.exists())
        self.assertEqual(C.FEEDBACK_TIMEOUT_DELTA, 0)

    def test_idle_desktop_is_not_evidence_of_attention(self):
        with patch('collector.idle_detector.get_idle_seconds', return_value=600):
            result = self.client.post('/api/proactive/events/event/seen').json()
        self.assertIsNone(result['seen_at'])
        self.assertEqual(result['attention_seconds'], 0)


if __name__ == '__main__':
    unittest.main()
