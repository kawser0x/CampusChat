"""Serve Campus Chat to browsers on the selected Wi-Fi IPv4 subnet."""

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import webbrowser
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from math import ceil
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from vendor import segno
from wifi import wifi_adapters


HOST = 1
ANNOUNCEMENTS = 2
PORT = 8787
LOCAL_GUEST_IP = "127.0.0.2"
LOOPBACK_SUBNET = ipaddress.ip_network("127.0.0.0/8")
COOKIE = "campus_http_session"
LEGACY_COOKIE = "campus_tcp_session"
INVITE_SECONDS = 600
JOIN_ATTEMPTS = 5
JOIN_WINDOW_SECONDS = 60
MAX_LIVE_TABS = 100
MAX_TABS_PER_USER = 4
MAX_GROUP_MEMBERS = 50
TYPING_SECONDS = 5
AVATAR_LIMIT = 256 * 1024
PROFILE_POST_LIMIT = 4 * ((AVATAR_LIMIT + 2) // 3) + 2048
# Live streams stay open while the same browsers send messages and refresh their chats.
HTTP_CONNECTION_SLOTS = MAX_LIVE_TABS * 3 + 32
FILE_LIMIT = 5 * 1024 * 1024
POST_LIMIT = 4 * ((FILE_LIMIT + 2) // 3) + 65_536
PUBLIC = Path(__file__).resolve().parent / "static"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/logo.png": ("campus-chat-logo.png", "image/png"),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
    session TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL,
    public INTEGER NOT NULL DEFAULT 0, direct_pair TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS members (
    room INTEGER REFERENCES rooms(id), user INTEGER REFERENCES users(id), PRIMARY KEY (room, user)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, room INTEGER NOT NULL REFERENCES rooms(id),
    sender INTEGER NOT NULL REFERENCES users(id), body TEXT NOT NULL, sent_at INTEGER NOT NULL,
    request_id TEXT NOT NULL, filename TEXT, attachment BLOB, UNIQUE (sender, request_id)
);
CREATE INDEX IF NOT EXISTS room_messages ON messages(room, id);
CREATE TABLE IF NOT EXISTS receipts (
    message INTEGER REFERENCES messages(id), user INTEGER REFERENCES users(id),
    status INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (message, user)
);
CREATE INDEX IF NOT EXISTS user_receipts ON receipts(user, status, message);
CREATE TABLE IF NOT EXISTS announcement_pin (
    room INTEGER PRIMARY KEY REFERENCES rooms(id),
    message INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS profile_photos (
    user INTEGER PRIMARY KEY REFERENCES users(id), image BLOB NOT NULL, version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deleted_accounts (
    user INTEGER PRIMARY KEY REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS blocks (
    blocker INTEGER REFERENCES users(id), blocked INTEGER REFERENCES users(id),
    PRIMARY KEY (blocker, blocked)
);
CREATE INDEX IF NOT EXISTS blocks_recipient ON blocks(blocked);
CREATE TABLE IF NOT EXISTS group_owners (
    room INTEGER PRIMARY KEY REFERENCES rooms(id), owner INTEGER REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS message_details (
    message INTEGER PRIMARY KEY REFERENCES messages(id),
    reply_to INTEGER REFERENCES messages(id), edited INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS room_edits (
    room INTEGER PRIMARY KEY REFERENCES rooms(id), revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO users (id, name, name_key) VALUES (1, 'Host', 'host');
INSERT OR IGNORE INTO rooms (id, title, kind, public) VALUES
    (1, 'General', 'group', 1), (2, 'Announcements', 'announcement', 1);
INSERT OR IGNORE INTO group_owners (room, owner)
SELECT r.id, MIN(m.user) FROM rooms r LEFT JOIN members m ON m.room = r.id
WHERE r.kind = 'group' AND NOT r.public GROUP BY r.id;
"""


class ApiError(Exception):
    def __init__(self, status, message, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def clean_name(value):
    if not isinstance(value, str):
        raise ValueError("Enter a name.")
    name = " ".join(value.split())
    if not 1 <= len(name) <= 40 or not all(c.isprintable() or c in "\u200c\u200d" for c in name):
        raise ValueError("Use a name between 1 and 40 characters.")
    return name


def positive_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("Invalid ID.")
    return value


def message_text(value):
    if not isinstance(value, str) or len(value) > 4000 or "\x00" in value:
        raise ApiError(400, "Use a message of up to 4,000 characters.")
    value.encode("utf-8")
    return value.strip()


def attachment(data):
    if data is None:
        return None, None
    name, encoded = data["name"], data["data"]
    if (not isinstance(name, str) or not 1 <= len(name) <= 180 or not name.isprintable()
            or any(char in name for char in '/\\:*?"<>|')):
        raise ValueError("Invalid file name.")
    if not isinstance(encoded, str) or len(encoded) > 4 * ((FILE_LIMIT + 2) // 3):
        raise ValueError("Use a file up to 5 MB.")
    contents = base64.b64decode(encoded, validate=True)
    suffix = Path(name).suffix.lower()
    valid = {
        ".pdf": contents.startswith(b"%PDF-"),
        ".png": contents.startswith(b"\x89PNG\r\n\x1a\n"),
        ".jpg": contents.startswith(b"\xff\xd8\xff"),
        ".jpeg": contents.startswith(b"\xff\xd8\xff"),
        ".webp": contents[:4] == b"RIFF" and contents[8:12] == b"WEBP",
    }
    if len(contents) > FILE_LIMIT or not valid.get(suffix):
        raise ValueError("Choose a PDF, PNG, JPEG, or WebP file up to 5 MB.")
    return name, contents


class Chat:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.changed = threading.Condition()
        self.guest_origin = None
        self.local_origin = None
        self.local_only = False
        self.invite = None
        self.invite_token = ""
        self.invite_deadline = 0
        self.invite_qr = b""
        self.join_attempts = {}
        self.join_sweep_at = 0
        self.revision = 0
        self.active = Counter()
        self.typing_users = {}
        self.closed_users = set()
        self.stopping = False
        with self.database() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def database(self, write=False, user=None):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            if user is not None and db.execute("SELECT 1 FROM deleted_accounts WHERE user = ?", (user,)).fetchone():
                raise ApiError(401, "This account has been deleted.")
            yield db

    def notify(self):
        with self.changed:
            self.revision += 1
            self.changed.notify_all()

    def new_invite(self):
        if not self.guest_origin:
            raise ApiError(409, "Campus Chat sharing is still starting.")
        with self.changed:
            token = secrets.token_urlsafe(24)
            link = f"{self.guest_origin}/#join={token}"
            qr = BytesIO()
            segno.make_qr(link, error="m").save(qr, kind="png", border=4, scale=8)
            self.invite_token = token
            self.invite_deadline = time.monotonic() + INVITE_SECONDS
            self.invite = {"link": link, "expires_at": int((time.time() + INVITE_SECONDS) * 1000)}
            if self.local_origin:
                self.invite["local_link"] = f"{self.local_origin}/#join={token}"
            self.invite_qr = qr.getvalue()
            self.notify()
            return self.invite

    def share_at(self, origin):
        with self.changed:
            self.guest_origin = origin
            self.local_only = origin == self.local_origin
            return self.new_invite()

    def qr(self):
        with self.changed:
            if not self.invite or time.monotonic() >= self.invite_deadline:
                raise ApiError(410, "Create a new invite to show a QR code.")
            return self.invite_qr

    def check_join_limit(self, client_ip):
        with self.changed:
            now = time.monotonic()
            if now >= self.join_sweep_at:
                self.join_attempts = {ip: entry for ip, entry in self.join_attempts.items() if entry[0] > now}
                self.join_sweep_at = now + JOIN_WINDOW_SECONDS
            ends, count = self.join_attempts.get(client_ip, (now + JOIN_WINDOW_SECONDS, 0))
            if ends <= now:
                ends, count = now + JOIN_WINDOW_SECONDS, 0
            if count >= JOIN_ATTEMPTS:
                remaining = ceil(ends - now)
                raise ApiError(429, f"Too many join attempts. Try again in {remaining} seconds.", remaining)
            self.join_attempts[client_ip] = (ends, count + 1)

    def guest(self, token):
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            return None
        with self.database() as db:
            row = db.execute("SELECT id FROM users WHERE session = ?", (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        return row["id"] if row else None

    def join(self, name, invite):
        name = clean_name(name)
        token = secrets.token_urlsafe(32)
        with self.changed:
            if (time.monotonic() >= self.invite_deadline or not isinstance(invite, str)
                    or not invite.isascii() or not hmac.compare_digest(invite, self.invite_token)):
                raise ApiError(403, "This invite has expired or been replaced. Ask the host for a new link.")
            with self.database(write=True) as db:
                db.execute("INSERT INTO users (name, name_key, session) VALUES (?, ?, ?)",
                           (name, name.casefold(), hashlib.sha256(token.encode()).hexdigest()))
            self.notify()
        return token

    @staticmethod
    def room_for(db, room_id, user):
        room = db.execute(
            """SELECT rooms.*, (SELECT owner FROM group_owners WHERE room = rooms.id) AS owner
               FROM rooms WHERE id = ?
               AND (public OR EXISTS (SELECT 1 FROM members WHERE room = rooms.id AND user = ?))""",
            (room_id, user),
        ).fetchone()
        if not room:
            raise ApiError(404, "Chat not found.")
        return room

    @staticmethod
    def ensure_can_send(db, room, user):
        if room["kind"] == "announcement" and user != HOST:
            raise ApiError(403, "Only the host can post announcements.")
        if room["kind"] == "direct":
            peer = db.execute(
                """SELECT user FROM members WHERE room = ? AND user != ?
                   AND user NOT IN (SELECT user FROM deleted_accounts)""", (room["id"], user),
            ).fetchone()
            if not peer or db.execute(
                "SELECT 1 FROM blocks WHERE (blocker = ? AND blocked = ?) OR (blocker = ? AND blocked = ?)",
                (user, peer["user"], peer["user"], user),
            ).fetchone():
                raise ApiError(403, "Direct messaging is unavailable for this chat.")

    def state(self, user):
        with self.changed:
            online = set(self.active)
            invite = self.invite if user == HOST else None
        with self.database(user=user) as db:
            people = [dict(row) | {"online": row["id"] in online, "host": row["id"] == HOST}
                      for row in db.execute(
                          """SELECT u.id, u.name, p.version AS photo FROM users u
                             LEFT JOIN profile_photos p ON p.user = u.id
                             WHERE u.id NOT IN (SELECT user FROM deleted_accounts) ORDER BY u.name_key"""
                      )]
            blocked = db.execute(
                "SELECT blocker, blocked FROM blocks WHERE blocker = ? OR blocked = ?", (user, user),
            ).fetchall()
            blocked_by_me = {row["blocked"] for row in blocked if row["blocker"] == user}
            unavailable = blocked_by_me | {row["blocker"] for row in blocked if row["blocked"] == user}
            rooms = [dict(row) for row in db.execute(
                """SELECT r.id, r.title, r.kind, r.public, o.owner,
                          (SELECT user FROM members WHERE room = r.id AND user != ? LIMIT 1) AS peer,
                          (SELECT COUNT(*) FROM members WHERE room = r.id) AS members,
                          m.id AS last_id, m.sent_at, CASE WHEN md.deleted THEN 'Message deleted'
                            ELSE COALESCE(NULLIF(m.body, ''), m.filename, '') END AS preview,
                          (SELECT COUNT(*) FROM receipts x JOIN messages y ON x.message = y.id
                           WHERE x.user = ? AND x.status < 2 AND y.room = r.id) AS unread
                   FROM rooms r LEFT JOIN messages m ON m.id = (SELECT MAX(id) FROM messages WHERE room = r.id)
                   LEFT JOIN message_details md ON md.message = m.id
                   LEFT JOIN group_owners o ON o.room = r.id
                   WHERE r.public OR EXISTS (SELECT 1 FROM members WHERE room = r.id AND user = ?)
                   ORDER BY (r.id = 1) DESC, (r.id = 2) DESC, m.id DESC, r.id DESC""",
                (user, user, user),
            )]
            pending = [row[0] for row in db.execute(
                "SELECT message FROM receipts WHERE user = ? AND status = 0 ORDER BY message DESC LIMIT 120", (user,)
            )]
        living = {person["id"] for person in people}
        for room in rooms:
            if room["public"]:
                room["members"] = len(people)
            if room["kind"] == "direct":
                room["peer_closed"] = room["peer"] not in living
                room["blocked_by_me"] = room["peer"] in blocked_by_me
                room["can_send"] = not room["peer_closed"] and room["peer"] not in unavailable
            else:
                room["can_send"] = room["kind"] != "announcement" or user == HOST
        return {"user": user, "people": people, "rooms": rooms, "pending": pending, "invite": invite,
                "group_member_limit": MAX_GROUP_MEMBERS, "blocked": sorted(blocked_by_me),
                "can_delete_account": user != HOST, "local_only": self.local_only}

    def new_room(self, user, data):
        kind = data["kind"]
        if kind == "direct":
            peer = positive_id(data["peer"])
            if peer == user:
                raise ValueError("Choose someone else to start a direct chat.")
            users = sorted((user, peer))
            pair = f"{users[0]}:{users[1]}"
            title = ""
        elif kind == "group":
            if not isinstance(data.get("members"), list):
                raise ValueError("Choose some members.")
            users = sorted({positive_id(member) for member in data["members"]} | {user})
            if not 2 <= len(users) <= MAX_GROUP_MEMBERS:
                raise ApiError(400, f"Choose between 1 and {MAX_GROUP_MEMBERS - 1} other people.")
            pair = None
            title = clean_name(data["title"])
        else:
            raise ValueError("Choose a group or direct chat.")
        with self.database(write=True, user=user) as db:
            if pair:
                existing = db.execute("SELECT id FROM rooms WHERE direct_pair = ?", (pair,)).fetchone()
                if existing:
                    return existing["id"]
            for member in users:
                if not db.execute(
                    "SELECT 1 FROM users WHERE id = ? AND id NOT IN (SELECT user FROM deleted_accounts)", (member,),
                ).fetchone():
                    raise ApiError(400, "A selected person could not be found.")
            room = db.execute("INSERT INTO rooms (title, kind, direct_pair) VALUES (?, ?, ?)",
                              (title, kind, pair)).lastrowid
            db.executemany("INSERT INTO members VALUES (?, ?)", [(room, member) for member in users])
            if kind == "group":
                db.execute("INSERT INTO group_owners VALUES (?, ?)", (room, user))
        self.notify()
        return room

    def group_members(self, user, room_id):
        with self.database(user=user) as db:
            room = self.room_for(db, room_id, user)
            if room["kind"] != "group" or room["public"]:
                raise ApiError(404, "Private group not found.")
            people = [dict(row) for row in db.execute(
                """SELECT u.id, u.name FROM members m JOIN users u ON u.id = m.user
                   WHERE m.room = ? ORDER BY u.name_key""", (room_id,),
            )]
        return {"people": people, "owner": room["owner"], "title": room["title"]}

    def change_members(self, user, data):
        room_id = positive_id(data["room"])
        add, remove = data.get("add", []), data.get("remove", [])
        if not isinstance(add, list) or not isinstance(remove, list):
            raise ApiError(400, "Choose people to add or remove.")
        add, remove = {positive_id(id_value) for id_value in add}, {positive_id(id_value) for id_value in remove}
        if add & remove or user in remove:
            raise ApiError(400, "The group owner must remain a member.")
        with self.database(write=True, user=user) as db:
            room = self.room_for(db, room_id, user)
            if room["public"] or room["kind"] != "group" or room["owner"] != user:
                raise ApiError(403, "Only the group owner can change members.")
            current = {row[0] for row in db.execute("SELECT user FROM members WHERE room = ?", (room_id,))}
            remaining = (current - remove) | add
            if len(remaining) > MAX_GROUP_MEMBERS:
                raise ApiError(400, f"A group can have up to {MAX_GROUP_MEMBERS} members.")
            adding = remaining - current
            for member in adding:
                if not db.execute(
                    "SELECT 1 FROM users WHERE id = ? AND id NOT IN (SELECT user FROM deleted_accounts)", (member,),
                ).fetchone():
                    raise ApiError(400, "A selected person could not be found.")
            removing = [(room_id, member) for member in current - remaining]
            db.executemany("DELETE FROM members WHERE room = ? AND user = ?", removing)
            db.executemany(
                """DELETE FROM receipts WHERE user = ? AND status = 0
                   AND message IN (SELECT id FROM messages WHERE room = ?)""",
                [(member, room_id) for _, member in removing],
            )
            db.executemany("INSERT INTO members VALUES (?, ?)", [(room_id, member) for member in adding])
        with self.changed:
            for _, member in removing:
                self.typing_users.pop((room_id, member), None)
            self.notify()

    def send(self, user, data):
        request_id = data["request_id"]
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ValueError("Invalid message identifier.")
        room_id = positive_id(data["room"])
        body = message_text(data.get("body", ""))
        reply = data.get("reply_to")
        if reply is not None:
            reply = positive_id(reply)
        filename, contents = attachment(data.get("file"))
        if not body and not filename:
            raise ValueError("Enter a message or attach a file.")
        with self.database(write=True, user=user) as db:
            room = self.room_for(db, room_id, user)
            existing = db.execute("SELECT id, room FROM messages WHERE sender = ? AND request_id = ?",
                                  (user, request_id)).fetchone()
            if existing:
                if existing["room"] != room_id:
                    raise ApiError(409, "This message ID was already used.")
                return existing["id"]
            self.ensure_can_send(db, room, user)
            if reply is not None and not db.execute(
                """SELECT 1 FROM messages m LEFT JOIN message_details d ON d.message = m.id
                   WHERE m.id = ? AND m.room = ? AND NOT COALESCE(d.deleted, 0)""", (reply, room_id),
            ).fetchone():
                raise ApiError(404, "The message you are replying to is unavailable.")
            message = db.execute(
                """INSERT INTO messages (room, sender, body, sent_at, request_id, filename, attachment)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (room_id, user, body, int(time.time() * 1000), request_id, filename, contents),
            ).lastrowid
            if reply is not None:
                db.execute("INSERT INTO message_details (message, reply_to) VALUES (?, ?)", (message, reply))
            if room["public"]:
                db.execute(
                    """INSERT INTO receipts (message, user) SELECT ?, id FROM users
                       WHERE id != ? AND id NOT IN (SELECT user FROM deleted_accounts)""", (message, user),
                )
            else:
                db.execute("INSERT INTO receipts (message, user) SELECT ?, user FROM members WHERE room = ? AND user != ?",
                           (message, room_id, user))
        with self.changed:
            self.typing_users.pop((room_id, user), None)
            self.notify()
        return message

    def messages(self, user, room_id, before):
        with self.changed:
            now = time.monotonic()
            typing = [person for (room, person), expires in self.typing_users.items()
                      if room == room_id and person != user and expires > now]
        with self.database(user=user) as db:
            db.execute("BEGIN")
            room = self.room_for(db, room_id, user)
            if typing and not room["public"]:
                members = {row[0] for row in db.execute("SELECT user FROM members WHERE room = ?", (room_id,))}
                typing = [person for person in typing if person in members]
            revision = db.execute("SELECT revision FROM room_edits WHERE room = ?", (room_id,)).fetchone()
            pinned = db.execute(
                """SELECT m.id, m.body, m.filename FROM announcement_pin p
                   JOIN messages m ON m.id = p.message WHERE p.room = ?""",
                (room_id,),
            ).fetchone() if room_id == ANNOUNCEMENTS else None
            rows = db.execute(
                """SELECT m.id, m.sender, u.name, m.body, m.sent_at, m.filename, length(m.attachment) AS size,
                          CASE WHEN m.sender = ? THEN (SELECT COUNT(*) FROM receipts WHERE message = m.id) END AS targets,
                          CASE WHEN m.sender = ? THEN (SELECT COUNT(*) FROM receipts WHERE message = m.id AND status >= 1) END AS delivered,
                          CASE WHEN m.sender = ? THEN (SELECT COUNT(*) FROM receipts WHERE message = m.id AND status = 2) END AS seen,
                          receipt.status AS my_receipt, COALESCE(d.edited, 0) AS edited,
                          COALESCE(d.deleted, 0) AS deleted, d.reply_to, ru.name AS reply_name,
                          CASE WHEN rd.deleted THEN 'Message deleted'
                               ELSE COALESCE(NULLIF(substr(rm.body, 1, 160), ''), rm.filename) END AS reply_preview
                   FROM messages m JOIN users u ON u.id = m.sender
                   LEFT JOIN receipts receipt ON receipt.message = m.id AND receipt.user = ?
                   LEFT JOIN message_details d ON d.message = m.id
                   LEFT JOIN messages rm ON rm.id = d.reply_to
                   LEFT JOIN users ru ON ru.id = rm.sender
                   LEFT JOIN message_details rd ON rd.message = rm.id
                   WHERE m.room = ? AND m.id < ? ORDER BY m.id DESC LIMIT 61""",
                (user, user, user, user, room_id, before),
            ).fetchall()
        return {"messages": [dict(row) for row in reversed(rows[:60])], "older": len(rows) > 60,
                "pinned": dict(pinned) if pinned else None, "typing": typing,
                "edit_revision": revision["revision"] if revision else 0}

    def change_message(self, user, data, delete=False):
        mid = positive_id(data["message"])
        with self.database(write=True, user=user) as db:
            message = db.execute(
                """SELECT m.room, m.sender, m.filename, COALESCE(d.deleted, 0) AS deleted
                   FROM messages m LEFT JOIN message_details d ON d.message = m.id WHERE m.id = ?""", (mid,),
            ).fetchone()
            if not message or message["sender"] != user:
                raise ApiError(403, "You can only change your own messages.")
            room = self.room_for(db, message["room"], user)
            if message["deleted"]:
                if delete:
                    return
                raise ApiError(404, "This message has been deleted.")
            if delete:
                db.execute("UPDATE messages SET body = '', filename = NULL, attachment = NULL WHERE id = ?", (mid,))
                db.execute("""INSERT INTO message_details (message, deleted) VALUES (?, 1)
                              ON CONFLICT(message) DO UPDATE SET deleted = 1""", (mid,))
                db.execute("DELETE FROM announcement_pin WHERE message = ?", (mid,))
                db.execute("DELETE FROM receipts WHERE message = ?", (mid,))
            else:
                self.ensure_can_send(db, room, user)
                body = message_text(data.get("body", ""))
                if not body and not message["filename"]:
                    raise ApiError(400, "Enter a message.")
                db.execute("UPDATE messages SET body = ? WHERE id = ?", (body, mid))
                db.execute("""INSERT INTO message_details (message, edited) VALUES (?, 1)
                              ON CONFLICT(message) DO UPDATE SET edited = 1""", (mid,))
            db.execute("""INSERT INTO room_edits VALUES (?, 1)
                          ON CONFLICT(room) DO UPDATE SET revision = revision + 1""", (room["id"],))
        self.notify()

    def typing(self, user, data):
        room_id = positive_id(data["room"])
        active = data["active"]
        if type(active) is not bool:
            raise ApiError(400, "Invalid typing status.")
        with self.database(user=user) as db:
            room = self.room_for(db, room_id, user)
            if active:
                self.ensure_can_send(db, room, user)
        with self.changed:
            if user in self.closed_users:
                return
            key = (room_id, user)
            previous = self.typing_users.pop(key, None)
            if active:
                self.typing_users[key] = time.monotonic() + TYPING_SECONDS
            if active != bool(previous):
                self.notify()

    def expire_typing(self, now):
        expired = [key for key, deadline in self.typing_users.items() if deadline <= now]
        for key in expired:
            del self.typing_users[key]
        if expired:
            self.notify()

    def pin_announcement(self, user, message):
        if user != HOST:
            raise ApiError(403, "Only the host can pin announcements.")
        with self.database(write=True) as db:
            if message is None:
                db.execute("DELETE FROM announcement_pin WHERE room = ?", (ANNOUNCEMENTS,))
            else:
                mid = positive_id(message)
                if not db.execute(
                    """SELECT 1 FROM messages m LEFT JOIN message_details d ON d.message = m.id
                       WHERE m.id = ? AND m.room = ? AND NOT COALESCE(d.deleted, 0)""", (mid, ANNOUNCEMENTS),
                ).fetchone():
                    raise ApiError(404, "Announcement not found.")
                db.execute(
                    """INSERT INTO announcement_pin VALUES (?, ?)
                       ON CONFLICT(room) DO UPDATE SET message = excluded.message""",
                    (ANNOUNCEMENTS, mid),
                )
        self.notify()

    def receipts(self, user, data):
        updates = []
        for key, status in (("delivered", 1), ("seen", 2)):
            ids = data.get(key, [])
            if not isinstance(ids, list) or len(ids) > 120:
                raise ValueError("Invalid receipt list.")
            updates.extend((status, user, positive_id(mid), status) for mid in ids)
        if updates:
            with self.database(write=True, user=user) as db:
                result = db.executemany(
                    """UPDATE receipts SET status = ? WHERE user = ? AND message = ? AND status < ?
                       AND EXISTS (SELECT 1 FROM messages m JOIN rooms r ON r.id = m.room
                           WHERE m.id = receipts.message AND (r.public OR EXISTS
                             (SELECT 1 FROM members WHERE room = r.id AND user = receipts.user)))""",
                    updates,
                )
            if result.rowcount:
                self.notify()

    def file(self, user, mid):
        with self.database(user=user) as db:
            row = db.execute(
                """SELECT m.filename, m.attachment FROM messages m JOIN rooms r ON r.id = m.room
                   WHERE m.id = ? AND m.filename IS NOT NULL
                   AND (r.public OR EXISTS (SELECT 1 FROM members WHERE room = r.id AND user = ?))""",
                (mid, user),
            ).fetchone()
        if not row:
            raise ApiError(404, "File not found.")
        return row

    def profile(self, user, data):
        name = clean_name(data.get("name"))
        encoded = data.get("photo")
        if encoded is not None:
            if not isinstance(encoded, str) or not 0 < len(encoded) <= 4 * ((AVATAR_LIMIT + 2) // 3):
                raise ApiError(400, "Choose a profile photo up to 256 KB.")
            photo = base64.b64decode(encoded, validate=True)
            if len(photo) > AVATAR_LIMIT or not photo.startswith(b"\xff\xd8\xff") or not photo.endswith(b"\xff\xd9"):
                raise ApiError(400, "Choose a JPEG profile photo up to 256 KB.")
        with self.database(write=True, user=user) as db:
            db.execute("UPDATE users SET name = ?, name_key = ? WHERE id = ?", (name, name.casefold(), user))
            if encoded is not None:
                db.execute(
                    """INSERT INTO profile_photos VALUES (?, ?, ?)
                       ON CONFLICT(user) DO UPDATE SET image = excluded.image, version = excluded.version""",
                    (user, photo, secrets.token_hex(8)),
                )
            elif "photo" in data:
                db.execute("DELETE FROM profile_photos WHERE user = ?", (user,))
        self.notify()

    def profile_photo(self, user, peer):
        with self.database(user=user) as db:
            row = db.execute("SELECT image, version FROM profile_photos WHERE user = ?", (peer,)).fetchone()
        if not row:
            raise ApiError(404, "Profile photo not found.")
        return row

    def set_block(self, user, peer, blocked):
        if user == peer or type(blocked) is not bool:
            raise ApiError(400, "Choose another person.")
        with self.database(write=True, user=user) as db:
            if blocked:
                if not db.execute(
                    "SELECT 1 FROM users WHERE id = ? AND id NOT IN (SELECT user FROM deleted_accounts)", (peer,),
                ).fetchone():
                    raise ApiError(404, "This account is unavailable.")
                db.execute("INSERT OR IGNORE INTO blocks VALUES (?, ?)", (user, peer))
            else:
                db.execute("DELETE FROM blocks WHERE blocker = ? AND blocked = ?", (user, peer))
            direct = db.execute("SELECT id FROM rooms WHERE direct_pair = ?",
                                (f"{min(user, peer)}:{max(user, peer)}",)).fetchone()
        with self.changed:
            if blocked and direct:
                for person in (user, peer):
                    self.typing_users.pop((direct["id"], person), None)
            self.notify()

    def delete_account(self, user, confirmation):
        if user == HOST:
            raise ApiError(403, "The host account is used to run the server.")
        if confirmation != "DELETE":
            raise ApiError(400, "Enter DELETE to confirm account deletion.")
        with self.database(write=True, user=user) as db:
            db.execute("INSERT INTO deleted_accounts VALUES (?)", (user,))
            db.execute("UPDATE users SET name = 'Deleted user', name_key = ?, session = NULL WHERE id = ?",
                       (f"\x00deleted:{user}", user))
            db.execute("DELETE FROM profile_photos WHERE user = ?", (user,))
            db.execute("DELETE FROM blocks WHERE blocker = ? OR blocked = ?", (user, user))
            db.execute("DELETE FROM receipts WHERE user = ?", (user,))
            db.execute("DELETE FROM members WHERE user = ? AND room IN (SELECT room FROM group_owners)", (user,))
            db.execute(
                """UPDATE group_owners AS g SET owner = (SELECT MIN(user) FROM members WHERE room = g.room)
                   WHERE owner = ?""", (user,),
            )
        with self.changed:
            self.closed_users.add(user)
            for key in list(self.typing_users):
                if key[1] == user:
                    del self.typing_users[key]
            self.notify()


class CampusServer(ThreadingHTTPServer):
    # Winsock's SO_REUSEADDR can allow a second listener on an already active address.
    allow_reuse_address = os.name != "nt"
    request_queue_size = HTTP_CONNECTION_SLOTS

    def __init__(self, address, chat, subnet=None):
        self.chat, self.subnet = chat, subnet
        self.retired = False
        self.capacity = threading.BoundedSemaphore(HTTP_CONNECTION_SLOTS)
        super().__init__(address, Handler)
        self.authority = f"{self.server_address[0]}:{self.server_address[1]}"
        self.origin = f"http://{self.authority}"

    def verify_request(self, request, client):
        request.settimeout(10)
        if self.subnet is None:
            return client[0] == "127.0.0.1"
        request.setsockopt(socket.IPPROTO_IP, socket.IP_TTL, 1)
        ip = ipaddress.IPv4Address(client[0])
        return ip in self.subnet and ip not in (self.subnet.network_address, self.subnet.broadcast_address)

    def process_request(self, request, client_address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except RuntimeError:
            self.capacity.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.capacity.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def headers_for(self, status, content_type, length=None, cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                         "form-action 'self'; img-src 'self' blob:;")

    def respond(self, data, status=200, content_type="application/json; charset=utf-8", *,
                cookie=None, filename=None, retry_after=None, cache="no-store"):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        self.headers_for(status, content_type, len(body), cache)
        if cookie is not None:
            age = 2592000 if cookie else 0
            self.send_header("Set-Cookie", f"{COOKIE}={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}")
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        if filename:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename, safe='')}")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self, limit=32_768):
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            raise ApiError(415, "Send a JSON request.")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= limit:
            raise ApiError(413, "Request too large or empty.")
        deadline = time.monotonic() + 15
        buffer = bytearray()
        while len(buffer) < length:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            self.connection.settimeout(remaining)
            part = self.rfile.read1(min(length - len(buffer), 65_536))
            if not part:
                raise ValueError("Incomplete request.")
            buffer.extend(part)
        body = json.loads(buffer)
        if not isinstance(body, dict):
            raise ValueError("Expected a JSON object.")
        return body

    def events(self, user):
        chat = self.server.chat
        if self.server.retired:
            raise ApiError(503, "The Wi-Fi address changed. Open a fresh link from the host.")
        with chat.changed:
            if user in chat.closed_users:
                raise ApiError(401, "This account has been deleted.")
            if chat.active[user] >= MAX_TABS_PER_USER:
                raise ApiError(429, f"Close one of your {MAX_TABS_PER_USER} live chat tabs to open another.")
            if sum(chat.active.values()) >= MAX_LIVE_TABS:
                raise ApiError(429, f"All {MAX_LIVE_TABS} live chat slots are in use. Try again shortly.")
            chat.active[user] += 1
            chat.notify()
        try:
            self.headers_for(200, "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            version = -1
            while True:
                with chat.changed:
                    now = time.monotonic()
                    next_expiry = min(chat.typing_users.values(), default=now + 8)
                    chat.changed.wait_for(lambda: chat.revision != version or chat.stopping or self.server.retired,
                                          timeout=max(0, min(8, next_expiry - now)))
                    chat.expire_typing(time.monotonic())
                    if chat.stopping or self.server.retired or user in chat.closed_users:
                        break
                    event = chat.revision != version
                    version = chat.revision
                self.wfile.write(b"event: change\ndata: {}\n\n" if event else b": heartbeat\n\n")
                self.wfile.flush()
        finally:
            with chat.changed:
                chat.active[user] -= 1
                if not chat.active[user]:
                    del chat.active[user]
                chat.notify()

    def dispatch(self, post):
        authority = self.headers.get("Host", "").lower()
        local_alias = self.server.subnet is None and authority == f"localhost:{self.server.server_address[1]}"
        if authority != self.server.authority and not local_alias:
            raise ApiError(403, "Use the address shared by the host.")
        if post and self.headers.get("Origin") != f"http://{authority}":
            raise ApiError(403, "Open Campus Chat directly in your browser.")
        path = urlsplit(self.path)
        route = path.path
        if not post and route in FILES:
            filename, mime = FILES[route]
            self.respond((PUBLIC / filename).read_bytes(), content_type=mime)
            return
        chat = self.server.chat
        if post and route == "/api/join" and self.server.subnet is not None:
            chat.check_join_limit(self.client_address[0])
            form = self.read_json()
            token = chat.join(form.get("name"), form.get("invite"))
            self.respond({"ok": True}, status=201, cookie=token)
            return
        migrated_cookie = None
        if self.server.subnet is None:
            user = HOST
        else:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            browser_cookie = cookies.get(COOKIE) or cookies.get(LEGACY_COOKIE)
            user = chat.guest(browser_cookie.value) if browser_cookie else None
            if user is not None and COOKIE not in cookies:
                migrated_cookie = browser_cookie.value
        if user is None:
            raise ApiError(401, "Join with the link shared by the host.")
        if not post and route == "/api/state":
            self.respond(chat.state(user), cookie=migrated_cookie)
        elif route in ("/api/invite", "/api/invite-qr"):
            if user != HOST:
                raise ApiError(403, "Only the host can manage invites.")
            if post and route == "/api/invite":
                self.respond(chat.new_invite())
            elif not post and route == "/api/invite-qr":
                self.respond(chat.qr(), content_type="image/png")
            else:
                raise ApiError(404, "This invite is unavailable.")
        elif not post and route == "/api/events":
            self.events(user)
        elif not post and route == "/api/messages":
            query = parse_qs(path.query, max_num_fields=4)
            room = positive_id(int(query.get("room", ["0"])[0]))
            before = positive_id(int(query.get("before", [str(2**63 - 1)])[0]))
            self.respond(chat.messages(user, room, before))
        elif not post and route == "/api/group":
            query = parse_qs(path.query, max_num_fields=2)
            room = positive_id(int(query.get("room", ["0"])[0]))
            self.respond(chat.group_members(user, room))
        elif not post and route.startswith("/api/profile-photo/"):
            peer = positive_id(int(route.rsplit("/", 1)[1]))
            version = parse_qs(path.query, max_num_fields=2).get("v", [None])[0]
            photo = chat.profile_photo(user, peer)
            if version is not None and version != photo["version"]:
                raise ApiError(404, "Profile photo has changed.")
            self.respond(photo["image"], content_type="image/jpeg",
                         cache="private, max-age=600, immutable" if version else "no-store")
        elif not post and route.startswith("/api/file/"):
            row = chat.file(user, positive_id(int(route.rsplit("/", 1)[1])))
            self.respond(row["attachment"], content_type="application/octet-stream", filename=row["filename"])
        elif post and route == "/api/rooms":
            self.respond({"id": chat.new_room(user, self.read_json())}, status=201)
        elif post and route == "/api/messages":
            self.respond({"id": chat.send(user, self.read_json(POST_LIMIT))}, status=201)
        elif post and route in ("/api/messages/edit", "/api/messages/delete"):
            chat.change_message(user, self.read_json(), delete=route.endswith("/delete"))
            self.respond({"ok": True})
        elif post and route == "/api/typing":
            chat.typing(user, self.read_json())
            self.respond({"ok": True})
        elif post and route == "/api/group/members":
            chat.change_members(user, self.read_json())
            self.respond({"ok": True})
        elif post and route == "/api/announcement-pin":
            chat.pin_announcement(user, self.read_json()["message"])
            self.respond({"ok": True})
        elif post and route == "/api/receipts":
            chat.receipts(user, self.read_json())
            self.respond({"ok": True})
        elif post and route == "/api/profile":
            chat.profile(user, self.read_json(PROFILE_POST_LIMIT))
            self.respond({"ok": True})
        elif post and route == "/api/block":
            data = self.read_json()
            chat.set_block(user, positive_id(data["peer"]), data["blocked"])
            self.respond({"ok": True})
        elif post and route == "/api/account/delete":
            chat.delete_account(user, self.read_json().get("confirmation"))
            self.respond({"ok": True}, cookie="")
        else:
            raise ApiError(404, "Page not found.")

    def handle_api(self, post=False):
        try:
            self.dispatch(post)
        except ApiError as error:
            self.respond({"error": str(error)}, error.status, retry_after=error.retry_after)
        except sqlite3.IntegrityError:
            self.respond({"error": "That name is already in use. Choose another."}, 409)
        except sqlite3.Error:
            self.respond({"error": "Campus Chat is busy. Try again."}, 503)
        except (CookieError, KeyError, TypeError, ValueError, RecursionError):
            self.respond({"error": "Check the details you entered or choose a supported file."}, 400)
        except OSError:
            pass

    def do_GET(self):
        self.handle_api()

    def do_POST(self):
        self.handle_api(post=True)


def open_host(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f"Open this address in your browser: {url}", flush=True)


def open_running_host(port, *, require_local=False):
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
            connection.request("GET", "/")
            response = connection.getresponse()
            if response.status != 200:
                return False
            page = response.read(65_536)
            if b"<title>Campus Chat</title>" not in page or b'id="invite-qr"' not in page:
                return False
            if require_local:
                connection.request("GET", "/api/state")
                response = connection.getresponse()
                if response.status != 200 or not json.loads(response.read()).get("local_only"):
                    return False
    except (OSError, HTTPException, ValueError, AttributeError):
        return False
    url = f"http://127.0.0.1:{port}/"
    print(f"Campus Chat is already running.\nHost: {url}", flush=True)
    open_host(url)
    return True


class WifiShare:
    """Rebind the guest listener when the laptop joins a different Wi-Fi network."""

    def __init__(self, chat, port):
        self.chat = chat
        self.port = port
        self.address = None
        self.listener = None
        self.worker = None
        self.failed_address = None
        self.stopped = threading.Event()
        self.monitor = threading.Thread(target=self.watch, daemon=True)

    def start(self):
        self.refresh(announce=False)
        self.monitor.start()

    def watch(self):
        while not self.stopped.wait(3):
            self.refresh()

    def retire(self):
        if not self.listener:
            return
        with self.chat.changed:
            self.listener.retired = True
            self.chat.notify()
        self.listener.shutdown()
        self.worker.join()
        self.listener.server_close()
        self.listener = self.worker = self.address = None

    def refresh(self, announce=True):
        try:
            adapters = wifi_adapters()
        except OSError:
            adapters = []
        address = adapters[0].address if adapters else None
        if address == self.address:
            return
        if address and self.address and address.ip == self.address.ip:
            self.address = address
            self.listener.subnet = address.network
        else:
            self.retire()
            if address:
                try:
                    self.listener = CampusServer((str(address.ip), self.port), self.chat, address.network)
                except OSError as error:
                    if self.failed_address != address:
                        print(f"Wi-Fi sharing unavailable at {address.ip}: {error}", flush=True)
                    self.failed_address = address
                else:
                    self.failed_address = None
                    self.address = address
                    self.worker = threading.Thread(target=self.listener.serve_forever, daemon=True)
                    self.worker.start()
        origin = self.listener.origin if self.listener else self.chat.local_origin
        if origin != self.chat.guest_origin:
            invite = self.chat.share_at(origin)
            if announce:
                label = "Wi-Fi guest link" if self.listener else "Localhost guest link"
                print(f"{label} (10 minutes): {invite['link']}", flush=True)

    def close(self):
        self.stopped.set()
        self.monitor.join()
        self.retire()


def main():
    parser = argparse.ArgumentParser(description="Campus Chat over TCP on a local Wi-Fi network")
    parser.add_argument("--port", type=int, default=PORT, help="TCP port (default: 8787)")
    parser.add_argument("--open", action="store_true", help="Open the host chat in the default browser")
    parser.add_argument("--local", action="store_true", help="Run both host and guest on this laptop only")
    parser.add_argument("--data-dir", type=Path,
                        default=Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CampusChatTCP",
                        help="Folder for the chat database")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Port must be between 0 and 65535.")
    if args.open and args.port and open_running_host(args.port, require_local=args.local):
        return
    try:
        with ExitStack() as stack:
            chat = Chat(args.data_dir / "chat.sqlite3")
            host = stack.enter_context(CampusServer(("127.0.0.1", args.port), chat))
            port = host.server_address[1]
            local = stack.enter_context(CampusServer((LOCAL_GUEST_IP, port), chat, LOOPBACK_SUBNET))
            chat.local_origin = local.origin
            chat.share_at(local.origin)
            local_thread = threading.Thread(target=local.serve_forever, daemon=True)
            local_thread.start()
            if not args.local:
                network = WifiShare(chat, port)
                network.start()
                stack.callback(network.close)
            with chat.changed:
                invite = chat.invite
                local_only = chat.local_only
            print(f"Same-laptop guest link (10 minutes): {invite['local_link']}", flush=True)
            if not local_only:
                print(f"Wi-Fi guest link (10 minutes): {invite['link']}", flush=True)
            print(f"Host: {host.origin}/\nKeep this window open. Press Ctrl+C to stop.", flush=True)
            if args.open:
                threading.Thread(target=open_host, args=(host.origin + "/",), daemon=True).start()
            try:
                host.serve_forever()
            except KeyboardInterrupt:
                print("\nCampus Chat stopped.", flush=True)
            finally:
                with chat.changed:
                    chat.stopping = True
                    chat.notify()
                local.shutdown()
                local_thread.join()
    except (OSError, sqlite3.Error) as error:
        if (args.open and args.port and isinstance(error, OSError)
                and open_running_host(args.port, require_local=args.local)):
            return
        parser.exit(1, f"Could not start Campus Chat: {error}\n")


if __name__ == "__main__":
    main()
