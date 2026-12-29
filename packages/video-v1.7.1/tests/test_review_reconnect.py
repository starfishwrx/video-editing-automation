"""Only recover known pre-answer connection notices inside a completed review."""
import json
import unittest
from uuid import uuid4

from tools.acceptance.agent_runner import parse


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.thread = str(uuid4())
        self.begin = [{"type": "thread.started", "thread_id": self.thread}, {"type": "turn.started"}]
        self.retry = {"type": "error", "message": "Reconnecting... 2/5 (stream disconnected before completion: "
                                                  "websocket closed by server before response.completed)"}
        self.timeout = {"type": "error", "message": "Reconnecting... 3/5 (request timed out)"}
        self.final = {"type": "item.completed", "item": {"type": "agent_message", "text": '{"status":"FAIL"}'}}
        self.end = {"type": "turn.completed"}

    def read(self, *events):
        return parse(b"\n".join(json.dumps(e).encode() for e in [*self.begin, *events]))

    def test_complete_response_preserves_rejection(self):
        self.assertEqual(self.read(self.retry, self.timeout, self.final, self.end), (self.thread, {"status": "FAIL"}))

    def test_never_accept_incomplete_or_other_errors(self):
        for events in ((self.retry, self.final), (self.retry, self.end), (self.retry, self.timeout, self.final,
                       {"type": "turn.failed"}), (self.final, self.retry, self.end),
                       (self.timeout, self.retry, self.final, self.end), (self.retry, self.retry, self.final, self.end),
                       (dict(self.retry, item={}), self.final, self.end),
                       (dict(self.retry, message="Reconnecting... 2/5 (authentication failed)"), self.final, self.end)):
            with self.subTest(events=events), self.assertRaises(ValueError):
                self.read(*events)

    def test_reconnect_does_not_allow_tools_or_two_answers(self):
        with self.assertRaisesRegex(ValueError, "UNEXPECTED_TOOL"):
            self.read(self.retry, {"type": "item.completed", "item": {"type": "command_execution"}},
                      self.final, self.end)
        with self.assertRaisesRegex(ValueError, "FINAL_MISSING"):
            self.read(self.retry, self.final, self.final, self.end)
