"""Evidence accounting must preserve missing/implicit/explicit distinctions."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from evaluation.feedback_report import summarize
from proactive.experience import ExperienceLearner
from proactive.gate import GateKeeper


class FeedbackReportTests(unittest.TestCase):
    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'missing.db'
            with self.assertRaises(sqlite3.OperationalError):
                summarize(path)
            self.assertFalse(path.exists())

    def test_report_does_not_count_timeouts_or_expiry_as_explicit_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'app.db'
            learner = ExperienceLearner(GateKeeper(str(path)))
            for event in ('unseen', 'visible', 'rejected', 'accepted', 'quiet'):
                learner.register_proactive_event(event, 'long_work', 'care')
            # Freeze observed outcomes, independently of the policy that produced them.
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE proactive_events SET status='expired',feedback_source='insufficient_attention' WHERE event_id='unseen'")
                conn.execute("UPDATE proactive_events SET seen_at='2026-12-06',status='ignore',feedback='ignore',feedback_source='timeout' WHERE event_id='visible'")
                conn.execute("UPDATE proactive_events SET status='reject',feedback='reject',feedback_source='explicit' WHERE event_id='rejected'")
                conn.execute("UPDATE proactive_events SET status='accept',feedback='accept',feedback_source='text' WHERE event_id='accepted'")
                conn.execute("UPDATE proactive_events SET status='reject',feedback='reject',feedback_source='quiet' WHERE event_id='quiet'")
            before = path.read_bytes()
            result = summarize(path)
            self.assertEqual(result['events'], {'created': 5, 'expired': 1, 'display_acknowledged': 1,
                                               'visible_non_response': 1, 'explicit_reject': 1,
                                               'matched_text_accept': 1, 'quiet_request': 1})
            self.assertEqual(result['events'], result['by_trigger']['long_work'])
            self.assertEqual(path.read_bytes(), before)
