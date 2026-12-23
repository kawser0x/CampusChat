# CampusChat

[Interactive simulation](https://portfolio-k-five.vercel.app/projects/campuschat) · [বাংলা ডেমো গাইড](DEMO_BANGLA.md) · [Server](server.py) · [Browser client](static/app.js)

One laptop hosts a chat room for classmates on the same Wi-Fi network or mobile hotspot. Guests join from a browser with a ten-minute invitation link or QR code. The linked simulation uses sample messages. Run the server below to exchange messages between devices.

[![Checks](https://github.com/kawser0x/CampusChat/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/kawser0x/CampusChat/actions/workflows/checks.yml)

## Try it in two browser windows

On Windows with Python 3.11 or newer, run the following command from the repository root. The QR encoder is included under [vendor](vendor/).

```sh
python server.py --local --open
```

1. On the host page at [127.0.0.1:8787](http://127.0.0.1:8787/), choose **Invite & QR**.
2. Copy the local invite into a second browser and join with a display name.
3. Send a message in **General**. Refresh the other window and check that the message is still there.

For a phone demo, double-click **Start Campus Chat.cmd** on the laptop, leave the terminal running and scan the host's QR code from a phone on the same network. Use a trusted network and sample data. Traffic travels over unencrypted HTTP. The server uses TCP port 8787 and stores its SQLite file under `%LOCALAPPDATA%\CampusChatTCP` by default. Use `--data-dir` to choose another directory.

## How a message reaches another device

I built the Python server and JavaScript client. The server keeps the conversation in SQLite, while Server-Sent Events tell browsers when to fetch changes. That lets a browser reload the conversation after a connection drops.

```mermaid
sequenceDiagram
  participant A as Sender
  participant S as Python host
  participant DB as SQLite
  participant B as Recipient
  A->>S: POST message and request ID
  S->>DB: Check for a previous send and save
  S-->>B: Notify via Server-Sent Events
  B->>S: GET conversation
  S-->>B: Return saved messages
```

**Retrying a send.** Two classmates may deliberately send the same text twice. Comparing message bodies would lose the second message. The server checks the sender and request ID instead. Replaying the same ID in the same room returns the saved message ID, even after a restart.

The app also supports direct messages, groups, replies, attachments, typing indicators, receipts and host announcements.

## Run the checks

The [HTTP tests](tests/test_http.py) run two loopback servers with the same temporary SQLite database. A guest joins with an invitation, sends a message twice and reads the host’s reply. A second test checks invitation replacement. The [storage tests](tests/test_chat.py) also cover retries after restart. Run from the repository root with Python 3.11 or later.

```sh
python -m unittest discover -s tests -v
```
