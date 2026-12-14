# Campus Chat

Campus Chat is a browser-based Computer Networking project. A Python server on a Windows laptop lets participants send and receive messages on the same Wi-Fi network or mobile hotspot. The app also runs on localhost for demonstrations without Wi-Fi.

## Run on Windows

1. Install Python 3.11 or later if it is missing.
2. Double-click **Start Campus Chat.cmd**. Leave the server window open during the chat.
3. Open the host page at `http://127.0.0.1:8787/` and choose **Invite & QR**.
4. Use **Copy link** or the QR code to join from a phone on the same network. For a second browser on the host laptop, use **Copy localhost link** when available. In localhost-only mode, **Copy link** provides the local invite.

See the [Bangla demonstration guide](DEMO_BANGLA.md) for the full walkthrough.

## How messages travel

The sender's browser submits an HTTP POST request over TCP. The server checks access and saves the message in SQLite. The receiver's browser gets an update via Server-Sent Events and fetches the conversation with HTTP GET. The default TCP port is `8787`.

The app supports direct messages, groups, host-only announcements, pinned posts, message receipts, replies, editing, deletion, typing indicators, and image or PDF attachments. Guests join through a ten-minute invite. Use a trusted local network because HTTP traffic is unencrypted.
