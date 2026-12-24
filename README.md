# Telegram Media Relay Bot

这是 [telegram-media-relay](https://github.com/ocsy22/telegram-media-relay) 的纯 Bot 重写版。交互与长轮询使用 `python-telegram-bot` 的异步 `Application`；转发核心按原项目整理为独立模块。服务只发起出站连接，不开放 HTTP 管理端口。

## 功能

- 支持 Bot API 和 Telegram 个人账号（Telethon）连接。
- 一个来源频道最多转发到 20 个目标频道。
- 支持实时转发和按消息 ID 区间进行历史迁移。
- 支持无引用复制、带引用转发和清除媒体说明。
- 提供账号管理、频道权限检查、限流等待、任务状态和日志菜单。
- Bot API 长轮询使用长于 Telegram 等待时间的 HTTP 超时；读取请求和菜单配置对短暂网络中断进行有限重试。
- 可选配置 HTTP/SOCKS 代理，供 Bot API 与 Telegram 个人账号登录共用。
- 账号登录支持加拿大本地 10 位号码或完整国际号码；验证码输错或过期可重试，也可发送“重发”取新码。

## Ubuntu 一键部署

Ubuntu 22.04+ 的 root 终端运行：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/ocsy22/telegram-media-relay-bot/main/deploy.sh)
```

首次运行时输入管理 Bot Token、管理员 Telegram 数字 ID 和可选代理 URL。管理员 ID 留空时，首次发送 `/start` 的账号会被写入数据库并成为管理员。部署结束后，在 Telegram 打开管理 Bot 并发送 `/start`。

## 更新已有部署

重新运行同一条部署命令即可拉取 `bot.py` 和 `relay_core.py`、更新依赖并重启服务。已有 Token、管理员设置、账号资料和转发数据库会保留。

如果需要更换管理 Bot Token、管理员 ID 或代理：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/ocsy22/telegram-media-relay-bot/main/deploy.sh) --configure
```

## 设置频道转发

1. 在 [@BotFather](https://t.me/BotFather) 创建管理 Bot，并加入来源频道；目标频道需要授予发帖权限。
2. Bot 菜单点「账号管理」添加 Bot 连接，或添加 Telegram 个人账号。个人账号需先从 [my.telegram.org/apps](https://my.telegram.org/apps) 获取 API ID 和 API Hash。
3. 在「转发设置」选择连接，填写来源频道和目标频道（可用 `@用户名` 或 `-100...` ID），测试权限并保存。
4. 选择实时转发或历史迁移。开放结束 ID 的历史任务在连续 300 个消息 ID 没有可复制内容后停止。

加拿大和美国都使用 `+1`。完整号码按区号解析；加拿大本地号码可直接输入 10 位数字。验证码请求后请使用最新收到的验证码；过期时发送“重发”。

## Bot 菜单与命令

服务启动时会注册 Telegram 菜单按钮：`/start`、`/settings`、`/status`、`/logs`、`/stop`、`/cancel`、`/help`。内联菜单也可完成设置、账号管理、运行状态、日志和任务操作。

## 运维

```bash
systemctl status telegram-media-relay-bot
journalctl -u telegram-media-relay-bot -f
systemctl restart telegram-media-relay-bot
```

数据保存在 `/var/lib/telegram-media-relay-bot/relay.sqlite3`，管理 Bot 配置在 `/etc/telegram-media-relay-bot/service.env`。个人账号登录材料由 systemd credential 提供给服务。

## 网络说明

服务不监听端口。若服务器到 Telegram 的网络不稳定，可部署时输入代理地址，或用 `--configure` 更新代理配置。PTB 负责 Bot API 长轮询和命令交互，转发核心按原项目的逻辑运行；发送操作不会自动重放，避免网络中断时重复发送。

## 文件结构

- `bot.py`：Telegram 菜单、命令和交互。
- `relay_core.py`：基于原项目整理的转发、账号、数据库和任务核心。
- `deploy.sh`：Ubuntu 部署和更新脚本。
- `requirements.txt`：Python 依赖。
- `service.env.example`：配置示例，不含真实凭据。
