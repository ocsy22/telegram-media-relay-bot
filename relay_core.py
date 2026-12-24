#!/usr/bin/env python3
"""Telegram Media Relay Bot — 在 Telegram 内直接操作频道媒体组转发。

原 telegram-media-relay 的纯 Bot 版本：不再依赖 Web 后台、HTTP 端口和浏览器，
所有操作（账号管理、转发设置、实时转发、历史迁移、进度与日志）都在 Bot 对话里完成。
"""
import asyncio
import getpass
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DB = os.getenv("DB_PATH", "relay.sqlite3")
TOKEN = re.compile(r"[1-9][0-9]{4,15}:[A-Za-z0-9_-]{20,100}")
CHAT = re.compile(r"(?:-100[0-9]{5,13}|@[A-Za-z0-9_]{4,32})")
CHANNEL_ID = re.compile(r"-100[0-9]{5,13}")
USERNAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")

STATE = {"status": "已停止", "identity": ""}
PROGRESS = {"processed": 0, "total": None, "sent": 0}
LOCK = threading.Lock()
STOP = threading.Event()
WORKER = None
LOGIN_LOCK = threading.Lock()
LOGIN_FLOW = None

@contextmanager
def database():
    conn = sqlite3.connect(DB)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init():
    with database() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS config (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT);
            CREATE TABLE IF NOT EXISTS cursors (bot INTEGER PRIMARY KEY, offset INTEGER);
            CREATE TABLE IF NOT EXISTS pending (
                bot INTEGER, source INTEGER, album TEXT, message INTEGER, ready REAL,
                PRIMARY KEY (bot, source, message)
            );
            CREATE TABLE IF NOT EXISTS delivered (
                bot INTEGER, source INTEGER, album TEXT, target INTEGER,
                PRIMARY KEY (bot, source, album, target)
            );
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, at TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS profiles (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, backend TEXT NOT NULL, credential TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
        """)
        row = conn.execute("SELECT data FROM config WHERE id=1").fetchone()
        if row:
            saved = json.loads(row[0])
            if "profile" not in saved:
                token = saved.pop("token", "")
                if token and TOKEN.fullmatch(token):
                    cursor = conn.execute("INSERT INTO profiles(name, backend, credential) VALUES (?, 'bot', ?)",
                                          ("原有 Bot", token))
                    if saved.get("backend") != "account":
                        saved["profile"] = str(cursor.lastrowid)
                saved.setdefault("profile", "legacy" if saved.get("backend") == "account" else "")
                conn.execute("UPDATE config SET data=? WHERE id=1", (json.dumps(saved),))


def log(detail):
    with database() as conn:
        conn.execute("INSERT INTO events(at, detail) VALUES(datetime('now'), ?)", (detail,))
        conn.execute("DELETE FROM events WHERE id <= (SELECT max(id)-300 FROM events)")


def account_file():
    directory = os.getenv("CREDENTIALS_DIRECTORY", "/etc/telegram-media-relay")
    return Path(directory) / "telegram-account.json"


def telethon_proxy():
    value = os.getenv("TELEGRAM_PROXY", "").strip()
    if not value:
        return None
    import socks
    parsed = urlsplit(value)
    kinds = {"socks5": socks.SOCKS5, "socks5h": socks.SOCKS5,
             "socks4": socks.SOCKS4, "http": socks.HTTP, "https": socks.HTTP}
    if parsed.scheme not in kinds or not parsed.hostname or not parsed.port:
        raise ValueError("TELEGRAM_PROXY 必须是带端口的 HTTP、SOCKS4 或 SOCKS5 代理 URL。")
    result = {"proxy_type": kinds[parsed.scheme], "addr": parsed.hostname,
              "port": parsed.port, "rdns": parsed.scheme != "socks4"}
    if parsed.username:
        result["username"] = unquote(parsed.username)
    if parsed.password:
        result["password"] = unquote(parsed.password)
    return result


def config():
    with database() as conn:
        row = conn.execute("SELECT data FROM config WHERE id=1").fetchone()
    return json.loads(row[0]) if row else {}


class TelegramError(Exception):
    def __init__(self, method, code=0, delay=0, detail=""):
        super().__init__(f"{method} · {'HTTP ' + str(code) if code else '连接失败'}{' · ' + detail if detail else ''}")
        self.code = code
        self.delay = delay
        self.detail = detail


def _api_once(token, method, **params):
    req = Request(f"https://api.telegram.org/bot{token}/{method}",
                  data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
    try:
        # getUpdates long-polls for 25 seconds below, so its HTTP deadline must
        # be longer or an idle bot will disconnect every time it waits.
        with urlopen(req, timeout=45 if method == "getUpdates" else 30) as response:
            data = json.load(response)
        if data.get("ok"):
            return data["result"]
        raise TelegramError(method, data.get("error_code", 0), detail=data.get("description", ""))
    except HTTPError as exc:
        delay = 0
        detail = ""
        try:
            payload = json.load(exc)
            detail = payload.get("description", "")
            if exc.code == 429:
                delay = int(payload.get("parameters", {}).get("retry_after", 5))
        except (ValueError, OSError, TypeError):
            if exc.code == 429:
                delay = 5
        raise TelegramError(method, exc.code, delay, detail) from None
    except (URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        detail = f"{type(exc).__name__}: {reason}".replace(token, "[redacted]")[:180]
        raise TelegramError(method, detail=detail) from None
    raise TelegramError(method)


def api(token, method, **params):
    # Retry only reads and idempotent menu configuration. Retrying message
    # sends could duplicate a post if Telegram accepted it but the reply was lost.
    retryable = {"getUpdates", "getMe", "getWebhookInfo", "getChat", "getChatMember",
                 "setMyCommands", "setChatMenuButton"}
    attempts = 3 if method in retryable else 1
    for attempt in range(attempts):
        try:
            return _api_once(token, method, **params)
        except TelegramError as exc:
            transient = exc.code == 0 or 500 <= exc.code < 600
            if not transient or attempt + 1 >= attempts:
                raise
            time.sleep(attempt + 1)


# ---------------------------------------------------------------------------
# 转发核心（与原 Web 版保持一致的 Bot API / 账号 API 行为）
# ---------------------------------------------------------------------------

def inspect(settings, verify_webhook=False):
    token = settings["token"]
    identity = api(token, "getMe")
    if verify_webhook and api(token, "getWebhookInfo").get("url"):
        raise ValueError("该 Bot 正在使用 Webhook，请先停止原有服务。")
    source = api(token, "getChat", chat_id=settings["source"])
    if source["type"] != "channel":
        raise ValueError("来源必须是频道。")
    membership = api(token, "getChatMember", chat_id=source["id"], user_id=identity["id"])
    if membership["status"] not in {"administrator", "creator", "member"}:
        raise ValueError("请先把 Bot 加入来源频道。")
    targets = []
    for name in settings["targets"]:
        target = api(token, "getChat", chat_id=name)
        if target["type"] != "channel" or target["id"] == source["id"]:
            raise ValueError("目标必须是其他频道。")
        membership = api(token, "getChatMember", chat_id=target["id"], user_id=identity["id"])
        if membership["status"] != "creator" and not (
            membership["status"] == "administrator" and membership.get("can_post_messages")
        ):
            raise ValueError(f"目标频道 {name} 未授予 Bot 发帖权限。")
        if target["id"] not in targets:
            targets.append(target["id"])
    return identity, source["id"], targets


def send(settings, source, target, ids):
    method = "forwardMessages" if settings["mode"] == "forward" else "copyMessages"
    options = {"remove_caption": True} if method == "copyMessages" and settings.get("remove_caption") else {}
    while not STOP.is_set():
        try:
            return len(api(settings["token"], method, from_chat_id=source, chat_id=target,
                           message_ids=ids, **options))
        except TelegramError as exc:
            if exc.code != 429:
                raise
            log(f"目标 {target} 触发限流，等待 {exc.delay or 5} 秒")
            STOP.wait(max(1, exc.delay or 5))
    return None


def ingest(bot, source, updates):
    now = time.time()
    with database() as conn:
        for update in updates:
            post = update.get("channel_post")
            if post and post["chat"]["id"] == source:
                message = post["message_id"]
                album = str(post.get("media_group_id") or f"single:{message}")
                ready = now + 2.5 if post.get("media_group_id") else now
                conn.execute("UPDATE pending SET ready=? WHERE bot=? AND source=? AND album=?",
                             (ready, bot, source, album))
                conn.execute("INSERT OR IGNORE INTO pending VALUES (?, ?, ?, ?, ?)",
                             (bot, source, album, message, ready))
        if updates:
            conn.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?)",
                         (bot, updates[-1]["update_id"] + 1))


def flush(settings, bot, source, targets):
    with database() as conn:
        batches = conn.execute("""
            SELECT album FROM pending WHERE bot=? AND source=?
            GROUP BY album HAVING max(ready)<=? ORDER BY min(message) LIMIT 30
        """, (bot, source, time.time())).fetchall()
    for (album,) in batches:
        failed = False
        with database() as conn:
            ids = [row[0] for row in conn.execute(
                "SELECT message FROM pending WHERE bot=? AND source=? AND album=? ORDER BY message",
                (bot, source, album))]
            done = {row[0] for row in conn.execute(
                "SELECT target FROM delivered WHERE bot=? AND source=? AND album=?",
                (bot, source, album))}
        for target in targets:
            if STOP.is_set():
                return
            if target in done:
                continue
            try:
                count = send(settings, source, target, ids)
            except TelegramError as exc:
                log(f"目标 {target} 转发失败，待重试 · {exc}")
                failed = True
                continue
            if count is None:
                return
            with database() as conn:
                conn.execute("INSERT OR IGNORE INTO delivered VALUES (?, ?, ?, ?)",
                             (bot, source, album, target))
            log(f"目标 {target} 已发送 {count}/{len(ids)} 条")
            PROGRESS["sent"] += count
        if failed:
            with database() as conn:
                conn.execute("UPDATE pending SET ready=? WHERE bot=? AND source=? AND album=?",
                             (time.time() + 30, bot, source, album))
            continue
        with database() as conn:
            conn.execute("DELETE FROM pending WHERE bot=? AND source=? AND album=?", (bot, source, album))
            conn.execute("DELETE FROM delivered WHERE bot=? AND source=? AND album=?", (bot, source, album))
        PROGRESS["processed"] += len(ids)


def live(settings, bot, source, targets):
    last_error = ""
    while not STOP.is_set():
        flush(settings, bot, source, targets)
        with database() as conn:
            cursor = conn.execute("SELECT offset FROM cursors WHERE bot=?", (bot,)).fetchone()
            waiting = conn.execute("SELECT 1 FROM pending WHERE bot=? AND source=? LIMIT 1",
                                   (bot, source)).fetchone()
        try:
            updates = api(settings["token"], "getUpdates", offset=cursor[0] if cursor else 0,
                          timeout=1 if waiting else 10, allowed_updates=["channel_post"])
            ingest(bot, source, updates)
            if last_error:
                log("Telegram 轮询已恢复")
            last_error = ""
            STATE["status"] = "实时转发中"
        except TelegramError as exc:
            STATE["status"] = f"轮询重试 · {exc}"
            if str(exc) != last_error:
                log(STATE["status"])
                last_error = str(exc)
            STOP.wait(max(5, exc.delay))


def migrate(settings, source, targets, start, end):
    settings = {**settings, "mode": "copy"}
    copied = 0
    empty = 0
    for first in range(start, (end or 2147483647) + 1, 100):
        last = min(first + 99, end or 2147483647)
        ids = list(range(first, last + 1))
        delivered = 0
        for target in targets:
            count = send(settings, source, target, ids)
            if count is None:
                return
            delivered += count
            log(f"历史 {first}–{last} → {target} · 复制 {count} 条，跳过 {len(ids)-count} 条")
        copied += delivered
        PROGRESS.update(processed=last-start+1, sent=copied)
        STATE["status"] = f"历史迁移已扫描至 {last} · 共复制 {copied} 条"
        empty = 0 if delivered else empty + 1
        if end is None and empty >= 3:
            log("连续 300 个 ID 无可复制消息，已停止自动扫描。")
            break
    if not STOP.is_set():
        log(f"历史迁移完成 · 共复制 {copied} 条")


async def account_run(settings, action, start, end):
    from telethon import TelegramClient, events, errors
    from telethon.sessions import StringSession
    from telethon.tl.types import Channel

    credential = settings.get("account") or account_file().read_text()
    if not credential:
        raise ValueError("账号尚未登录，请先在「账号管理」中添加 Telegram 账号。")
    account = json.loads(credential)
    client = TelegramClient(StringSession(account["session"]), account["id"], account["hash"],
                            proxy=telethon_proxy(),
                            flood_sleep_threshold=0, request_retries=1)
    await client.connect()
    try:
        user = await client.get_me()
        if not user:
            raise ValueError("账号会话已失效，请重新登录。")
        STATE["identity"] = "@" + user.username if user.username else str(user.id)
        await client.get_dialogs()
        source_id = settings["source"]
        source = await client.get_entity(int(source_id) if source_id.startswith("-") else source_id)
        targets = {}
        for item in settings["targets"]:
            entity = await client.get_entity(int(item) if item.startswith("-") else item)
            if not isinstance(entity, Channel) or not entity.broadcast or entity.id == source.id:
                raise ValueError("目标必须是其他频道。")
            if not entity.creator and not getattr(entity.admin_rights, "post_messages", False):
                raise ValueError(f"目标 {item} 未授予账号发帖权限。")
            targets[entity.id] = entity
        if not isinstance(source, Channel) or not source.broadcast:
            raise ValueError("来源必须是频道。")
        if action == "test":
            log(f"账号连接验证通过 · {len(targets)} 个目标")
            return
        sending = asyncio.Lock()

        async def deliver(messages):
            async with sending:
                if STOP.is_set():
                    return
                allowed = [msg for msg in messages if not msg.noforwards and not msg.action]
                if source.noforwards:
                    allowed = []
                if len(allowed) != len(messages):
                    log(f"跳过 {len(messages)-len(allowed)} 条受保护或服务消息")
                for target in targets.values():
                    if not allowed:
                        break
                    while not STOP.is_set():
                        try:
                            copy = action == "history" or settings["mode"] == "copy"
                            result = await client.forward_messages(
                                target, allowed, from_peer=source, drop_author=copy,
                                drop_media_captions=copy and settings.get("remove_caption", False))
                            count = sum(item is not None for item in result)
                            PROGRESS["sent"] += count
                            log(f"目标 {target.id} 已发送 {count}/{len(allowed)} 条")
                            break
                        except errors.FloodWaitError as exc:
                            log(f"目标 {target.id} 限流，等待 {exc.seconds} 秒")
                            for _ in range(exc.seconds):
                                if STOP.is_set():
                                    break
                                await asyncio.sleep(1)
                        except errors.RPCError as exc:
                            log(f"目标 {target.id} 发送失败 · {type(exc).__name__}")
                            break
                if end is None:
                    PROGRESS["processed"] += len(messages)

        if action == "live":
            async def album(event):
                await deliver(sorted(event.messages, key=lambda msg: msg.id))

            async def single(event):
                if not event.message.grouped_id:
                    await deliver([event.message])

            client.add_event_handler(album, events.Album(chats=source))
            client.add_event_handler(single, events.NewMessage(chats=source))
            STATE["status"] = "账号实时转发中"
            log("账号实时监听已连接")
            while not STOP.is_set() and client.is_connected():
                await asyncio.sleep(0.5)
            if not STOP.is_set():
                raise ValueError("账号连接已断开，请重新启动实时任务。")
        else:
            STATE["status"] = "账号历史迁移中"
            group = []
            async for message in client.iter_messages(source, reverse=True, min_id=start-1,
                                                      max_id=end+1 if end else 0):
                if STOP.is_set():
                    break
                if group and (not message.grouped_id or group[0].grouped_id != message.grouped_id):
                    await deliver(group)
                    group = []
                group.append(message)
                if not message.grouped_id:
                    await deliver(group)
                    group = []
                if end:
                    PROGRESS["processed"] = message.id - start + 1
            if group and not STOP.is_set():
                await deliver(group)
            if end and not STOP.is_set():
                PROGRESS["processed"] = end - start + 1
    finally:
        await client.disconnect()


def run(settings, action, start, end):
    try:
        if settings.get("backend") == "account":
            asyncio.run(account_run(settings, action, start, end))
        else:
            identity, source, targets = inspect(settings, action == "live")
            STATE["identity"] = "@" + identity["username"]
            if action == "live":
                log("实时转发已启动")
                live(settings, identity["id"], source, targets)
            else:
                log(f"历史迁移已启动 · 从 {start} 开始")
                migrate(settings, source, targets, start, end)
        STATE["status"] = "已停止" if STOP.is_set() else "已完成"
    except (TelegramError, ValueError) as exc:
        STATE["status"] = "任务失败"
        log(str(exc))
    except Exception as exc:
        STATE["status"] = "任务失败"
        log(f"任务异常 · {type(exc).__name__}")


# ---------------------------------------------------------------------------
# 配置与账号管理
# ---------------------------------------------------------------------------

def profile_choices():
    with database() as conn:
        return conn.execute("SELECT id, name, backend FROM profiles ORDER BY id").fetchall()


def add_profile(name, backend, credential):
    with database() as conn:
        conn.execute("INSERT INTO profiles(name, backend, credential) VALUES (?, ?, ?)",
                     (name, backend, credential))


def attach_profile(settings):
    selected = settings.get("profile", "")
    if selected == "legacy" and account_file().is_file() and account_file().stat().st_size:
        return {**settings, "backend": "account"}
    if not re.fullmatch(r"[1-9][0-9]{0,17}", selected):
        raise ValueError("请先在账号管理添加账号或 Bot，再选择连接。")
    with database() as conn:
        row = conn.execute("SELECT backend, credential FROM profiles WHERE id=?", (int(selected),)).fetchone()
    if not row:
        raise ValueError("找不到所选连接。")
    backend, credential = row
    return {**settings, "backend": backend, ("token" if backend == "bot" else "account"): credential}


def fields_to_settings(fields):
    source = fields.get("source", "").strip()
    raw_targets = fields.get("targets", "")
    if isinstance(raw_targets, (list, tuple)):
        targets = list(dict.fromkeys(str(x).strip() for x in raw_targets if str(x).strip()))
    else:
        targets = list(dict.fromkeys(re.split(r"[,，\s]+", str(raw_targets).strip())))
    mode = fields.get("mode", "")
    if not CHAT.fullmatch(source) or not 1 <= len(targets) <= 20 or any(not CHAT.fullmatch(x) for x in targets):
        raise ValueError("请填写频道 @用户名（至少 5 个字符）或 -100 开头的数字 ID，最多 20 个目标。")
    if mode not in {"copy", "forward"}:
        raise ValueError("请选择转发方式。")
    return attach_profile({"profile": fields.get("profile", ""), "source": source, "targets": targets,
                           "mode": mode, "remove_caption": bool(fields.get("remove_caption"))})


def control(fields):
    global WORKER
    action = fields.get("action")
    with LOCK:
        if action == "stop":
            STOP.set()
            with database() as conn:
                conn.execute("UPDATE config SET data=json_set(data, '$.auto_live', 0) WHERE id=1")
            if WORKER and WORKER.is_alive():
                STATE["status"] = "正在停止"
            return "已提交停止请求。"
        if WORKER and WORKER.is_alive():
            raise ValueError("请先停止当前任务并等待退出。")
        settings = fields_to_settings(fields)
        if action == "test":
            if settings["backend"] == "account":
                STOP.clear()
                STATE["status"] = "正在检查账号权限"
                WORKER = threading.Thread(target=run, args=(settings, action, None, None), daemon=True)
                WORKER.start()
                return "账号测试已提交，请查看运行日志。"
            identity, _, targets = inspect(settings)
            STATE["identity"] = "@" + identity["username"]
            return f"连接验证通过 · {STATE['identity']} · {len(targets)} 个目标频道"
        if action not in {"save", "live", "history"}:
            raise ValueError("无法识别的操作。")
        start = end = None
        if action == "history":
            raw_start = str(fields.get("start", "")).strip()
            raw_end = str(fields.get("end", "")).strip()
            if not re.fullmatch(r"[0-9]{1,10}", raw_start) or (
                raw_end and not re.fullmatch(r"[0-9]{1,10}", raw_end)
            ):
                raise ValueError("请输入数字消息 ID。")
            start = int(raw_start)
            end = int(raw_end) if raw_end else None
            if not 1 <= start <= 2147483647 or (end is not None and not start <= end <= 2147483647):
                raise ValueError("请输入有效的起止消息 ID。")
        settings["auto_live"] = action == "live"
        with database() as conn:
            saved = {key: value for key, value in settings.items() if key not in {"token", "account"}}
            conn.execute("INSERT OR REPLACE INTO config VALUES (1, ?)", (json.dumps(saved),))
        if action == "save":
            return "已保存配置。"
        STOP.clear()
        PROGRESS.update(processed=0, sent=0, total=end-start+1 if end is not None else None)
        STATE["status"] = "正在检查频道权限"
        WORKER = threading.Thread(target=run, args=(settings, action, start, end), daemon=True)
        WORKER.start()
        return "任务已提交，可在「运行状态」查看进度与日志。"


def manage_profile(fields):
    global LOGIN_FLOW
    action = fields.get("action", "")
    if action == "delete":
        selected = fields.get("profile", "")
        if not re.fullmatch(r"[1-9][0-9]{0,17}", selected):
            raise ValueError("请选择要删除的连接。")
        with LOCK:
            if WORKER and WORKER.is_alive():
                raise ValueError("请先停止当前任务并等待退出。")
            with database() as conn:
                cursor = conn.execute("DELETE FROM profiles WHERE id=?", (int(selected),))
                if not cursor.rowcount:
                    raise ValueError("该连接已删除或不存在。")
                conn.execute("""UPDATE config SET data=json_set(data, '$.profile', '', '$.auto_live', 0)
                                WHERE id=1 AND json_extract(data, '$.profile')=?""", (selected,))
        return "已删除连接。"
    if action == "add_bot":
        name = fields.get("name", "").strip()
        token = fields.get("token", "").strip()
        if not 1 <= len(name) <= 64 or not TOKEN.fullmatch(token):
            raise ValueError("请填写备注和有效的 Bot Token。")
        identity = api(token, "getMe")
        add_profile(name, "bot", token)
        return f"Bot @{identity['username']} 已保存。"
    with LOGIN_LOCK:
        if action == "cancel":
            LOGIN_FLOW = None
            return "已取消登录。"
        if action not in {"request", "resend", "verify", "password"}:
            raise ValueError("无法识别的操作。")
        try:
            return asyncio.run(telegram_login(action, fields))
        except ValueError:
            raise
        except Exception as exc:
            detail = str(exc).strip()
            suffix = f"：{detail[:240]}" if detail else ""
            raise ValueError(f"Telegram 登录失败 · {type(exc).__name__}{suffix}") from None


async def telegram_login(action, fields):
    from telethon import TelegramClient, errors
    from telethon.sessions import StringSession

    global LOGIN_FLOW
    if action == "request":
        name = fields.get("name", "").strip()
        raw_id = fields.get("api_id", "").strip()
        api_hash = fields.get("api_hash", "").strip()
        phone = fields.get("phone", "").strip()
        if not 1 <= len(name) <= 64 or not re.fullmatch(r"[1-9][0-9]{0,9}", raw_id) or int(raw_id) > 2147483647:
            raise ValueError("请填写备注和有效的 API ID。")
        if not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
            raise ValueError("请填写有效的 API Hash。")
        phone, phone_region = normalize_login_phone(phone)
        flow = {"name": name, "id": int(raw_id), "hash": api_hash, "phone": phone,
                "phone_region": phone_region, "session": "", "expires": time.monotonic() + 300}
    else:
        flow = LOGIN_FLOW
        if not flow or flow["expires"] < time.monotonic():
            LOGIN_FLOW = None
            raise ValueError("登录请求已过期，请重新发送验证码。")
        if action != "resend" and action != flow["step"]:
            raise ValueError("请完成当前登录步骤。")
    client = TelegramClient(StringSession(flow["session"]), flow["id"], flow["hash"],
                            proxy=telethon_proxy(),
                            timeout=20, connection_retries=5, request_retries=5,
                            retry_delay=1, flood_sleep_threshold=0)
    try:
        await client.connect()
        if action in {"request", "resend"}:
            code = await client.send_code_request(flow["phone"])
            flow.update(code_hash=code.phone_code_hash, session=client.session.save(),
                        step="verify", expires=time.monotonic() + 300)
            LOGIN_FLOW = flow
            region_name = {"CA": "加拿大", "US": "美国"}.get(flow["phone_region"], flow["phone_region"])
            prefix = "已重新" if action == "resend" else "已"
            return f"{prefix}向识别为{region_name}的手机号请求验证码，请使用最新收到的验证码。"
        if action == "verify":
            code = fields.get("code", "").strip()
            if not re.fullmatch(r"[0-9]{4,10}", code):
                raise ValueError("请输入数字验证码。")
            try:
                user = await client.sign_in(phone=flow["phone"], code=code, phone_code_hash=flow["code_hash"])
            except errors.SessionPasswordNeededError:
                flow.update(session=client.session.save(), step="password")
                return "该账号启用了两步验证，请输入两步验证密码。"
            except errors.PhoneCodeExpiredError:
                raise ValueError("验证码已过期。请发送“重发”获取新验证码，再输入最新收到的验证码。") from None
            except errors.PhoneCodeInvalidError:
                raise ValueError("验证码不正确。请重新输入，或发送“重发”获取新验证码。") from None
        else:
            password = fields.get("password", "")
            if not password:
                raise ValueError("请输入两步验证密码。")
            user = await client.sign_in(password=password)
        if not user or user.bot:
            raise ValueError("请使用 Telegram 个人账号。")
        credential = json.dumps({"id": flow["id"], "hash": flow["hash"], "session": client.session.save()})
        add_profile(flow["name"], "account", credential)
        LOGIN_FLOW = None
        return "账号已保存，可在转发设置中选择。"
    finally:
        await client.disconnect()


def normalize_login_phone(value):
    """Normalize international numbers and treat local 10-digit input as Canadian."""
    import phonenumbers
    from phonenumbers import PhoneNumberFormat

    value = value.strip()
    if not value:
        raise ValueError("请输入手机号。")
    try:
        # Canadian local numbers are common; when no +country prefix is given,
        # interpret the input as Canada. E.164 input is resolved from its area code.
        number = phonenumbers.parse(value, None if value.startswith("+") else "CA")
    except phonenumbers.NumberParseException:
        raise ValueError("手机号格式无效。加拿大可输入 10 位本地号码或 +1 开头的完整号码。") from None
    if not phonenumbers.is_valid_number(number):
        raise ValueError("手机号无效，请输入完整号码和正确区号。")
    return (phonenumbers.format_number(number, PhoneNumberFormat.E164),
            phonenumbers.region_code_for_number(number) or "未知地区")


# ---------------------------------------------------------------------------
