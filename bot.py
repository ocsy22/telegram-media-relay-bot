#!/usr/bin/env python3
"""Telegram bot interface for the media relay service."""
import html
import getpass
import json
import os
import re
import sys
import threading
import time
import relay_core as core
from relay_core import (
    PROGRESS,
    STATE,
    TOKEN,
    TelegramError,
    account_file,
    api,
    attach_profile,
    config,
    control,
    database,
    init,
    log,
    manage_profile,
    profile_choices,
)

BUILD = "2.0.0"
SESSIONS = {}
FLOW_TTL = 300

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
            core.WORKER = threading.Thread(target=core.run, args=(saved, "live", None, None), daemon=True)
            core.WORKER.start()
    print(f"Telegram Media Relay Bot v{BUILD} 已启动（{STATE['status']}）", flush=True)
    bot_loop(token, 0)


if __name__ == "__main__":
    main()
