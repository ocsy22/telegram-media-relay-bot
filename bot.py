#!/usr/bin/env python3
"""Async Telegram interface for the media relay core."""

import asyncio
import html
import logging
import os
import re
import sys
from urllib.parse import unquote, urlsplit

import relay_core as core
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonCommands, Update
from telegram.error import TelegramError
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler,
                          CommandHandler, ContextTypes, MessageHandler, filters)

BUILD = "3.0.0"
FLOW_TTL = 300
logger = logging.getLogger("relay.bot")


def button(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def main_keyboard():
    return InlineKeyboardMarkup([
        [button("📋 转发设置", "main:settings")],
        [button("👥 账号管理", "main:accounts"), button("▶️ 实时转发", "task:live")],
        [button("🕘 历史迁移", "task:history"), button("📊 运行状态", "main:status")],
        [button("📜 运行日志", "main:logs"), button("❓ 使用帮助", "main:help")],
    ])


def back_keyboard(target="main:home"):
    return InlineKeyboardMarkup([[button("⬅️ 返回", target)]])


def escaped(value):
    return html.escape(str(value), quote=True)


def configured_admins():
    values = {int(x) for x in re.split(r"[,\s]+", os.getenv("ADMIN_IDS", "").strip()) if x.isdigit()}
    with core.database() as conn:
        values.update(row[0] for row in conn.execute("SELECT user_id FROM admins"))
    return values


async def authorize(update: Update, bootstrap=False):
    user = update.effective_user
    if not user:
        return False
    ids = await asyncio.to_thread(configured_admins)
    if not ids and bootstrap:
        def add_first_admin():
            with core.database() as conn:
                conn.execute("INSERT OR IGNORE INTO admins(user_id) VALUES (?)", (user.id,))
        await asyncio.to_thread(add_first_admin)
        return True
    if user.id in ids:
        return True
    message = update.effective_message
    if message:
        await message.reply_text("未授权访问。请联系 Bot 管理员。")
    return False


async def present(update: Update, text, keyboard=None):
    query = update.callback_query
    if query:
        await query.answer()
        try:
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode="HTML",
                                         disable_web_page_preview=True)
            return
        except TelegramError as exc:
            if "message is not modified" in str(exc).lower():
                return
            if query.message:
                await query.message.reply_text(text, reply_markup=keyboard, parse_mode="HTML",
                                               disable_web_page_preview=True)
                return
            raise
    if update.effective_message:
        await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode="HTML",
                                                  disable_web_page_preview=True)


async def register_bot_menu(application: Application):
    try:
        await application.bot.set_my_commands([
            BotCommand("start", "打开主菜单"),
            BotCommand("settings", "转发设置"),
            BotCommand("status", "查看运行状态"),
            BotCommand("logs", "查看运行日志"),
            BotCommand("stop", "停止当前任务"),
            BotCommand("cancel", "取消当前输入"),
            BotCommand("help", "使用帮助"),
        ])
        await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        await asyncio.to_thread(core.log, "Bot 命令菜单已注册")
    except Exception as exc:
        logger.exception("menu registration failed")
        await asyncio.to_thread(core.log, f"Bot 菜单注册失败 · {type(exc).__name__}: {exc}")


def draft_for(context):
    draft = context.user_data.get("draft")
    if draft is None:
        saved = core.config()
        draft = {
            "profile": str(saved.get("profile", "")),
            "source": saved.get("source", ""),
            "targets": list(saved.get("targets", [])),
            "mode": saved.get("mode", "copy"),
            "remove_caption": bool(saved.get("remove_caption", False)),
        }
        context.user_data["draft"] = draft
    return draft


def draft_fields(draft, action):
    return {
        "action": action,
        "profile": str(draft.get("profile", "")),
        "source": str(draft.get("source", "")),
        "targets": ",".join(draft.get("targets", [])),
        "mode": draft.get("mode", "copy"),
        "remove_caption": "on" if draft.get("remove_caption") else "",
    }


async def show_home(update):
    text = (f"<b>Telegram Media Relay</b> · v{BUILD}\n"
            f"状态：{escaped(core.STATE['status'])}\n\n请选择操作：")
    await present(update, text, main_keyboard())


def profile_label(draft):
    selected = str(draft.get("profile", ""))
    if selected == "legacy":
        return "原有终端账号"
    for pid, name, backend in core.profile_choices():
        if str(pid) == selected:
            return f"{name} · {'Bot' if backend == 'bot' else '账号'}"
    return "未选择"


def settings_markup():
    return InlineKeyboardMarkup([
        [button("🔗 选择连接", "settings:profiles"), button("📡 设置来源", "settings:source")],
        [button("🎯 设置目标", "settings:targets"), button("🔀 切换方式", "settings:mode")],
        [button("🧹 清除说明：开/关", "settings:caption")],
        [button("✅ 保存", "settings:save"), button("🔍 测试", "settings:test")],
        [button("▶️ 实时转发", "task:live"), button("🕘 历史迁移", "task:history")],
        [button("⬅️ 主菜单", "main:home")],
    ])


async def show_settings(update, context):
    draft = draft_for(context)
    mode = "无引用复制" if draft["mode"] == "copy" else "带引用转发"
    targets = ", ".join(draft["targets"]) if draft["targets"] else "未设置"
    text = ("<b>转发设置</b>\n"
            f"连接：{escaped(profile_label(draft))}\n"
            f"来源频道：{escaped(draft['source'] or '未设置')}\n"
            f"目标频道：{escaped(targets)}\n"
            f"转发方式：{escaped(mode)}\n"
            f"清除媒体说明：{'是' if draft['remove_caption'] else '否'}")
    await present(update, text, settings_markup())


async def show_profiles(update, context):
    draft = draft_for(context)
    rows = [[button(f"{name} · {'Bot' if backend == 'bot' else '账号'}", f"profile:{pid}")]
            for pid, name, backend in await asyncio.to_thread(core.profile_choices)]
    if core.account_file().is_file() and core.account_file().stat().st_size:
        rows.append([button("原有终端账号", "profile:legacy")])
    rows.append([button("⬅️ 返回设置", "main:settings")])
    text = "请选择此转发任务使用的连接：" if rows else "还没有账号连接，请先到「账号管理」添加。"
    await present(update, text, InlineKeyboardMarkup(rows))


async def show_accounts(update):
    profiles = await asyncio.to_thread(core.profile_choices)
    rows = [[button("➕ 添加 Bot", "account:add_bot")],
            [button("👤 添加 Telegram 账号", "account:add_user")]]
    rows.extend([[button(f"🗑 删除：{name}", f"account:delete:{pid}")]
                 for pid, name, _backend in profiles])
    rows.append([button("⬅️ 主菜单", "main:home")])
    await present(update, "<b>账号管理</b>\n选择添加或删除连接：", InlineKeyboardMarkup(rows))


async def show_status(update):
    total = core.PROGRESS.get("total")
    processed = core.PROGRESS.get("processed", 0)
    sent = core.PROGRESS.get("sent", 0)
    await present(update, (f"<b>运行状态</b>\n{escaped(core.STATE['status'])}\n"
                           f"已处理：{processed}{' / ' + str(total) if total is not None else ''}\n"
                           f"已发送：{sent}"),
                  InlineKeyboardMarkup([[button("⏹ 停止任务", "task:stop")],
                                        [button("⬅️ 主菜单", "main:home")]]))


async def show_logs(update):
    def rows():
        with core.database() as conn:
            return conn.execute("SELECT at, detail FROM events ORDER BY id DESC LIMIT 25").fetchall()
    entries = await asyncio.to_thread(rows)
    text = "<b>最近运行日志</b>\n" + ("\n".join(
        f"<code>{escaped(at)}</code> {escaped(detail)}" for at, detail in entries) or "暂无日志。")
    await present(update, text[:3900], back_keyboard())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    was_unconfigured = not await asyncio.to_thread(configured_admins)
    if not await authorize(update, bootstrap=True):
        return
    note = "已将你绑定为管理员。\n" if was_unconfigured else ""
    await present(update, note + f"<b>Telegram Media Relay</b> · v{BUILD}\n请选择操作：", main_keyboard())


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await authorize(update):
        await show_settings(update, context)


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await authorize(update):
        await show_status(update)


async def logs_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await authorize(update):
        await show_logs(update)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await authorize(update):
        await present(update, "<b>使用帮助</b>\n在转发设置中选连接、设置来源和目标，再启动实时转发或历史迁移。\n频道需先把 Bot/个人账号加入来源，并给目标账号发帖权限。", back_keyboard())


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return
    if context.user_data.get("flow", "").startswith("account_"):
        await asyncio.to_thread(core.manage_profile, {"action": "cancel"})
    context.user_data.pop("flow", None)
    context.user_data.pop("account", None)
    if update.effective_message:
        await update.effective_message.reply_text("已取消当前输入。", reply_markup=main_keyboard())


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return
    result = await asyncio.to_thread(core.control, {"action": "stop"})
    await present(update, escaped(result), main_keyboard())


async def resend_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return
    if context.user_data.get("flow") != "account_code":
        await update.effective_message.reply_text("当前没有等待验证码的登录。")
        return
    try:
        result = await asyncio.to_thread(core.manage_profile, {"action": "resend"})
    except Exception as exc:
        await update.effective_message.reply_text(f"重新请求失败：{escaped(exc)}")
    else:
        await update.effective_message.reply_text(f"{escaped(result)}\n请使用最新收到的验证码。")


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return
    query = update.callback_query
    data = query.data or ""
    if data == "main:home":
        await show_home(update)
    elif data == "main:settings":
        await show_settings(update, context)
    elif data == "main:accounts":
        await show_accounts(update)
    elif data == "main:status":
        await show_status(update)
    elif data == "main:logs":
        await show_logs(update)
    elif data == "main:help":
        await help_command(update, context)
    elif data == "settings:profiles":
        await show_profiles(update, context)
    elif data.startswith("profile:"):
        draft_for(context)["profile"] = data.split(":", 1)[1]
        await show_settings(update, context)
    elif data == "settings:source":
        context.user_data["flow"] = "set_source"
        await present(update, "发送来源频道 @用户名 或 -100... 数字 ID：", back_keyboard("main:settings"))
    elif data == "settings:targets":
        context.user_data["flow"] = "set_targets"
        await present(update, "发送目标频道，多个频道用逗号分隔（最多 20 个）：", back_keyboard("main:settings"))
    elif data == "settings:mode":
        draft = draft_for(context)
        draft["mode"] = "forward" if draft["mode"] == "copy" else "copy"
        await show_settings(update, context)
    elif data == "settings:caption":
        draft = draft_for(context)
        draft["remove_caption"] = not draft["remove_caption"]
        await show_settings(update, context)
    elif data in {"settings:save", "settings:test"}:
        action = "save" if data.endswith("save") else "test"
        try:
            result = await asyncio.to_thread(core.control, draft_fields(draft_for(context), action))
        except Exception as exc:
            result = f"操作失败：{exc}"
        await present(update, escaped(result), settings_markup())
    elif data == "task:live":
        await present(update, "⚠️ 确认开始实时转发？", InlineKeyboardMarkup([
            [button("✅ 确认", "task:confirm_live"), button("取消", "main:home")]]))
    elif data == "task:confirm_live":
        await run_control(update, context, "live")
    elif data == "task:history":
        context.user_data["flow"] = "history_start"
        await present(update, "发送历史迁移起始消息 ID：", back_keyboard("main:home"))
    elif data == "task:confirm_history":
        history = context.user_data.get("history", {})
        fields = draft_fields(draft_for(context), "history")
        fields.update(start=history.get("start", ""), end=history.get("end", ""))
        await run_control(update, context, "history", fields)
    elif data == "task:stop":
        result = await asyncio.to_thread(core.control, {"action": "stop"})
        await present(update, escaped(result), main_keyboard())
    elif data == "account:add_bot":
        context.user_data.update(flow="add_bot_name", account={})
        await present(update, "发送这个 Bot 连接的备注名称：", back_keyboard("main:accounts"))
    elif data == "account:add_user":
        context.user_data.update(flow="account_name", account={})
        await present(update, "发送 Telegram 个人账号连接的备注名称：", back_keyboard("main:accounts"))
    elif data.startswith("account:delete:"):
        profile_id = data.rsplit(":", 1)[1]
        try:
            result = await asyncio.to_thread(core.manage_profile, {"action": "delete", "profile": profile_id})
        except Exception as exc:
            result = f"删除失败：{exc}"
        await present(update, escaped(result), back_keyboard("main:accounts"))
    else:
        await present(update, "无法识别此操作，请重新打开主菜单。", main_keyboard())


async def run_control(update, context, action, fields=None):
    values = fields or draft_fields(draft_for(context), action)
    try:
        result = await asyncio.to_thread(core.control, values)
    except Exception as exc:
        result = f"启动失败：{exc}"
    await present(update, escaped(result), main_keyboard())


async def text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await authorize(update):
        return
    message = update.effective_message
    text = (message.text or "").strip()
    flow = context.user_data.get("flow")
    if not flow:
        await message.reply_text("请发送 /start 打开菜单。", reply_markup=main_keyboard())
        return
    if flow == "set_source":
        draft_for(context)["source"] = text
        context.user_data.pop("flow", None)
        await show_settings(update, context)
    elif flow == "set_targets":
        draft_for(context)["targets"] = list(dict.fromkeys(x for x in re.split(r"[,，\s]+", text) if x))
        context.user_data.pop("flow", None)
        await show_settings(update, context)
    elif flow == "add_bot_name":
        context.user_data["account"]["name"] = text
        context.user_data["flow"] = "add_bot_token"
        await message.reply_text("发送 Bot Token；保存后请撤回你发出的 Token 消息。", reply_markup=back_keyboard("main:accounts"))
    elif flow == "add_bot_token":
        account = context.user_data["account"]
        try:
            result = await asyncio.to_thread(core.manage_profile, {"action": "add_bot", "name": account["name"], "token": text})
        except Exception as exc:
            await message.reply_text(f"添加失败：{escaped(exc)}")
        else:
            context.user_data.pop("flow", None)
            context.user_data.pop("account", None)
            try:
                await message.delete()
            except TelegramError:
                pass
            await message.reply_text(escaped(result), reply_markup=back_keyboard("main:accounts"))
    elif flow in {"account_name", "account_id", "account_hash", "account_phone"}:
        account = context.user_data.setdefault("account", {})
        if flow == "account_name":
            account["name"] = text
            context.user_data["flow"] = "account_id"
            prompt = "发送 Telegram API ID："
        elif flow == "account_id":
            account["api_id"] = text
            context.user_data["flow"] = "account_hash"
            prompt = "发送 Telegram API Hash："
        elif flow == "account_hash":
            account["api_hash"] = text
            context.user_data["flow"] = "account_phone"
            prompt = "发送完整手机号；加拿大可输入 10 位本地号码或 +1 完整号码："
        else:
            account["phone"] = text
            try:
                result = await asyncio.to_thread(core.manage_profile, {
                    "action": "request", "name": account["name"], "api_id": account["api_id"],
                    "api_hash": account["api_hash"], "phone": text})
            except Exception as exc:
                await message.reply_text(f"验证码请求失败：{escaped(exc)}")
                return
            context.user_data["flow"] = "account_code"
            prompt = escaped(result) + "\n发送最新收到的验证码；过期时发“重发”。"
        await message.reply_text(prompt, reply_markup=back_keyboard("main:accounts"))
    elif flow == "account_code":
        if text in {"重发", "重新发送"}:
            await resend_code(update, context)
            return
        try:
            result = await asyncio.to_thread(core.manage_profile, {"action": "verify", "code": text})
        except Exception as exc:
            await message.reply_text(f"验证码验证失败：{escaped(exc)}\n可重新输入，或发送“重发”。")
            return
        if "两步验证" in result:
            context.user_data["flow"] = "account_password"
            await message.reply_text(escaped(result) + "\n发送两步验证密码：")
        else:
            context.user_data.pop("flow", None)
            context.user_data.pop("account", None)
            await message.reply_text(escaped(result), reply_markup=back_keyboard("main:accounts"))
    elif flow == "account_password":
        try:
            result = await asyncio.to_thread(core.manage_profile, {"action": "password", "password": text})
        except Exception as exc:
            await message.reply_text(f"登录失败：{escaped(exc)}")
        else:
            context.user_data.pop("flow", None)
            context.user_data.pop("account", None)
            await message.reply_text(escaped(result), reply_markup=back_keyboard("main:accounts"))
    elif flow == "history_start":
        if not text.isdigit():
            await message.reply_text("请输入数字消息 ID：")
            return
        context.user_data["history"] = {"start": text, "end": ""}
        context.user_data["flow"] = "history_end"
        await message.reply_text("发送结束消息 ID；要自动扫描请发 -：")
    elif flow == "history_end":
        history = context.user_data.setdefault("history", {})
        history["end"] = "" if text == "-" else text
        context.user_data.pop("flow", None)
        await message.reply_text("⚠️ 确认执行历史迁移？", reply_markup=InlineKeyboardMarkup([
            [button("✅ 确认", "task:confirm_history"), button("取消", "main:home")]]))


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    exc = context.error
    logger.exception("unhandled telegram update error", exc_info=exc)
    try:
        await asyncio.to_thread(core.log, f"Bot 更新处理失败 · {type(exc).__name__}: {str(exc)[:180]}")
    except Exception:
        logger.exception("failed to persist bot error")


def build_application(token):
    builder = (ApplicationBuilder().token(token)
               .read_timeout(30).write_timeout(30).connect_timeout(20).pool_timeout(20)
               .get_updates_read_timeout(45).get_updates_write_timeout(20)
               .get_updates_connect_timeout(20).get_updates_pool_timeout(20)
               .post_init(register_bot_menu))
    proxy = os.getenv("TELEGRAM_PROXY", "").strip()
    if proxy:
        builder = builder.proxy(proxy).get_updates_proxy(proxy)
    application = builder.build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("logs", logs_command))
    application.add_handler(CommandHandler("stop", stop_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("resend", resend_code))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CallbackQueryHandler(callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_input))
    application.add_error_handler(error_handler)
    return application


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    core.init()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not core.TOKEN.fullmatch(token):
        raise SystemExit("BOT_TOKEN 未配置或格式无效。")
    proxy = os.getenv("TELEGRAM_PROXY", "").strip()
    if proxy:
        os.environ.setdefault("HTTPS_PROXY", proxy)
        os.environ.setdefault("HTTP_PROXY", proxy)
    logger.info("starting Telegram Media Relay Bot v%s", BUILD)
    application = build_application(token)
    application.run_polling(timeout=25, bootstrap_retries=-1,
                            allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
