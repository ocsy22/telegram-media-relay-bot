# TG 频道媒体组转发 Bot（纯 Bot 版）

把 [telegram-media-relay](https://github.com/ocsy22/telegram-media-relay) 的网页后台改造成**纯 Telegram Bot 操作**的版本：不需要 Web 页面、不需要开放端口、不需要浏览器，直接在 Telegram 对话里点按钮完成全部操作。

功能与原版一致：

- 支持 **Bot API** 与 **Telegram 个人账号**（Telethon）两种连接
- 一个源频道 → 最多 **20 个**目标频道
- **实时转发**：监听源频道新消息，相册短暂缓冲后按消息 ID 整批提交；支持重启后恢复
- **历史迁移**：按起止消息 ID 区间复制，支持自动扫描
- 转发方式：**无引用复制** / **带引用转发**，可清除媒体说明
- 多连接管理（多个 Bot / 账号），频道权限校验、限流重试、进度与日志

与原版相比的变化：Web 页面与 HTTP 后台移除，所有菜单/表单/确认/日志都在 Bot 对话中完成；服务只做 Telegram 长轮询出站连接，不监听任何端口。

## 一键部署（Ubuntu 22.04+）

在 Ubuntu 的 root 终端粘贴：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/ocsy22/telegram-media-relay-bot/main/deploy.sh)
```

脚本会依次提示：

1. **管理 Bot 的 Token**：在 [@BotFather](https://t.me/BotFather) 用 `/newbot` 创建，或复用已有 Bot。每个 Token 只能有一个轮询实例，如果该 Bot 之前跑过 Webhook 服务请先停掉。
2. **管理员 Telegram 数字 ID**（可选）：留空则首次给这个 Bot 发送 `/start` 的账号自动成为管理员。想固定管理员就填自己的数字 ID（可先发给 [@userinfobot](https://t.me/userinfobot) 查询）。

部署完成后打开你的管理 Bot 发送 `/start` 即可看到菜单。

重复部署会保留配置；要更换 Token 或管理员，执行时加参数：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/ocsy22/telegram-media-relay-bot/main/deploy.sh) --configure
```

### 更新已有部署

在 Ubuntu 的 root 终端重新运行安装脚本，会更新程序、安装所需依赖并重启服务；现有 Token、管理员设置和转发数据会保留：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/ocsy22/telegram-media-relay-bot/main/deploy.sh)
```

常用运维命令：

```bash
journalctl -u telegram-media-relay-bot -f     # 查看服务日志
systemctl status telegram-media-relay-bot     # 查看服务状态
systemctl restart telegram-media-relay-bot    # 重启服务
```

数据保存在 `/var/lib/telegram-media-relay-bot/relay.sqlite3`，账号配置在 `/etc/telegram-media-relay-bot/service.env`。

## Bot 菜单说明

| 菜单 | 作用 |
|------|------|
| 📋 转发设置 | 选择连接、设置来源/目标频道、切换复制/引用、清除媒体说明、保存、测试连接、开始实时转发、进入历史迁移 |
| 👥 账号管理 | 添加 Bot（填备注 + Token，自动验证）、添加 Telegram 账号（API ID / Hash / 手机号 / 验证码 / 两步验证）、删除连接 |
| ▶️ 实时转发 | 确认后开始实时转发，状态与进度可在「运行状态」查看 |
| 🕘 历史迁移 | 依次输入起始、结束消息 ID（结束留空发送 `-` 表示自动扫描），确认后执行 |
| 📊 运行状态 | 当前状态、身份、已处理/已发送数量；可刷新或停止任务 |
| 📜 运行日志 | 最近 30 条运行记录 |

Bot 启动时会自动注册 Telegram 菜单按钮和命令。命令：`/start` 主菜单 · `/settings` 转发设置 · `/status` 运行状态 · `/logs` 日志 · `/stop` 停止任务 · `/cancel` 取消当前输入 · `/help` 帮助。验证码过期或输错时可重新输入，发送“重发”可获取新验证码；验证时请使用最新一条 Telegram 登录消息中的验证码。

## 配置步骤

1. 在 [@BotFather](https://t.me/BotFather) 创建 Bot，把它加入**源频道**，并在每个**目标频道**授予发帖权限。每个 Token 只运行一个轮询实例。
2. Bot 对话中打开「账号管理」→「添加 Bot」，填备注和 Token 保存。想用个人账号转发就选「添加 Telegram 账号」，先在 [my.telegram.org/apps](https://my.telegram.org/apps) 获取 API ID 与 API Hash，再按提示输入手机号、验证码（和两步验证密码）。加拿大和美国共用 `+1` 国家代码；输入完整 `+1` 号码时按区号解析，输入加拿大本地 10 位号码时按加拿大解析。可以输入空格、括号或连字符，程序会规范化后显示识别地区，再提交登录。
3. 回到「转发设置」选择连接，填写来源频道和目标频道。频道用 `@用户名` 或 `-100...` 数字 ID，多个目标用逗号分隔。点「测试连接」核对权限，再「保存配置」。
4. 实时转发选好复制/带引用后点「开始实时转发」，随后确认。相册短暂缓冲，按消息 ID 排序后整批提交；实时任务在服务重启后恢复。
5. 历史迁移先停止实时任务，再点「历史迁移」填写起止消息 ID。历史使用无引用复制，建议选在相册边界外的完整区间；省略结束 ID 时，连续 300 个 ID 没有可复制消息即停止，遇到大段删除请填明确的结束 ID。手动重新运行历史任务会再次复制所选范围。

## 安全与限制

- 只有 `ADMIN_IDS` 中的 Telegram 用户能操作 Bot；未授权用户会被拒绝。
- 服务只发起出站长轮询（`getUpdates`），**不监听端口**，无需放行防火墙。
- 若运行日志仍显示网络连接失败，日志会附带 DNS、TLS 或超时原因；请检查服务器到 Telegram 的出站 HTTPS 连接。状态查询和菜单注册会有限重试；发送消息不会自动重放，避免网络中断时重复发送。
- 在 Telegram 里输入的 Bot Token、API Hash、两步验证密码会留在对话记录中，建议使用后删除对应消息（Bot 会自动尝试删除收到的 Token 消息）。
- Bot API 不提供按频道读取完整历史的接口；历史功能向 Telegram 提交指定 ID 范围，不会绕过受保护内容（`noforwards`）的限制。
- 实时任务会保存已接收更新和各目标进度；若进程恰好在 Telegram 成功处理请求后、写入本地进度前退出，重启后可能重复发送该批次。

## 本地运行（可选）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export BOT_TOKEN=123456:ABC...
export ADMIN_IDS=你的数字ID
python bot.py
```

## 一键卸载

在 Ubuntu 的 root 终端运行下列命令。保留配置、日志和待发送记录：

```bash
systemctl disable --now telegram-media-relay-bot.service && rm -f -- /etc/systemd/system/telegram-media-relay-bot.service /opt/telegram-media-relay-bot/bot.py && systemctl daemon-reload
```
