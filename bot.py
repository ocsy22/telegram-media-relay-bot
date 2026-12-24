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

# 每个管理员（Telegram 用户）的对话状态：pending 字段、待处理输入、待确认操作
SESSIONS = {}
FLOW_TTL = 300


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
# Telegram Bot 交互层：内联键盘 + 对话状态
# ---------------------------------------------------------------------------

HELP = """<b>Telegram 频道媒体组转发 Bot</b>

把源频道的媒体组转发到一个或多个目标频道（最多 20 个）。
支持 Bot API 与 Telegram 个人账号，无需 Web 后台。

<b>使用步骤</b>
1. <b>账号管理</b> → 添加 Bot（BotFather 获取 Token）或 Telegram 账号
2. <b>转发设置</b> → 选择连接，填写来源频道、目标频道和转发方式
3. <b>实时转发</b> 监听源频道新消息；<b>历史迁移</b> 复制指定 ID 区间

频道用 <code>@用户名</code> 或 <code>-100...</code> 数字 ID。
Bot 需加入源频道；目标频道需给 Bot 发帖权限。

命令：/start /settings /status /logs /stop /help"""


def admin_ids():
    return {int(x) for x in re.split(r"[,\s]+", os.getenv("ADMIN_IDS", "").strip()) if x.isdigit()}


def allowed(user_id):
    return user_id in admin_ids()


def session(user_id):
    item = SESSIONS.setdefault(user_id, {"fields": {}, "await": "", "expires": 0, "confirm": None})
    if item["await"] and item["expires"] < time.monotonic():
        item["await"] = ""
        item["fields"].pop("_await", None)
    return item


def reset_session(user_id):
    SESSIONS.pop(user_id, None)


def set_await(user_id, name, prompt):
    item = session(user_id)
    item["await"] = name
    item["expires"] = time.monotonic() + FLOW_TTL
    item["fields"]["_await"] = name
    return prompt


def clear_await(user_id):
    item = session(user_id)
    item["await"] = ""
    item["fields"].pop("_await", None)


def esc(value):
    return html.escape(str(value), quote=True)


def kb(rows):
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in rows]}


def edit_or_send(token, user_id, text, keyboard, message_id=None):
    try:
        if message_id:
            return api(token, "editMessageText", chat_id=user_id, message_id=message_id, text=text,
                       parse_mode="HTML", disable_web_page_preview=True, reply_markup=keyboard)
        return api(token, "sendMessage", chat_id=user_id, text=text, parse_mode="HTML",
                   disable_web_page_preview=True, reply_markup=keyboard)
    except TelegramError as exc:
        if exc.code == 400 and "message is not modified" in str(exc.detail).lower():
            return None
        raise


def notice(token, user_id, text, keyboard=None, message_id=None):
    try:
        if message_id:
            edit_or_send(token, user_id, text, keyboard or {"inline_keyboard": []}, message_id)
        else:
            api(token, "sendMessage", chat_id=user_id, text=text, parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=keyboard or {"inline_keyboard": []})
    except TelegramError as exc:
        log(f"回复失败 · {exc}")


def main_menu():
    return kb([[("📋 转发设置", "menu:settings")],
               [("👥 账号管理", "menu:accounts"), ("▶️ 实时转发", "menu:live")],
               [("🕘 历史迁移", "menu:history"), ("📊 运行状态", "menu:status")],
               [("📜 运行日志", "menu:logs"), ("❓ 使用帮助", "menu:help")]])


def configure_bot_menu(token):
    commands = [
        {"command": "start", "description": "打开主菜单"},
        {"command": "settings", "description": "转发设置"},
        {"command": "status", "description": "查看运行状态"},
        {"command": "logs", "description": "查看运行日志"},
        {"command": "stop", "description": "停止当前任务"},
        {"command": "cancel", "description": "取消当前输入"},
        {"command": "help", "description": "使用帮助"},
    ]
    try:
        api(token, "setMyCommands", commands=commands)
        api(token, "setChatMenuButton", menu_button={"type": "commands"})
        log("Bot 命令菜单已更新")
    except TelegramError as exc:
        log(f"Bot 菜单设置失败 · {exc}")


def back_menu():
    return kb([[("⬅️ 返回主菜单", "menu:home")]])


def render_home():
    return f"<b>主菜单</b>\n当前状态：{esc(STATE['status'])} · {esc(STATE['identity'] or '未验证')}\n\n请选择操作："


def render_settings(user_id):
    item = session(user_id)
    settings = config()
    fields = {**settings, **{k: v for k, v in item["fields"].items() if not k.startswith("_")}}
    profile = str(fields.get("profile", ""))
    with database() as conn:
        row = conn.execute("SELECT name, backend FROM profiles WHERE id=?",
                           (int(profile),)).fetchone() if profile.isdigit() else None
    name = row[0] if row else ("原有终端账号" if profile == "legacy" else "未选择")
    backend = row[1] if row else ("account" if profile == "legacy" else "")
    source = fields.get("source", "")
    targets = fields.get("targets", [])
    mode = "无引用复制" if fields.get("mode", "copy") == "copy" else "带引用转发"
    caption = "是" if fields.get("remove_caption") else "否"
    text = (f"<b>转发设置</b>\n"
            f"连接：{esc(name)}{' · Bot' if backend == 'bot' else ' · 账号' if backend == 'account' else ''}\n"
            f"来源频道：{esc(source or '未设置')}\n"
            f"目标频道：{esc(', '.join(targets) if targets else '未设置')}\n"
            f"转发方式：{esc(mode)}\n"
            f"清除媒体说明：{caption}")
    return text, kb([[("🔗 选择连接", "set:profile"), ("📡 设置来源", "set:source")],
                     [("🎯 设置目标", "set:targets"), ("🔀 切换方式", "set:mode")],
                     [("🧹 清除说明：开/关", "set:caption")],
                     [("✅ 保存配置", "set:save"), ("🔍 测试连接", "set:test")],
                     [("▶️ 开始实时转发", "set:live"), ("🕘 历史迁移", "set:history")],
                     [("⬅️ 返回主菜单", "menu:home")]])


def render_accounts():
    with database() as conn:
        rows = conn.execute("SELECT id, name, backend FROM profiles ORDER BY id").fetchall()
    lines = ["<b>账号管理</b>"]
    if rows:
        for pid, name, backend in rows:
            lines.append(f"• {esc(name)} · {'Bot' if backend == 'bot' else 'Telegram 账号'} (ID {pid})")
    else:
        lines.append("暂无已配置的连接。")
    if account_file().is_file() and account_file().stat().st_size:
        lines.append("• 原有终端账号")
    lines.append("\nBot：BotFather 获取 Token，添加后自动验证。\nTelegram 账号：需先在 my.telegram.org/apps 获取 API ID 与 API Hash。")
    buttons = [[("➕ 添加 Bot", "acct:add_bot")], [("👤 添加 Telegram 账号", "acct:add_account")]]
    if rows:
        buttons.append([("🗑 删除连接", "acct:delete_list")])
    buttons.append([("⬅️ 返回主菜单", "menu:home")])
    return "\n".join(lines), kb(buttons)


def render_status():
    progress = PROGRESS
    total = f"/{progress['total']}" if progress.get("total") else ""
    return (f"<b>运行状态</b>\n状态：{esc(STATE['status'])}\n"
            f"身份：{esc(STATE['identity'] or '未验证')}\n"
            f"已处理：{progress['processed']}{total} 条 · 已发送：{progress['sent']} 条"), \
        kb([[("🔄 刷新", "menu:status")], [("⏹ 停止任务", "set:stop")], [("⬅️ 返回主菜单", "menu:home")]])


def render_logs():
    with database() as conn:
        rows = conn.execute("SELECT at, detail FROM events ORDER BY id DESC LIMIT 30").fetchall()
    lines = ["<b>最近 30 条日志</b>"]
    lines.extend(f"<code>{esc(at)}</code> {esc(detail)}" for at, detail in rows) if rows else ["暂无运行记录。"]
    return "\n".join(lines), back_menu()


def render_profiles_picker(prefix):
    rows = profile_choices()
    buttons = [[(f"{name} · {'Bot' if backend == 'bot' else '账号'}", f"{prefix}:{pid}")]
               for pid, name, backend in rows]
    if account_file().is_file() and account_file().stat().st_size:
        buttons.append([("原有终端账号", f"{prefix}:legacy")])
    buttons.append([("⬅️ 返回", "menu:settings")])
    return kb(buttons)


def confirm_text(action, summary):
    return f"⚠️ 确认操作：{summary}\n\n该操作会立即执行，确认吗？", \
        kb([[("✅ 确认执行", f"confirm:{action}"), ("❌ 取消", "menu:home")]])


# --- 更新分发 ---

def handle_update(token, update):
    if "callback_query" in update:
        handle_callback(token, update["callback_query"])
    elif "message" in update:
        handle_message(token, update["message"])


def handle_message(token, message):
    user = message.get("from") or {}
    user_id = user.get("id", 0)
    chat_id = message.get("chat", {}).get("id", 0)
    text = (message.get("text") or "").strip()
    if not text:
        return
    if not allowed(user_id):
        if text.startswith("/start") and not admin_ids():
            # 首次启动且未配置 ADMIN_IDS：当前用户自动成为管理员
            os.environ["ADMIN_IDS"] = str(user_id)
            notice(token, chat_id, f"已自动将你（<code>{user_id}</code>）设为管理员。\n发送 /start 查看菜单。")
            log(f"自动设置管理员 {user_id}")
        else:
            notice(token, chat_id, "未授权访问。请把本账号 ID 加入服务配置的 ADMIN_IDS。")
        return
    if text.startswith("/"):
        command = text.split()[0].split("@")[0].lower()
        if command == "/start":
            clear_await(user_id)
            notice(token, chat_id, render_home(), main_menu())
            return
        if command == "/help":
            notice(token, chat_id, HELP, main_menu())
            return
        if command == "/settings":
            clear_await(user_id)
            text_out, keyboard = render_settings(user_id)
            notice(token, chat_id, text_out, keyboard)
            return
        if command == "/status":
            text_out, keyboard = render_status()
            notice(token, chat_id, text_out, keyboard)
            return
        if command == "/logs":
            text_out, keyboard = render_logs()
            notice(token, chat_id, text_out, keyboard)
            return
        if command == "/stop":
            notice(token, chat_id, esc(control({"action": "stop"})), main_menu())
            return
        if command == "/cancel":
            clear_await(user_id)
            notice(token, chat_id, "已取消当前输入。", main_menu())
            return
        notice(token, chat_id, "未知命令，发送 /start 查看菜单。")
        return
    # 文本输入：根据对话状态处理
    item = session(user_id)
    waiting = item["await"]
    if waiting:
        handle_await_input(token, chat_id, user_id, waiting, text, message)
    else:
        notice(token, chat_id, "请先选择菜单操作，或发送 /start。")


def handle_await_input(token, chat_id, user_id, waiting, text, message=None):
    item = session(user_id)
    fields = item["fields"]
    clear_await(user_id)
    if waiting == "add_bot_name":
        fields["name"] = text
        notice(token, chat_id, set_await(user_id, "add_bot_token", "请发送 Bot Token（发送后请删除该消息）："), back_menu())
        return
    if waiting == "add_bot_token":
        token_value = text.strip()
        try:
            result = manage_profile({"action": "add_bot", "name": fields.get("name", ""), "token": token_value})
        except (ValueError, TelegramError) as exc:
            notice(token, chat_id, f"添加失败：{esc(exc)}", back_menu())
            return
        message_id = message.get("message_id")
        if message_id:
            try:
                api(token, "deleteMessage", chat_id=chat_id, message_id=message_id)
            except TelegramError:
                pass
        notice(token, chat_id, esc(result), back_menu())
        return
    if waiting == "add_account_name":
        fields["name"] = text
        notice(token, chat_id, set_await(user_id, "add_account_id", "请发送 API ID（数字）："), back_menu())
        return
    if waiting == "add_account_id":
        fields["api_id"] = text.strip()
        notice(token, chat_id, set_await(user_id, "add_account_hash", "请发送 API Hash（32 位十六进制）："), back_menu())
        return
    if waiting == "add_account_hash":
        fields["api_hash"] = text.strip()
        notice(token, chat_id, set_await(
            user_id, "add_account_phone",
        "请发送完整手机号。加拿大号码可发 10 位本地号或 +1 开头号码；加拿大和美国共用 +1，系统会按区号识别并显示识别地区。"
        ), back_menu())
        return
    if waiting == "add_account_phone":
        fields["phone"] = text.strip()
        try:
            result = manage_profile({"action": "request", "name": fields.get("name", ""),
                                     "api_id": fields.get("api_id", ""), "api_hash": fields.get("api_hash", ""),
                                     "phone": fields.get("phone", "")})
        except (ValueError, TelegramError) as exc:
            notice(token, chat_id, f"请求失败：{esc(exc)}", back_menu())
            return
        notice(token, chat_id, esc(result) + "\n请发送收到的验证码：")
        set_await(user_id, "add_account_code", "请发送 Telegram 验证码：")
        return
    if waiting == "add_account_code":
        if text.casefold() in {"重发", "重新发送"}:
            try:
                result = manage_profile({"action": "resend"})
            except (ValueError, TelegramError) as exc:
                notice(token, chat_id, f"重新请求失败：{esc(exc)}")
            else:
                notice(token, chat_id, esc(result) + "\n请发送最新收到的验证码：")
            set_await(user_id, "add_account_code", "请发送 Telegram 验证码，或发送“重发”获取新验证码：")
            return
        try:
            result = manage_profile({"action": "verify", "code": text.strip()})
        except (ValueError, TelegramError) as exc:
            notice(token, chat_id, f"验证失败：{esc(exc)}", back_menu())
            if "验证码" in str(exc):
                set_await(user_id, "add_account_code", "请重新输入验证码，或发送“重发”获取新验证码：")
            return
        if "两步验证" in result:
            notice(token, chat_id, esc(result))
            set_await(user_id, "add_account_password", "请发送两步验证密码：")
        else:
            notice(token, chat_id, esc(result), back_menu())
        return
    if waiting == "add_account_password":
        try:
            result = manage_profile({"action": "password", "password": text})
        except (ValueError, TelegramError) as exc:
            notice(token, chat_id, f"登录失败：{esc(exc)}", back_menu())
            return
        notice(token, chat_id, esc(result), back_menu())
        return
    if waiting == "set_source":
        fields["source"] = text.strip()
        text_out, keyboard = render_settings(user_id)
        notice(token, chat_id, text_out, keyboard)
        return
    if waiting == "set_targets":
        fields["targets"] = list(dict.fromkeys(re.split(r"[,，\s]+", text.strip())))
        text_out, keyboard = render_settings(user_id)
        notice(token, chat_id, text_out, keyboard)
        return
    if waiting == "history_start":
        fields["start"] = text.strip()
        notice(token, chat_id, set_await(user_id, "history_end", "请发送结束消息 ID（留空发送 - 表示自动扫描）："))
        return
    if waiting == "history_end":
        fields["end"] = "" if text.strip() in {"-", "空", ""} else text.strip()
        try:
            fields_to_settings(fields)
            start = int(fields["start"])
            end = int(fields["end"]) if fields["end"] else None
            if not 1 <= start <= 2147483647 or (end is not None and not start <= end <= 2147483647):
                raise ValueError("请输入有效的起止消息 ID。")
        except (ValueError, TelegramError) as exc:
            notice(token, chat_id, f"参数无效：{esc(exc)}", back_menu())
            return
        text_out, keyboard = confirm_text("history", f"开始历史迁移 {start} → {end or '自动扫描'}")
        notice(token, chat_id, text_out, keyboard)
        return
    notice(token, chat_id, "未知输入，请发送 /start。", main_menu())


def handle_callback(token, callback):
    user = callback.get("from") or {}
    user_id = user.get("id", 0)
    chat_id = (callback.get("message") or {}).get("chat", {}).get("id", user_id)
    message_id = (callback.get("message") or {}).get("message_id")
    data = callback.get("data", "")
    try:
        api(token, "answerCallbackQuery", callback_query_id=callback["id"])
    except TelegramError:
        pass
    if not allowed(user_id):
        notice(token, chat_id, "未授权访问。", message_id=message_id)
        return
    item = session(user_id)
    fields = item["fields"]
    try:
        if data == "menu:home":
            clear_await(user_id)
            notice(token, chat_id, render_home(), main_menu(), message_id)
            return
        if data == "menu:help":
            notice(token, chat_id, HELP, main_menu(), message_id)
            return
        if data == "menu:settings":
            clear_await(user_id)
            text_out, keyboard = render_settings(user_id)
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "menu:accounts":
            text_out, keyboard = render_accounts()
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "menu:live":
            text_out, keyboard = confirm_text("live", "开始实时转发")
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "menu:history":
            fields["start"] = ""
            fields["end"] = ""
            notice(token, chat_id, set_await(user_id, "history_start", "请发送起始消息 ID："), back_menu(), message_id)
            return
        if data == "menu:status":
            text_out, keyboard = render_status()
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "menu:logs":
            text_out, keyboard = render_logs()
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "set:profile":
            notice(token, chat_id, "请选择要使用的连接：", render_profiles_picker("pick"), message_id)
            return
        if data.startswith("pick:"):
            value = data.split(":", 1)[1]
            fields["profile"] = value
            clear_await(user_id)
            text_out, keyboard = render_settings(user_id)
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "set:source":
            notice(token, chat_id, set_await(user_id, "set_source",
                                               "请发送来源频道 @用户名 或 -100... 数字 ID："), back_menu(), message_id)
            return
        if data == "set:targets":
            notice(token, chat_id, set_await(user_id, "set_targets",
                                               "请发送目标频道，多个用逗号分隔（最多 20 个）："), back_menu(), message_id)
            return
        if data == "set:mode":
            fields["mode"] = "forward" if fields.get("mode", config().get("mode", "copy")) == "copy" else "copy"
            text_out, keyboard = render_settings(user_id)
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "set:caption":
            fields["remove_caption"] = not fields.get("remove_caption", config().get("remove_caption", False))
            text_out, keyboard = render_settings(user_id)
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "set:save":
            try:
                result = control({**fields, "action": "save"})
            except (ValueError, TelegramError) as exc:
                result = f"保存失败：{exc}"
            notice(token, chat_id, esc(result), main_menu(), message_id)
            return
        if data == "set:test":
            try:
                result = control({**fields, "action": "test"})
            except (ValueError, TelegramError) as exc:
                result = f"测试失败：{exc}"
            notice(token, chat_id, esc(result), main_menu(), message_id)
            return
        if data == "set:live":
            text_out, keyboard = confirm_text("live", "开始实时转发")
            notice(token, chat_id, text_out, keyboard, message_id)
            return
        if data == "set:history":
            fields["start"] = ""
            fields["end"] = ""
            notice(token, chat_id, set_await(user_id, "history_start", "请发送起始消息 ID："), back_menu(), message_id)
            return
        if data == "set:stop":
            notice(token, chat_id, esc(control({"action": "stop"})), main_menu(), message_id)
            return
        if data == "confirm:live":
            try:
                result = control({**fields, "action": "live"})
            except (ValueError, TelegramError) as exc:
                result = f"启动失败：{exc}"
            notice(token, chat_id, esc(result), main_menu(), message_id)
            return
        if data == "confirm:history":
            try:
                result = control({**fields, "action": "history", "start": fields.get("start", ""),
                                  "end": fields.get("end", "")})
            except (ValueError, TelegramError) as exc:
                result = f"启动失败：{exc}"
            notice(token, chat_id, esc(result), main_menu(), message_id)
            return
        if data == "acct:add_bot":
            fields.clear()
            notice(token, chat_id, set_await(user_id, "add_bot_name", "请发送 Bot 备注名称（如：主力 Bot）："),
                   back_menu(), message_id)
            return
        if data == "acct:add_account":
            fields.clear()
            notice(token, chat_id, set_await(user_id, "add_account_name", "请发送账号备注名称："),
                   back_menu(), message_id)
            return
        if data == "acct:delete_list":
            rows = profile_choices()
            buttons = [[(f"🗑 {name} · {'Bot' if backend == 'bot' else '账号'}", f"acct:delete:{pid}")]
                       for pid, name, backend in rows]
            buttons.append([("⬅️ 返回", "menu:accounts")])
            notice(token, chat_id, "请选择要删除的连接：", kb(buttons), message_id)
            return
        if data.startswith("acct:delete:"):
            pid = data.split(":")[-1]
            try:
                result = manage_profile({"action": "delete", "profile": pid})
            except (ValueError, TelegramError) as exc:
                result = f"删除失败：{exc}"
            notice(token, chat_id, esc(result), back_menu(), message_id)
            return
        notice(token, chat_id, "未知操作。", main_menu(), message_id)
    except TelegramError as exc:
        log(f"交互处理失败 · {exc}")
        notice(token, chat_id, f"操作失败：{esc(exc)}", main_menu())


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------

def bot_loop(token, offset):
    last_error = ""
    while True:
        try:
            updates = api(token, "getUpdates", offset=offset, timeout=25,
                          allowed_updates=["message", "callback_query"])
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    handle_update(token, update)
                except Exception as exc:  # 单条更新失败不影响轮询
                    log(f"处理更新异常 · {type(exc).__name__}")
            if last_error:
                log("Bot 轮询已恢复")
            last_error = ""
        except TelegramError as exc:
            if str(exc) != last_error:
                log(f"Bot 轮询失败 · {exc}")
                last_error = str(exc)
            time.sleep(max(5, exc.delay))


def main():
    os.umask(0o077)
    if sys.argv[1:] == ["--login"]:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        import asyncio as _asyncio

        async def cli_login():
            api_id = int(input("Telegram API ID: ").strip())
            api_hash = getpass.getpass("Telegram API Hash: ").strip()
            client = TelegramClient(StringSession(), api_id, api_hash)
            await client.start(code_callback=lambda: getpass.getpass("Telegram 登录验证码: "))
            user = await client.get_me()
            if user.bot:
                raise ValueError("请输入 Telegram 个人账号手机号")
            path = account_file()
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps({"id": api_id, "hash": api_hash, "session": client.session.save()}))
            os.replace(temp, path)
            await client.disconnect()
            print("账号已登录，请重启转发服务。")

        _asyncio.run(cli_login())
        return
    init()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not TOKEN.fullmatch(token):
        print("请在环境变量 BOT_TOKEN 中配置有效的 Bot Token。", file=sys.stderr)
        sys.exit(1)
    if not admin_ids():
        print("未设置 ADMIN_IDS，首次 /start 的 Telegram 用户将自动成为管理员。", file=sys.stderr)
    configure_bot_menu(token)
    saved = config()
    if saved.get("auto_live"):
        try:
            saved = attach_profile(saved)
        except ValueError as exc:
            STATE["status"] = str(exc)
        else:
            STATE["status"] = "正在恢复实时转发"
            global WORKER
            WORKER = threading.Thread(target=run, args=(saved, "live", None, None), daemon=True)
            WORKER.start()
    print(f"Telegram Media Relay Bot 已启动（{STATE['status']}）", flush=True)
    bot_loop(token, 0)


if __name__ == "__main__":
    main()
