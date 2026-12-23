import tempfile
import unittest
from pathlib import Path

from server import Chat, HOST


class MessageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "chat.sqlite3"
        self.chat = Chat(self.path)
        self.data = {"room": 1, "body": "Meet at the library", "request_id": "a" * 32}

    def history(self, chat):
        return chat.messages(HOST, 1, 2**63 - 1)["messages"]

    def test_retry_after_restart_returns_one_saved_message(self):
        first = self.chat.send(HOST, self.data)
        restarted = Chat(self.path)
        self.assertEqual(restarted.send(HOST, self.data), first)
        self.assertEqual([row["body"] for row in self.history(restarted)], [self.data["body"]])

    def test_identical_text_with_two_request_ids_is_two_messages(self):
        self.chat.send(HOST, self.data)
        self.chat.send(HOST, dict(self.data, request_id="b" * 32))
        self.assertEqual(len(self.history(self.chat)), 2)

    def test_empty_message_is_not_saved(self):
        with self.assertRaises(ValueError):
            self.chat.send(HOST, dict(self.data, body="   "))
        self.assertEqual(self.history(self.chat), [])
