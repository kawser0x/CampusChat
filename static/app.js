"use strict";

const $ = (id) => document.getElementById(id);
const app = $("app");
const editor = $("message");
const thread = $("thread");
const inviteCode = new URLSearchParams(location.hash.slice(1)).get("join");
const timeFormat = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const dateFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric" });
const data = {
  people: [], rooms: [], pending: [], messages: [], room: null, earlier: false, pinned: null,
  drafts: new Map(), file: null, reply: null, typing: [], editRevision: 0, snapshot: "", live: false,
};
let stream;
let syncTimer;
let syncing = false;
let resync = false;
let notifying = false;
let toastTimer;
let sending = false;
let retry;
let inviteImage = "";
let joinRetryAt = 0;
let typingRoom = null;
let lastTyping = 0;
let typingTimer;
let profilePhoto;
let photoPreview;
let photoChange = 0;
let editing;
let memberSelection;

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

async function api(path, body) {
  const options = { cache: "no-store" };
  if (body !== undefined) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error || "Campus Chat could not complete the request.");
    error.status = response.status;
    error.retryAfter = Number(response.headers.get("Retry-After")) || 0;
    throw error;
  }
  return result;
}

function person(id) {
  return data.people.find((item) => item.id === id);
}

function currentRoom() {
  return data.rooms.find((item) => item.id === data.room);
}

function initials(name) {
  return name.trim().split(/\s+/).slice(0, 2).map((part) => Array.from(part)[0]).join("").toUpperCase();
}

function avatar(element, name, kind, id = 0, online = false) {
  element.className = `avatar ${kind}`;
  if (kind === "direct") {
    element.classList.add(`color-${id % 4}`);
    if (online) element.classList.add("online");
  }
  element.textContent = kind === "announcement" ? "!" : kind === "group" ? "#" : initials(name);
  const version = kind === "direct" ? person(id)?.photo : null;
  if (version) avatarImage(element, `/api/profile-photo/${id}?v=${encodeURIComponent(version)}`);
}

function avatarImage(element, url) {
  const image = node("img");
  image.alt = "";
  image.src = url;
  image.addEventListener("error", () => image.remove(), { once: true });
  element.append(image);
}

function roomName(room) {
  return room.kind === "direct" ? (room.peer_closed ? "Deleted user" : person(room.peer)?.name || "Direct chat") : room.title;
}

function roomDescription(room) {
  if (room.kind === "announcement") return "Host announcements";
  if (room.kind === "direct") return person(room.peer)?.online ? "Online" : "Direct chat";
  return `${room.members} ${room.members === 1 ? "member" : "members"}`;
}

function feedback(text, readOnly = false) {
  $("chat-note").textContent = text;
  $("chat-note").hidden = !text;
  $("chat-note").classList.toggle("read-only", readOnly);
}

function toast(text) {
  clearTimeout(toastTimer);
  $("toast").textContent = text;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 3200);
}

function connection(online) {
  data.live = online;
  const label = data.local_only || location.hostname === "127.0.0.2"
    ? "Connected on localhost" : "Connected on Wi-Fi";
  $("connection").textContent = online ? label : "Reconnecting…";
  $("connection-dot").classList.toggle("live", online);
}

function navItem({ name, detail, kind, id, online, unread, time, current, action }) {
  const button = node("button", `nav-item${current ? " selected" : ""}`);
  button.type = "button";
  if (current) button.setAttribute("aria-current", "true");
  const badge = node("span");
  badge.setAttribute("aria-hidden", "true");
  avatar(badge, name, kind, id, online);
  const copy = node("span", "nav-copy");
  copy.append(node("strong", "", name), node("small", "", detail));
  button.append(badge, copy);
  if (time || unread) {
    const aside = node("span", "nav-aside");
    if (time) aside.append(node("span", "", timeFormat.format(time)));
    if (unread) aside.append(node("span", "pill", String(unread)));
    button.append(aside);
  }
  button.addEventListener("click", action);
  return button;
}

function renderList() {
  const filter = $("search").value.trim().toLocaleLowerCase();
  const matches = (name) => name.toLocaleLowerCase().includes(filter);
  const roomList = document.createDocumentFragment();
  const peopleList = document.createDocumentFragment();
  for (const room of data.rooms) {
    const name = roomName(room);
    if (!matches(name) && !matches(room.preview)) continue;
    roomList.append(navItem({
      name, detail: room.preview || roomDescription(room), kind: room.kind, id: room.peer,
      online: person(room.peer)?.online, unread: room.unread, time: room.sent_at,
      current: room.id === data.room, action: () => openRoom(room.id),
    }));
  }
  const others = data.people.filter((item) => item.id !== data.user);
  for (const peer of others) {
    if (!matches(peer.name)) continue;
    peopleList.append(navItem({
      name: peer.name, detail: peer.host ? "Host" : peer.online ? "Online" : "Offline",
      kind: "direct", id: peer.id, online: peer.online,
      action: () => void directChat(peer.id),
    }));
  }
  if (!roomList.childNodes.length) roomList.append(node("p", "side-note", "No matching chats."));
  if (!peopleList.childNodes.length) {
    peopleList.append(node("p", "side-note", filter ? "No matching people." : "People appear here when they join."));
  }
  $("rooms").replaceChildren(roomList);
  $("people").replaceChildren(peopleList);
  $("online-count").textContent = `${others.filter((peer) => peer.online).length} online`;
  $("new-group").disabled = !others.length;
}

function renderHeader() {
  const room = currentRoom();
  if (!room) return;
  const name = roomName(room);
  $("room-title").textContent = name;
  $("room-detail").textContent = roomDescription(room);
  avatar($("room-avatar"), name, room.kind, room.peer);
  const readOnly = room.can_send === false;
  $("composer").hidden = readOnly;
  const settings = $("chat-settings");
  const direct = room.kind === "direct" && !room.peer_closed;
  const privateGroup = room.kind === "group" && !room.public;
  settings.hidden = !direct && !privateGroup;
  settings.textContent = direct ? (room.blocked_by_me ? "Unblock" : "Block") : "Members";
  if (readOnly) {
    const text = room.kind === "announcement" ? "Only the host can post announcements."
      : room.blocked_by_me ? "You blocked this person." : "Direct messaging is unavailable for this chat.";
    feedback(text, true);
  } else if ($("chat-note").classList.contains("read-only")) {
    feedback("");
  }
}

function renderPin() {
  $("pin-banner").hidden = !data.pinned;
  $("pin-text").textContent = data.pinned?.body || data.pinned?.filename || "";
  $("clear-pin").hidden = data.user !== 1;
}

async function setPin(message) {
  try {
    await api("/api/announcement-pin", { message });
    if (data.room === 2) await loadMessages(data.room);
  } catch (error) {
    feedback(error.message);
  }
}

function messageBubble(item) {
  const own = item.sender === data.user;
  const row = node("article", `message-row${own ? " own" : ""}`);
  row.dataset.id = item.id;
  if (!own) {
    const badge = node("span");
    avatar(badge, item.name, "direct", item.sender);
    badge.setAttribute("aria-hidden", "true");
    row.append(badge);
  }
  const bubble = node("div", "bubble");
  if (!own) bubble.append(node("p", "sender", item.name));
  if (item.deleted) {
    bubble.append(node("p", "body deleted-message", "Message deleted"));
    row.append(bubble);
    return row;
  }
  if (item.reply_to) {
    const quote = node("blockquote", "quote");
    quote.append(node("strong", "", item.reply_name), node("p", "", item.reply_preview || "Message"));
    bubble.append(quote);
  }
  if (item.body) bubble.append(node("p", "body", item.body));
  if (item.filename) {
    const link = node("a", "file-card");
    link.href = `/api/file/${item.id}`;
    link.download = item.filename;
    const label = node("span", "", item.filename);
    label.append(node("small", "", `${(item.size / 1024).toFixed(1)} KB · Save file`));
    link.append(node("span", "file-icon", item.filename.toLowerCase().endsWith(".pdf") ? "PDF" : "IMG"), label);
    bubble.append(link);
  }
  const meta = node("p", "message-meta", timeFormat.format(item.sent_at));
  if (item.edited) meta.append(node("span", "", " · Edited"));
  if (own) {
    const receipt = item.targets > 1 && item.delivered
      ? `Delivered ${item.delivered}/${item.targets} · Seen ${item.seen}/${item.targets}`
      : item.seen ? "Seen" : item.delivered ? "Delivered" : "Sent";
    meta.append(node("span", item.seen ? "seen" : "", ` · ${receipt}`));
  }
  const actions = node("div", "message-actions");
  const addAction = (label, action) => {
    const button = node("button", "pin-action", label);
    button.type = "button";
    button.addEventListener("click", action);
    actions.append(button);
    return button;
  };
  if (currentRoom()?.can_send !== false) {
    addAction("Reply", () => {
      data.reply = item;
      replyChip();
      editor.focus();
    });
    if (own) addAction("Edit", () => openMessageEdit(item));
  }
  if (own) addAction("Delete", () => void deleteMessage(item));
  if (data.user === 1 && data.room === 2) {
    const pinned = data.pinned?.id === item.id;
    const button = addAction(pinned ? "Unpin" : "Pin", () => void setPin(pinned ? null : item.id));
    button.setAttribute("aria-label", pinned ? "Unpin announcement" : "Pin announcement");
  }
  bubble.append(meta);
  if (actions.childElementCount) bubble.append(actions);
  row.append(bubble);
  return row;
}

function renderMessages(forceBottom = false) {
  const photos = data.messages.map((item) => person(item.sender)?.photo);
  const snapshot = JSON.stringify([data.room, data.messages, data.earlier, data.pinned, currentRoom()?.can_send, photos]);
  if (snapshot === data.snapshot && !forceBottom) return;
  const bottom = !data.snapshot || forceBottom || thread.scrollHeight - thread.scrollTop - thread.clientHeight < 80;
  data.snapshot = snapshot;
  renderPin();
  const fragment = document.createDocumentFragment();
  let day = "";
  for (const item of data.messages) {
    const date = dateFormat.format(item.sent_at);
    if (date !== day) {
      fragment.append(node("p", "date", date));
      day = date;
    }
    fragment.append(messageBubble(item));
  }
  if (!data.messages.length) {
    const box = node("div", "empty");
    const image = node("img");
    image.src = "/logo.png";
    image.alt = "";
    image.width = image.height = 60;
    box.append(image, node("h3", "", "No messages yet"));
    box.append(node("p", "", $("composer").hidden ? "New announcements will appear here." : "Send the first message."));
    fragment.append(box);
  }
  $("earlier").hidden = !data.earlier;
  $("messages").replaceChildren(fragment);
  if (bottom) thread.scrollTop = thread.scrollHeight;
}

function renderTyping() {
  const names = data.typing.map((id) => person(id)?.name).filter(Boolean);
  $("typing-note").hidden = names.length === 0 || $("composer").hidden;
  $("typing-note").textContent = names.length > 2 ? `${names[0]}, ${names[1]} and others are typing…`
    : names.length === 1 ? `${names[0]} is typing…` : `${names.join(" and ")} are typing…`;
}

async function receipts() {
  if (notifying || app.hidden) return;
  const delivered = data.pending.slice(0, 120);
  const seen = [];
  if (document.visibilityState === "visible" && app.dataset.screen === "chat") {
    const area = thread.getBoundingClientRect();
    const unread = new Set(data.messages.filter((item) => item.my_receipt !== null && item.my_receipt < 2).map((item) => item.id));
    for (const row of $("messages").querySelectorAll(".message-row[data-id]")) {
      const id = Number(row.dataset.id);
      const bounds = row.getBoundingClientRect();
      if (unread.has(id) && bounds.bottom > area.top && bounds.top < area.bottom) seen.push(id);
    }
  }
  if (!delivered.length && !seen.length) return;
  notifying = true;
  try {
    await api("/api/receipts", { delivered, seen: seen.slice(0, 120) });
  } catch {
    // EventSource recovery or the next state refresh retries receipts.
  } finally {
    notifying = false;
  }
}

async function loadMessages(room, forceBottom = false, before = null) {
  const path = `/api/messages?room=${room}`;
  const result = await api(before ? `${path}&before=${before}` : path);
  if (data.room !== room) return;
  const fetched = [...result.messages];
  const lastKnown = before ? null : data.messages.at(-1)?.id;
  const firstKnown = data.messages[0]?.id;
  const editsChanged = !before && result.edit_revision !== data.editRevision;
  const refreshFrom = editsChanged && firstKnown ? firstKnown : (lastKnown ? lastKnown + 1 : null);
  let page = result;
  // A busy room can receive more than one page of messages between refreshes.
  while (refreshFrom && page.older && page.messages[0].id > refreshFrom) {
    page = await api(`${path}&before=${page.messages[0].id}`);
    if (data.room !== room) return;
    fetched.push(...page.messages.filter((item) => item.id >= refreshFrom));
  }
  const hadEarlier = data.messages[0]?.id < result.messages[0]?.id;
  const items = new Map([...data.messages, ...fetched].map((item) => [item.id, item]));
  data.messages = [...items.values()].sort((left, right) => left.id - right.id);
  data.pinned = result.pinned;
  data.typing = result.typing || [];
  if (!before) data.editRevision = result.edit_revision;
  if (before || !hadEarlier) data.earlier = result.older;
  renderMessages(forceBottom);
  renderTyping();
  void receipts();
}

function fileChip() {
  $("file-chip").hidden = !data.file;
  $("file-name").textContent = data.file?.name || "";
}

function replyChip() {
  $("reply-chip").hidden = !data.reply;
  $("reply-name").textContent = data.reply ? `Replying to ${data.reply.name}` : "";
  $("reply-preview").textContent = data.reply?.body || data.reply?.filename || "";
}

function openRoom(id) {
  if (data.room !== id) {
    stopTyping();
    if (data.room) data.drafts.set(data.room, { text: editor.value, file: data.file, reply: data.reply });
    data.room = id;
    const draft = data.drafts.get(id);
    editor.value = draft?.text || "";
    data.file = draft?.file || null;
    data.reply = draft?.reply || null;
    $("file").value = "";
    data.messages = [];
    data.earlier = false;
    data.pinned = null;
    data.typing = [];
    data.editRevision = 0;
    data.snapshot = "";
    retry = null;
    feedback("");
    fileChip();
    replyChip();
  }
  app.dataset.screen = "chat";
  renderList();
  renderHeader();
  renderMessages();
  renderTyping();
  void loadMessages(id, true).catch((error) => { if (data.room === id) feedback(error.message); });
}

function queueSync() {
  if (syncTimer) return;
  syncTimer = setTimeout(() => {
    syncTimer = undefined;
    void sync();
  }, 70);
}

async function sync() {
  if (syncing) {
    resync = true;
    return;
  }
  syncing = true;
  try {
    Object.assign(data, await api("/api/state"));
    $("loading").hidden = $("join").hidden = true;
    const me = person(data.user);
    $("profile-name").textContent = me.name;
    $("profile-role").textContent = me.host ? "Host" : "Member";
    avatar($("profile-avatar"), me.name, "direct", me.id);
    if ($("profile-dialog").open) renderBlocked();
    $("share").hidden = !data.invite;
    if ($("share-dialog").open) renderInvite();
    app.hidden = false;
    if (!currentRoom()) openRoom(data.rooms[0].id);
    else {
      renderList();
      renderHeader();
      await loadMessages(data.room);
    }
    if (!stream) {
      stream = new EventSource("/api/events");
      stream.onopen = () => connection(true);
      stream.onerror = () => {
        connection(false);
        if (stream?.readyState === EventSource.CLOSED) stream = undefined;
      };
      stream.addEventListener("change", queueSync);
    }
  } catch (error) {
    if (error.status === 401) {
      stream?.close();
      stream = undefined;
      stopTyping();
      data.drafts.clear();
      data.room = null;
      for (const dialog of document.querySelectorAll("dialog[open]")) dialog.close();
      $("loading").hidden = app.hidden = true;
      $("join").hidden = false;
      if (!inviteCode) {
        $("join-error").textContent = "Open the full invite link shared by the host.";
        $("join-form").querySelector("button").disabled = true;
      }
    } else {
      connection(false);
      if (app.hidden) $("loading").textContent = "Waiting for the Campus Chat server…";
    }
  } finally {
    syncing = false;
    if (resync) {
      resync = false;
      queueSync();
    }
  }
}

async function directChat(peer) {
  try {
    const room = await api("/api/rooms", { kind: "direct", peer });
    Object.assign(data, await api("/api/state"));
    openRoom(room.id);
  } catch (error) {
    toast(error.message);
  }
}

function readFile(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({ name: file.name, data: String(reader.result).split(",", 2)[1] });
    reader.onerror = () => reject(new Error("Could not open that file."));
    reader.readAsDataURL(file);
  });
}

function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function stopTyping() {
  clearTimeout(typingTimer);
  if (typingRoom === null) return;
  const room = typingRoom;
  typingRoom = null;
  void api("/api/typing", { room, active: false }).catch(() => {});
}

function openMessageEdit(item) {
  editing = { id: item.id, room: data.room };
  $("message-edit-input").value = item.body;
  $("message-edit-error").textContent = "";
  $("message-edit-dialog").showModal();
  $("message-edit-input").focus();
}

async function deleteMessage(item) {
  if (!confirm("Delete this message?")) return;
  const room = data.room;
  try {
    await api("/api/messages/delete", { message: item.id });
    if (data.room === room) await loadMessages(room);
  } catch (error) {
    feedback(error.message);
  }
}

$("message-edit-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const target = editing;
  try {
    await api("/api/messages/edit", { message: target.id, body: $("message-edit-input").value });
    $("message-edit-dialog").close();
    if (data.room === target.room) await loadMessages(target.room);
  } catch (error) {
    $("message-edit-error").textContent = error.message;
  }
});

$("cancel-reply").addEventListener("click", () => {
  data.reply = null;
  replyChip();
});

$("join-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("join-form").querySelector("button");
  submit.disabled = true;
  $("join-error").textContent = "";
  try {
    await api("/api/join", { name: $("join-name").value, invite: inviteCode });
    history.replaceState(null, "", location.pathname);
    await sync();
  } catch (error) {
    $("join-error").textContent = error.status ? error.message : "Check that the host app is running.";
    if (error.status === 429 && error.retryAfter) {
      joinRetryAt = Date.now() + error.retryAfter * 1000;
      setTimeout(() => {
        if (Date.now() >= joinRetryAt) {
          submit.disabled = false;
          $("join-error").textContent = "You can try joining again.";
        }
      }, error.retryAfter * 1000 + 100);
    }
  } finally {
    submit.disabled = Date.now() < joinRetryAt;
  }
});

$("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (sending) return;
  const room = data.room;
  const body = editor.value.trim();
  const file = data.file;
  const reply = data.reply?.id;
  if (!body && !file) return;
  feedback("");
  stopTyping();
  sending = true;
  $("send").disabled = true;
  try {
    if (!retry || retry.room !== room || retry.body !== body || retry.file !== file || retry.reply !== reply) {
      const payload = { room, body, request_id: requestId() };
      if (file) payload.file = await readFile(file);
      if (reply) payload.reply_to = reply;
      retry = { room, body, file, reply, payload };
    }
    await api("/api/messages", retry.payload);
    retry = null;
    if (data.room === room) {
      if (editor.value.trim() === body) editor.value = "";
      if (data.file === file) {
        data.file = null;
        $("file").value = "";
        fileChip();
      }
      if (data.reply?.id === reply) {
        data.reply = null;
        replyChip();
      }
      await loadMessages(room, true);
    }
    queueSync();
  } catch (error) {
    feedback(error.status ? error.message : "Could not send. Check your Wi-Fi and try again.");
  } finally {
    sending = false;
    $("send").disabled = false;
  }
});

$("file").addEventListener("change", () => {
  const file = $("file").files[0];
  if (!file) return;
  if (file.size > 5 * 1024 * 1024) {
    feedback("Choose a file up to 5 MB.");
    $("file").value = "";
    return;
  }
  feedback("");
  data.file = file;
  fileChip();
});
$("remove-file").addEventListener("click", () => {
  data.file = null;
  $("file").value = "";
  fileChip();
});
editor.addEventListener("input", () => {
  if (!editor.value.trim() || currentRoom()?.can_send === false) {
    stopTyping();
    return;
  }
  const now = Date.now();
  if (typingRoom !== data.room || now - lastTyping >= 2000) {
    typingRoom = data.room;
    lastTyping = now;
    void api("/api/typing", { room: typingRoom, active: true }).catch(() => {});
  }
  clearTimeout(typingTimer);
  typingTimer = setTimeout(stopTyping, 2400);
});
editor.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !matchMedia("(pointer: coarse)").matches) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});

$("new-group").addEventListener("click", () => {
  $("group-form").reset();
  $("group-error").textContent = "";
  const maxGuests = (data.group_member_limit ?? 24) - 1;
  $("group-members-label").textContent = `Members · Choose up to ${maxGuests} other people`;
  $("group-people").replaceChildren(...data.people.filter((peer) => peer.id !== data.user).map((peer) => {
    const label = node("label", "member");
    const input = node("input");
    input.type = "checkbox";
    input.name = "member";
    input.value = peer.id;
    label.append(input, node("span", "", peer.name));
    return label;
  }));
  $("group-dialog").showModal();
  $("group-name").focus();
});

$("group-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const members = new FormData(event.target).getAll("member").map(Number);
  const maxGuests = (data.group_member_limit ?? 24) - 1;
  if (!members.length || members.length > maxGuests) {
    $("group-error").textContent = `Choose between 1 and ${maxGuests} other people.`;
    return;
  }
  try {
    const room = await api("/api/rooms", { kind: "group", title: $("group-name").value, members });
    Object.assign(data, await api("/api/state"));
    $("group-dialog").close();
    openRoom(room.id);
  } catch (error) {
    $("group-error").textContent = error.message;
  }
});

async function setBlock(peer, blocked) {
  await api("/api/block", { peer, blocked });
  await sync();
  if ($("profile-dialog").open) renderBlocked();
}

$("chat-settings").addEventListener("click", async () => {
  const room = currentRoom();
  if (!room) return;
  const button = $("chat-settings");
  button.disabled = true;
  try {
    if (room.kind === "direct") {
      stopTyping();
      await setBlock(room.peer, !room.blocked_by_me);
    } else {
      const group = await api(`/api/group?room=${room.id}`);
      if (data.room !== room.id) return;
      const owner = group.owner;
      const canManage = owner === data.user;
      const selected = new Set(group.people.map((member) => member.id));
      memberSelection = { room: room.id, owner, selected };
      $("members-error").textContent = "";
      $("members-help").textContent = canManage
        ? `Choose members for ${group.title}. Maximum ${data.group_member_limit} including you.`
        : group.title;
      const available = canManage
        ? [...new Map([...data.people, ...group.people].map((peer) => [peer.id, peer])).values()]
        : group.people;
      $("members-list").replaceChildren(...available.map((peer) => {
        const label = node(canManage ? "label" : "div", "member");
        if (canManage) {
          const input = node("input");
          input.type = "checkbox";
          input.name = "group-member";
          input.value = peer.id;
          input.checked = selected.has(peer.id);
          input.disabled = peer.id === owner;
          label.append(input);
        }
        label.append(node("span", "", peer.id === owner ? `${peer.name} · Owner` : peer.name));
        return label;
      }));
      $("save-members").hidden = !canManage;
      $("members-dialog").showModal();
    }
  } catch (error) {
    toast(error.message);
  } finally {
    button.disabled = false;
  }
});

$("members-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const selection = memberSelection;
  if (!selection || selection.owner !== data.user) return;
  const selected = new Set([selection.owner, ...new FormData(event.target).getAll("group-member").map(Number)]);
  if (selected.size > data.group_member_limit) {
    $("members-error").textContent = `A group can have up to ${data.group_member_limit} members.`;
    return;
  }
  const add = [...selected].filter((id) => !selection.selected.has(id));
  const remove = [...selection.selected].filter((id) => !selected.has(id));
  try {
    await api("/api/group/members", { room: selection.room, add, remove });
    $("members-dialog").close();
    queueSync();
  } catch (error) {
    $("members-error").textContent = error.message;
  }
});

function renderBlocked() {
  const blocked = (data.blocked || []).map(person).filter(Boolean);
  $("blocked-section").hidden = blocked.length === 0;
  $("blocked-people").replaceChildren(...blocked.map((peer) => {
    const row = node("div", "blocked-person");
    const unblock = node("button", "share", "Unblock");
    unblock.type = "button";
    unblock.addEventListener("click", async () => {
      unblock.disabled = true;
      try {
        await setBlock(peer.id, false);
      } catch (error) {
        $("profile-error").textContent = error.message;
      } finally {
        unblock.disabled = false;
      }
    });
    row.append(node("span", "", peer.name), unblock);
    return row;
  }));
}

function renderProfilePhoto() {
  const preview = $("profile-photo-preview");
  avatar(preview, $("profile-input").value || person(data.user).name, "direct", data.user);
  if (profilePhoto !== undefined) preview.querySelector("img")?.remove();
  if (photoPreview) avatarImage(preview, photoPreview);
  $("remove-photo").disabled = profilePhoto === null || (profilePhoto === undefined && !person(data.user).photo);
}

function releasePhotoPreview() {
  if (photoPreview) URL.revokeObjectURL(photoPreview);
  photoPreview = undefined;
}

async function squarePhoto(file) {
  const supported = /^image\/(jpeg|png|webp)$/.test(file.type)
    || (!file.type && /\.(jpe?g|png|webp)$/i.test(file.name));
  if (!supported || file.size > 10 * 1024 * 1024) {
    throw new Error("Choose a JPEG, PNG, or WebP photo up to 10 MB.");
  }
  const address = URL.createObjectURL(file);
  try {
    const image = new Image();
    image.src = address;
    await image.decode();
    const side = Math.min(image.naturalWidth, image.naturalHeight);
    const canvas = node("canvas");
    canvas.width = canvas.height = 192;
    const context = canvas.getContext("2d");
    context.fillStyle = "#f4f8f4";
    context.fillRect(0, 0, 192, 192);
    context.drawImage(image, (image.naturalWidth - side) / 2, (image.naturalHeight - side) / 2,
      side, side, 0, 0, 192, 192);
    const encoded = canvas.toDataURL("image/jpeg", 0.85).split(",", 2)[1];
    if (!encoded) throw new Error("Could not prepare that photo.");
    return encoded;
  } finally {
    URL.revokeObjectURL(address);
  }
}

$("edit-profile").addEventListener("click", () => {
  $("profile-input").value = person(data.user).name;
  $("profile-photo").value = "";
  $("profile-error").textContent = "";
  $("delete-account").hidden = !data.can_delete_account;
  $("save-profile").disabled = false;
  profilePhoto = undefined;
  renderProfilePhoto();
  renderBlocked();
  $("profile-dialog").showModal();
  $("profile-input").select();
});

$("profile-dialog").addEventListener("close", () => {
  photoChange++;
  releasePhotoPreview();
});

$("profile-photo").addEventListener("change", async () => {
  const file = $("profile-photo").files[0];
  if (!file) return;
  const version = ++photoChange;
  $("profile-error").textContent = "";
  $("save-profile").disabled = true;
  try {
    const encoded = await squarePhoto(file);
    if (version !== photoChange) return;
    profilePhoto = encoded;
    releasePhotoPreview();
    photoPreview = URL.createObjectURL(file);
    renderProfilePhoto();
  } catch (error) {
    if (version === photoChange) {
      $("profile-error").textContent = error.message || "Could not open this photo.";
      $("profile-photo").value = "";
    }
  } finally {
    if (version === photoChange) $("save-profile").disabled = false;
  }
});

$("remove-photo").addEventListener("click", () => {
  photoChange++;
  profilePhoto = null;
  releasePhotoPreview();
  $("profile-photo").value = "";
  $("save-profile").disabled = false;
  renderProfilePhoto();
});

$("profile-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if ($("save-profile").disabled) return;
  $("save-profile").disabled = true;
  try {
    const payload = { name: $("profile-input").value };
    if (profilePhoto !== undefined) payload.photo = profilePhoto;
    await api("/api/profile", payload);
    $("profile-dialog").close();
    queueSync();
  } catch (error) {
    $("profile-error").textContent = error.message;
  } finally {
    $("save-profile").disabled = false;
  }
});

$("delete-account").addEventListener("click", () => {
  $("profile-dialog").close();
  $("account-confirmation").value = "";
  $("account-error").textContent = "";
  $("account-dialog").showModal();
});

$("account-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("[type=submit]");
  button.disabled = true;
  try {
    await api("/api/account/delete", { confirmation: $("account-confirmation").value.trim() });
    stream?.close();
    location.replace(location.pathname);
  } catch (error) {
    $("account-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

function renderInvite() {
  const remaining = Math.max(0, Math.ceil(((data.invite?.expires_at || 0) - Date.now()) / 1000));
  const expire = $("invite-time");
  const active = Boolean(data.invite && remaining);
  const image = $("invite-qr");
  const link = $("share-link");
  $("invite-help").textContent = data.local_only ? "Open this link in another tab on this laptop."
    : "Scan on a phone connected to the same Wi-Fi.";
  image.hidden = !active || data.local_only;
  $("copy-invite").disabled = !active;
  const address = active ? data.invite.link : "";
  if (link.value !== address) link.value = address;
  const localLink = active ? data.invite.local_link || "" : "";
  $("local-invite").hidden = !localLink || data.local_only;
  const localField = $("local-share-link");
  if (localField.value !== localLink) localField.value = localLink;
  if (active) {
    const seconds = String(remaining % 60).padStart(2, "0");
    expire.textContent = `Expires in ${Math.floor(remaining / 60)}:${seconds}`;
    const source = `/api/invite-qr?expires=${data.invite.expires_at}&host=${encodeURIComponent(new URL(address).host)}`;
    if (!data.local_only && source !== inviteImage) {
      inviteImage = source;
      image.src = source;
    }
  } else {
    expire.textContent = "Invite expired. Create a new link.";
  }
}

$("share").addEventListener("click", () => {
  $("invite-note").textContent = "";
  renderInvite();
  $("share-dialog").showModal();
});

async function copyInvite(link) {
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(link.value);
      $("invite-note").textContent = "Link copied.";
      return;
    }
  } catch {
    // Keep the link selectable when clipboard access is unavailable.
  }
  link.focus();
  link.select();
  $("invite-note").textContent = "Copy the selected link.";
}

$("copy-invite").addEventListener("click", () => void copyInvite($("share-link")));
$("copy-local-invite").addEventListener("click", () => void copyInvite($("local-share-link")));

$("new-invite").addEventListener("click", async () => {
  $("new-invite").disabled = true;
  try {
    data.invite = await api("/api/invite", {});
    renderInvite();
    $("invite-note").textContent = "New link ready. The previous link has expired.";
  } catch (error) {
    $("invite-note").textContent = error.message;
  } finally {
    $("new-invite").disabled = false;
  }
});

$("clear-pin").addEventListener("click", () => void setPin(null));

for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => $(button.dataset.close).close());
}
$("search").addEventListener("input", renderList);
$("back").addEventListener("click", () => { app.dataset.screen = "list"; });
$("earlier").addEventListener("click", async () => {
  if (!data.messages.length) return;
  const before = data.messages[0].id;
  const height = thread.scrollHeight;
  try {
    await loadMessages(data.room, false, before);
    thread.scrollTop += thread.scrollHeight - height;
  } catch (error) {
    feedback(error.message);
  }
});
thread.addEventListener("scroll", () => void receipts(), { passive: true });
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") queueSync();
});
setInterval(() => {
  if (!data.live && $("join").hidden) queueSync();
}, 2500);
setInterval(() => {
  if ($("share-dialog").open) renderInvite();
}, 1000);
void sync();
