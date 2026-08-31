# BZSS Bot Plugin

## 玩家账号绑定

1. 玩家在机器人中发送 `/绑定Steam` 获取六位一次性绑定码。
2. 玩家进入 Squad 服务器后，在游戏聊天中输入机器人返回的 `/bind <绑定码>`。
3. BZSS Panel 使用聊天事件携带的 Steam/EOS 身份完成绑定；绑定码默认十分钟失效且只能使用一次。
4. 绑定后可使用 `/查询我的信息` 获取玩家信息快照，使用 `/解绑` 解除绑定。

不要让玩家直接提交 Steam64 完成绑定。游戏内确认步骤用于证明操作者正在使用对应游戏账号。

## AstrBot

AstrBot 插件模板 / A template plugin for AstrBot plugin feature

> [!NOTE]
> This repo is just a template of [AstrBot](https://github.com/AstrBotDevs/AstrBot) Plugin.
> 
> [AstrBot](https://github.com/AstrBotDevs/AstrBot) is an agentic assistant for both personal and group conversations. It can be deployed across dozens of mainstream instant messaging platforms, including QQ, Telegram, Feishu, DingTalk, Slack, LINE, Discord, Matrix, etc. In addition, it provides a reliable and extensible conversational AI infrastructure for individuals, developers, and teams. Whether you need a personal AI companion, an intelligent customer support agent, an automation assistant, or an enterprise knowledge base, AstrBot enables you to quickly build AI applications directly within your existing messaging workflows.

# Supports

- [AstrBot Repo](https://github.com/AstrBotDevs/AstrBot)
- [AstrBot Plugin Development Docs (Chinese)](https://docs.astrbot.app/dev/star/plugin-new.html)
- [AstrBot Plugin Development Docs (English)](https://docs.astrbot.app/en/dev/star/plugin-new.html)
