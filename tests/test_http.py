import ipaddress
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from server import CampusServer, Chat


class ChatHTTPTests(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        chat = Chat(Path(data.name) / "http.sqlite3")
        self.host = self.start(chat)
        self.guest = self.start(chat, ipaddress.ip_network("127.0.0.0/8"))
        chat.share_at(self.guest.origin)

    def start(self, chat, subnet=None):
        server = CampusServer(("127.0.0.1", 0), chat, subnet)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server

    def request(self, server, path, data=None, cookie="", status=200):
        conn = HTTPConnection(*server.server_address, timeout=4)
        try:
            headers = {"Origin": server.origin, "Cookie": cookie, "Content-Type": "application/json"}
            body = json.dumps(data) if data is not None else None
            conn.request("POST" if body else "GET", "/api/" + path, body, headers)
            res = conn.getresponse()
            payload = res.read()
            self.assertEqual(res.status, status, payload)
            return json.loads(payload), res.getheader("Set-Cookie", "").split(";")[0]
        finally:
            conn.close()

    def invite(self):
        data, _ = self.request(self.host, "invite", {})
        return data["link"].split("#join=")[1]

    def test_guest_retry_and_host_reply(self):
        _, cookie = self.request(self.guest, "join", {"name": "Rina", "invite": self.invite()}, status=201)
        self.assertTrue(cookie)
        message = {"room": 1, "body": "Hello", "request_id": "a" * 32}
        first, _ = self.request(self.guest, "messages", message, cookie, 201)
        retry, _ = self.request(self.guest, "messages", message, cookie, 201)
        self.assertEqual(first["id"], retry["id"])
        history, _ = self.request(self.host, "messages?room=1")
        self.assertEqual([m["body"] for m in history["messages"]], ["Hello"])
        self.request(self.host, "messages", dict(message, body="Hi", request_id="b" * 32), status=201)
        history, _ = self.request(self.guest, "messages?room=1", cookie=cookie)
        self.assertEqual([m["body"] for m in history["messages"]], ["Hello", "Hi"])

    def test_replaced_invite_does_not_create_a_guest_session(self):
        old = self.invite()
        self.invite()
        _, cookie = self.request(self.guest, "join", {"name": "Rina", "invite": old}, status=403)
        self.assertFalse(cookie)
        self.request(self.guest, "messages?room=1", status=401)
