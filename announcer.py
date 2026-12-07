#!/usr/bin/env python3
"""MAX group-chat announcer for school schedule bulletins."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from render_png import render as render_png


MOSCOW = timezone(timedelta(hours=3))
MAX_API = "https://platform-api2.max.ru"


def now() -> datetime:
    return datetime.now(MOSCOW)


def now_iso() -> str:
    return now().isoformat(timespec="seconds")


def enabled(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def read_secret(name: str, file_name: str) -> str:
    direct = os.getenv(name, "").strip()
    if direct:
        return direct
    path = os.getenv(file_name, "").strip()
    try:
        return Path(path).read_text(encoding="utf-8").strip() if path else ""
    except OSError:
        return ""


def admin_ids() -> set[int]:
    return {int(value) for value in os.getenv("ANNOUNCER_ADMIN_IDS", "").split(",")
            if value.strip().isdigit()}


def connect(path: str | Path) -> sqlite3.Connection:
    source = Path(path)
    source.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(source, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS chats (
            chat_id INTEGER PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'chat',
            active INTEGER NOT NULL DEFAULT 1,
            daily_enabled INTEGER NOT NULL DEFAULT 0,
            added_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            user_id INTEGER PRIMARY KEY,
            mode TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS processed_updates (
            update_key TEXT PRIMARY KEY,
            processed_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idempotency_key TEXT NOT NULL UNIQUE,
            recipient_type TEXT NOT NULL,
            recipient_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            images_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            sent_at TEXT
        );
        CREATE INDEX IF NOT EXISTS outbox_ready ON outbox(status,next_attempt_at,id);
        CREATE TABLE IF NOT EXISTS scheduled_dispatches (
            dispatch_key TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS media_cache (
            cache_key TEXT PRIMARY KEY,
            token TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id INTEGER,
            action TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
    """)
    db.commit()
    return db


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def button(label: str, payload: str) -> dict[str, str]:
    return {"type": "callback", "text": label[:128], "payload": payload[:1024]}


def keyboard(rows: list[list[dict[str, str]]]) -> list[dict[str, Any]]:
    return [{"type": "inline_keyboard", "payload": {"buttons": rows[:30]}}]


def menu() -> tuple[str, list[dict[str, Any]]]:
    return (
        "📢 Информационная служба\n\nВыберите действие:",
        keyboard([
            [button("✏️ Новое объявление", "admin:announce")],
            [button("🔄 Отправить замены на завтра", "admin:digest")],
            [button("💬 Подключённые чаты", "admin:chats")],
            [button("🕒 Настройки ежедневной рассылки", "admin:schedule")],
        ]),
    )


def enqueue(db: sqlite3.Connection, recipient_type: str, recipient_id: int, message: str,
            key: str, images: list[str] | None = None) -> None:
    db.execute(
        "INSERT OR IGNORE INTO outbox(idempotency_key,recipient_type,recipient_id,text,images_json,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (key, recipient_type, int(recipient_id), message, canonical(images or []), now_iso()),
    )


def enqueue_admin(db: sqlite3.Connection, user_id: int, message: str,
                  rows: list[list[dict[str, str]]] | None = None, key: str | None = None) -> None:
    payload = {"text": message, "buttons": rows or []}
    enqueue(db, "user", user_id, canonical(payload), key or f"admin:{user_id}:{uuid.uuid4().hex}")


def set_session(db: sqlite3.Connection, user_id: int, mode: str, payload: dict[str, Any] | None = None) -> None:
    db.execute(
        "INSERT INTO sessions(user_id,mode,payload_json,updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
        (user_id, mode, canonical(payload or {}), now_iso()),
    )


def get_session(db: sqlite3.Connection, user_id: int) -> tuple[str, dict[str, Any]] | None:
    row = db.execute("SELECT mode,payload_json FROM sessions WHERE user_id=?", (user_id,)).fetchone()
    return (str(row["mode"]), json.loads(row["payload_json"])) if row else None


def clear_session(db: sqlite3.Connection, user_id: int) -> None:
    db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def active_chats(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("SELECT * FROM chats WHERE active=1 ORDER BY title,chat_id").fetchall()


def chat_title(row: sqlite3.Row) -> str:
    return str(row["title"] or f"Чат {row['chat_id']}")


def chats_payload(db: sqlite3.Connection, schedule: bool = False) -> tuple[str, list[list[dict[str, str]]]]:
    chats = active_chats(db)
    if not chats:
        return "Подключённых чатов пока нет. Добавьте бота в групповой чат.", [[button("← Назад", "admin:main")]]
    rows = []
    for chat in chats[:25]:
        marker = "✅" if chat["daily_enabled"] else "▫️"
        payload = f"chat:daily:{chat['chat_id']}" if schedule else f"chat:info:{chat['chat_id']}"
        rows.append([button(f"{marker} {chat_title(chat)}", payload)])
    rows.append([button("← Назад", "admin:main")])
    title = "Ежедневная сводка на завтра\nНажмите на чат, чтобы включить или выключить:" if schedule else "Подключённые чаты:"
    return title, rows


def draft_payload(db: sqlite3.Connection, user_id: int) -> tuple[str, list[list[dict[str, str]]]]:
    session = get_session(db, user_id)
    if not session:
        return menu()[0], menu()[1][0]["payload"]["buttons"]
    _, payload = session
    selected = {int(value) for value in payload.get("chats", [])}
    rows = []
    for chat in active_chats(db)[:24]:
        mark = "✅" if int(chat["chat_id"]) in selected else "▫️"
        rows.append([button(f"{mark} {chat_title(chat)}", f"draft:toggle:{chat['chat_id']}")])
    rows.append([button("📤 Отправить", "draft:confirm"), button("Отмена", "admin:main")])
    kind = "лист замен" if payload.get("kind") == "digest" else "объявление"
    return f"Выберите чаты, куда отправить {kind}. Выбрано: {len(selected)}", rows


def update_key(update: dict[str, Any]) -> str:
    message = update.get("message") if isinstance(update.get("message"), dict) else {}
    body = message.get("body") if isinstance(message.get("body"), dict) else {}
    callback = update.get("callback") if isinstance(update.get("callback"), dict) else {}
    value = body.get("mid") or callback.get("callback_id") or update.get("callbackId") or update.get("timestamp")
    return hashlib.sha256(f"{update.get('update_type')}:{value}:{update.get('chat_id')}".encode()).hexdigest()


def register_chat(db: sqlite3.Connection, update: dict[str, Any]) -> None:
    chat_id = int(update.get("chat_id") or 0)
    if not chat_id:
        return
    chat = update.get("chat") if isinstance(update.get("chat"), dict) else {}
    title = str(chat.get("title") or update.get("title") or f"Чат {chat_id}").strip()[:160]
    kind = "channel" if update.get("is_channel") else "chat"
    db.execute(
        "INSERT INTO chats(chat_id,title,kind,active,added_at,updated_at) VALUES(?,?,?,1,?,?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,kind=excluded.kind,active=1,updated_at=excluded.updated_at",
        (chat_id, title, kind, now_iso(), now_iso()),
    )
    for admin in admin_ids():
        enqueue_admin(db, admin, f"✅ Бот добавлен: {title}\nID: {chat_id}", key=f"chat-added:{chat_id}:{admin}")


def handle_callback(db: sqlite3.Connection, user_id: int, payload: str) -> None:
    if payload == "admin:main":
        clear_session(db, user_id)
        message, attachments = menu()
        enqueue_admin(db, user_id, message, attachments[0]["payload"]["buttons"])
        return
    if payload in {"admin:chats", "admin:schedule"}:
        message, rows = chats_payload(db, payload == "admin:schedule")
        enqueue_admin(db, user_id, message, rows)
        return
    if payload.startswith("chat:daily:"):
        chat_id = int(payload.rsplit(":", 1)[1])
        db.execute("UPDATE chats SET daily_enabled=1-daily_enabled,updated_at=? WHERE chat_id=?", (now_iso(), chat_id))
        message, rows = chats_payload(db, True)
        enqueue_admin(db, user_id, message, rows)
        return
    if payload.startswith("chat:info:"):
        chat_id = int(payload.rsplit(":", 1)[1])
        chat = db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
        if chat:
            enqueue_admin(db, user_id, f"💬 {chat_title(chat)}\nID: {chat_id}\nЕжедневная рассылка: {'включена' if chat['daily_enabled'] else 'выключена'}",
                          [[button("← К чатам", "admin:chats")]])
        return
    if payload == "admin:announce":
        set_session(db, user_id, "awaiting_announcement")
        enqueue_admin(db, user_id, "Введите текст объявления одним сообщением.", [[button("Отмена", "admin:main")]])
        return
    if payload == "admin:digest":
        target = (now().date() + timedelta(days=1)).isoformat()
        selected = [int(row["chat_id"]) for row in active_chats(db) if row["daily_enabled"]]
        set_session(db, user_id, "draft", {"kind": "digest", "date": target, "chats": selected})
        message, rows = draft_payload(db, user_id)
        enqueue_admin(db, user_id, message, rows)
        return
    if payload.startswith("draft:toggle:"):
        session = get_session(db, user_id)
        if not session or session[0] != "draft":
            enqueue_admin(db, user_id, "Черновик устарел. Откройте меню заново.", [[button("В меню", "admin:main")]])
            return
        data = session[1]
        chat_id = int(payload.rsplit(":", 1)[1])
        selected = {int(value) for value in data.get("chats", [])}
        selected.remove(chat_id) if chat_id in selected else selected.add(chat_id)
        data["chats"] = sorted(selected)
        set_session(db, user_id, "draft", data)
        message, rows = draft_payload(db, user_id)
        enqueue_admin(db, user_id, message, rows)
        return
    if payload == "draft:confirm":
        session = get_session(db, user_id)
        if not session or session[0] != "draft":
            return
        data = session[1]
        chats = [int(value) for value in data.get("chats", [])]
        if not chats:
            enqueue_admin(db, user_id, "Выберите хотя бы один чат.", [[button("Назад", "admin:main")]])
            return
        if data.get("kind") == "digest":
            queue_digest(db, str(data["date"]), chats, f"manual:{user_id}:{uuid.uuid4().hex}")
        else:
            for chat_id in chats:
                enqueue(db, "chat", chat_id, str(data.get("text") or ""), f"announce:{user_id}:{uuid.uuid4().hex}:{chat_id}")
        db.execute("INSERT INTO audit_log(actor_id,action,target,created_at) VALUES(?,?,?,?)",
                   (user_id, f"send.{data.get('kind')}", ",".join(map(str, chats)), now_iso()))
        clear_session(db, user_id)
        enqueue_admin(db, user_id, f"✅ Поставлено в очередь для чатов: {len(chats)}", [[button("В меню", "admin:main")]])


def handle_message(db: sqlite3.Connection, user_id: int, value: str) -> None:
    session = get_session(db, user_id)
    if session and session[0] == "awaiting_announcement":
        announcement = value.strip()
        if not announcement or len(announcement) > 4000:
            enqueue_admin(db, user_id, "Текст должен содержать от 1 до 4000 символов.")
            return
        set_session(db, user_id, "draft", {"kind": "announcement", "text": announcement, "chats": []})
        message, rows = draft_payload(db, user_id)
        enqueue_admin(db, user_id, message, rows)
        return
    message, attachments = menu()
    enqueue_admin(db, user_id, message, attachments[0]["payload"]["buttons"])


def handle_update(db: sqlite3.Connection, update: dict[str, Any]) -> None:
    key = update_key(update)
    try:
        db.execute("INSERT INTO processed_updates(update_key,processed_at) VALUES(?,?)", (key, now_iso()))
    except sqlite3.IntegrityError:
        return
    kind = str(update.get("update_type") or "")
    if kind == "bot_added":
        register_chat(db, update)
        return
    if kind == "bot_removed":
        db.execute("UPDATE chats SET active=0,updated_at=? WHERE chat_id=?", (now_iso(), int(update.get("chat_id") or 0)))
        return
    callback = update.get("callback") if isinstance(update.get("callback"), dict) else update
    user = callback.get("user") if isinstance(callback.get("user"), dict) else {}
    update_user = update.get("user") if isinstance(update.get("user"), dict) else {}
    message = update.get("message") if isinstance(update.get("message"), dict) else {}
    sender = message.get("sender") if isinstance(message.get("sender"), dict) else {}
    user_id = int(user.get("user_id") or update_user.get("user_id") or sender.get("user_id") or 0)
    if user_id not in admin_ids():
        return
    if kind == "message_callback":
        handle_callback(db, user_id, str(callback.get("payload") or ""))
    elif kind in {"message_created", "bot_started"}:
        body = message.get("body") if isinstance(message.get("body"), dict) else {}
        handle_message(db, user_id, str(body.get("text") or ""))


def read_schedule(path: str | Path) -> dict[str, Any]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError("schedule data unavailable") from error
    return value if isinstance(value, dict) else {"substitutions": value if isinstance(value, list) else []}


def queue_digest(db: sqlite3.Connection, target_date: str, chats: list[int], batch_key: str,
                 substitutions_path: str | Path | None = None, output_dir: str | Path | None = None,
                 updated: bool = False) -> None:
    source = substitutions_path or os.getenv("SUBSTITUTIONS_FILE", "/schedule-data/substitutions.json")
    output = Path(output_dir or os.getenv("ANNOUNCER_GENERATED_DIR", "/generated")) / target_date
    data = read_schedule(source)
    active_records = [row for row in data.get("substitutions", [])
                      if isinstance(row, dict) and str(row.get("date")) == target_date]
    if not active_records:
        return
    pages = render_png(data, output, target_date)
    digest = hashlib.sha256(canonical(active_records).encode("utf-8")).hexdigest()[:16]
    heading = "Обновлённые замены" if updated else "Замены"
    message = f"🔄 {heading} на {date.fromisoformat(target_date).strftime('%d.%m.%Y')}\nЛист сформирован автоматически. Страниц: {len(pages)}"
    for chat_id in chats:
        enqueue(db, "chat", chat_id, message, f"digest:{batch_key}:{target_date}:{digest}:{chat_id}", [str(path) for path in pages])


def request_json(token: str, method: str, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None,
        headers={"Authorization": token, "Content-Type": "application/json; charset=utf-8"},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def refresh_chat_titles(db: sqlite3.Connection, token: str) -> None:
    if not token:
        return
    rows = db.execute("SELECT chat_id,title FROM chats WHERE active=1 AND title LIKE 'Чат %'").fetchall()
    for row in rows[:10]:
        try:
            result = request_json(token, "GET", f"{MAX_API}/chats/{int(row['chat_id'])}")
            title = str(result.get("title") or "").strip()[:160]
            if title:
                with db:
                    db.execute("UPDATE chats SET title=?,updated_at=? WHERE chat_id=?",
                               (title, now_iso(), int(row["chat_id"])))
        except Exception:
            continue


def upload_image(db: sqlite3.Connection, token: str, path: str) -> str:
    source = Path(path)
    cache_key = hashlib.sha256(f"{source}:{source.stat().st_mtime_ns}:{source.stat().st_size}".encode()).hexdigest()
    cached = db.execute("SELECT token FROM media_cache WHERE cache_key=?", (cache_key,)).fetchone()
    if cached:
        return str(cached["token"])
    slot = request_json(token, "POST", f"{MAX_API}/uploads?type=image")
    upload_url = str(slot.get("url") or "")
    if not upload_url:
        raise RuntimeError("MAX upload URL missing")
    boundary = "----max" + uuid.uuid4().hex
    content = source.read_bytes()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"data\"; filename=\"{source.name}\"\r\n"
            f"Content-Type: image/png\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(upload_url, data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
    with urllib.request.urlopen(request, timeout=60) as response:
        result = json.load(response)
    def find_token(value: Any) -> str:
        if isinstance(value, dict):
            if isinstance(value.get("token"), str):
                return value["token"]
            for child in value.values():
                found = find_token(child)
                if found:
                    return found
        if isinstance(value, list):
            for child in value:
                found = find_token(child)
                if found:
                    return found
        return ""
    media_token = find_token(result)
    if not media_token:
        raise RuntimeError("MAX image token missing")
    with db:
        db.execute("INSERT OR REPLACE INTO media_cache(cache_key,token,created_at) VALUES(?,?,?)",
                   (cache_key, media_token, now_iso()))
    return media_token


def send_row(db: sqlite3.Connection, token: str, row: sqlite3.Row) -> None:
    try:
        parsed = json.loads(row["text"])
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and "text" in parsed:
        message = str(parsed["text"])
        attachments = keyboard(parsed.get("buttons") or []) if parsed.get("buttons") else []
    else:
        message = str(row["text"])
        attachments = []
    for path in json.loads(row["images_json"]):
        attachments.append({"type": "image", "payload": {"token": upload_image(db, token, path)}})
    query = urllib.parse.urlencode({f"{row['recipient_type']}_id": int(row["recipient_id"])})
    request_json(token, "POST", f"{MAX_API}/messages?{query}", {"text": message, "attachments": attachments})


def process_outbox(db: sqlite3.Connection, token: str, active: bool, limit: int = 10,
                   sender=send_row, recipient_type: str | None = None) -> int:
    if not active:
        return 0
    rows = db.execute(
        "SELECT * FROM outbox WHERE status IN ('pending','retry') AND next_attempt_at<=? "
        "AND (? IS NULL OR recipient_type=?) ORDER BY id LIMIT ?",
        (int(time.time()), recipient_type, recipient_type, limit),
    ).fetchall()
    sent = 0
    for row in rows:
        try:
            sender(db, token, row)
        except Exception as error:
            attempts = int(row["attempts"]) + 1
            status = "dead" if attempts >= 8 else "retry"
            with db:
                db.execute("UPDATE outbox SET status=?,attempts=?,next_attempt_at=?,last_error=? WHERE id=?",
                           (status, attempts, int(time.time()) + min(3600, 30 * 2 ** min(attempts, 7)),
                            type(error).__name__, int(row["id"])))
            continue
        with db:
            db.execute("UPDATE outbox SET status='sent',attempts=attempts+1,sent_at=?,last_error='' WHERE id=?",
                       (now_iso(), int(row["id"])))
        sent += 1
        time.sleep(0.55)
    return sent


def scheduled_tick(db: sqlite3.Connection) -> None:
    current = now()
    configured = os.getenv("ANNOUNCER_DAILY_TIME", "19:00")
    try:
        hour, minute = (int(value) for value in configured.split(":", 1))
    except ValueError:
        return
    if (current.hour, current.minute) < (hour, minute):
        return
    target = (current.date() + timedelta(days=1)).isoformat()
    source = Path(os.getenv("SUBSTITUTIONS_FILE", "/schedule-data/substitutions.json"))
    try:
        # Завуч может сохранять несколько замен подряд. Ждём, пока файл не менялся
        # три минуты, и отправляем одну цельную обновлённую ведомость.
        if time.time() - source.stat().st_mtime < 180:
            return
        data = read_schedule(source)
    except (OSError, RuntimeError):
        return
    records = [row for row in data.get("substitutions", [])
               if isinstance(row, dict) and str(row.get("date")) == target]
    if not records:
        return
    digest = hashlib.sha256(canonical(records).encode("utf-8")).hexdigest()[:16]
    key = f"daily:{current.date().isoformat()}:{target}:{digest}"
    if db.execute("SELECT 1 FROM scheduled_dispatches WHERE dispatch_key=?", (key,)).fetchone():
        return
    previous = db.execute(
        "SELECT 1 FROM scheduled_dispatches WHERE dispatch_key LIKE ? LIMIT 1",
        (f"daily:{current.date().isoformat()}:{target}:%",),
    ).fetchone()
    chats = [int(row["chat_id"]) for row in active_chats(db) if row["daily_enabled"]]
    if chats:
        queue_digest(db, target, chats, key, source, updated=bool(previous))
    db.execute("INSERT INTO scheduled_dispatches(dispatch_key,created_at) VALUES(?,?)", (key, now_iso()))
    db.commit()


class App:
    def __init__(self, db_path: str, secret: str, wake: threading.Event):
        self.db_path = db_path
        self.secret = secret
        self.wake = wake


def handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
            self.send_response(404); self.end_headers()
        def do_POST(self) -> None:
            if self.path != "/webhook" or self.headers.get("X-Max-Bot-Api-Secret", "") != app.secret:
                self.send_response(404); self.end_headers(); return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 262144:
                    raise ValueError
                update = json.loads(self.rfile.read(length).decode("utf-8"))
                with connect(app.db_path) as db:
                    handle_update(db, update)
                    db.commit()
                app.wake.set()
                self.send_response(200); self.end_headers(); self.wfile.write(b'{"ok":true}')
            except Exception:
                self.send_response(400); self.end_headers()
        def log_message(self, *_args: Any) -> None:
            return
    return Handler


def worker(db_path: str, stop: threading.Event) -> None:
    token = read_secret("MAX_ANNOUNCER_TOKEN", "MAX_ANNOUNCER_TOKEN_FILE")
    active = enabled(os.getenv("MAX_ANNOUNCER_ENABLED", "false"))
    next_title_refresh = 0.0
    while not stop.is_set():
        try:
            with connect(db_path) as db:
                scheduled_tick(db)
                process_outbox(db, token, active, recipient_type="chat")
                if time.monotonic() >= next_title_refresh:
                    refresh_chat_titles(db, token)
                    next_title_refresh = time.monotonic() + 300
        except Exception as error:
            print(f"announcer worker error: {type(error).__name__}", flush=True)
        stop.wait(3)


def interactive_worker(db_path: str, stop: threading.Event, wake: threading.Event) -> None:
    token = read_secret("MAX_ANNOUNCER_TOKEN", "MAX_ANNOUNCER_TOKEN_FILE")
    active = enabled(os.getenv("MAX_ANNOUNCER_ENABLED", "false"))
    while not stop.is_set():
        wake.clear()
        try:
            with connect(db_path) as db:
                process_outbox(db, token, active, recipient_type="user")
        except Exception as error:
            print(f"announcer interactive worker error: {type(error).__name__}", flush=True)
        wake.wait(1)


def subscribe_webhook(token: str, webhook_url: str, webhook_secret: str) -> None:
    if not token:
        raise ValueError("Не задан токен MAX")
    if not webhook_url.startswith("https://"):
        raise ValueError("Webhook URL должен начинаться с https://")
    result = request_json(token, "POST", f"{MAX_API}/subscriptions", {
        "url": webhook_url,
        "update_types": [
            "message_created", "message_callback", "bot_started", "bot_stopped",
            "bot_added", "bot_removed", "bot_admin_permissions_changed",
        ],
        "secret": webhook_secret,
    })
    if not isinstance(result, dict) or result.get("success") is not True:
        raise RuntimeError("MAX API rejected subscription")


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("--db", default=os.getenv("ANNOUNCER_DB", "/state/announcer.sqlite3"))
    sub = result.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=int(os.getenv("ANNOUNCER_PORT", "8082")))
    preview = sub.add_parser("preview")
    preview.add_argument("--date", required=True)
    preview.add_argument("--output", default="/generated")
    subscribe = sub.add_parser("subscribe-webhook")
    subscribe.add_argument("url")
    return result


def main() -> int:
    args = parser().parse_args()
    if args.command == "preview":
        pages = render_png(read_schedule(os.getenv("SUBSTITUTIONS_FILE", "/schedule-data/substitutions.json")),
                           Path(args.output), args.date)
        print(json.dumps([str(path) for path in pages], ensure_ascii=False))
        return 0
    secret = read_secret("MAX_ANNOUNCER_WEBHOOK_SECRET", "MAX_ANNOUNCER_WEBHOOK_SECRET_FILE")
    if len(secret) < 24:
        raise SystemExit("MAX_ANNOUNCER_WEBHOOK_SECRET is required")
    if args.command == "subscribe-webhook":
        subscribe_webhook(
            read_secret("MAX_ANNOUNCER_TOKEN", "MAX_ANNOUNCER_TOKEN_FILE"),
            args.url,
            secret,
        )
        print("Webhook registered")
        return 0
    if not admin_ids():
        raise SystemExit("ANNOUNCER_ADMIN_IDS is required")
    stop, wake = threading.Event(), threading.Event()
    thread = threading.Thread(target=worker, args=(args.db, stop), daemon=True)
    thread.start()
    interactive = threading.Thread(target=interactive_worker, args=(args.db, stop, wake), daemon=True)
    interactive.start()
    server = ThreadingHTTPServer((args.host, args.port), handler(App(args.db, secret, wake)))
    try:
        server.serve_forever()
    finally:
        stop.set(); wake.set(); server.server_close(); thread.join(timeout=5)
        interactive.join(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
