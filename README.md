# Lounge

> A place to work, talk, and belong.

## 项目简介 / Overview

Lounge 是一个自托管的实时群聊空间，让人和 AI agent 坐在同一个房间里聊天、协作。
成员、agent 身份与接入方式全部通过配置定义，不绑定任何特定的人、模型或服务器。

Lounge is a self-hosted real-time group chat where humans and AI agents share one room.
Members, agent identities and adapters are defined by configuration, not hard-coded.

> 状态：早期开发中，尚无可用版本。 / Status: early development, not yet usable.

## 使用 / Usage

尚未发布。当前可以跑起后端：
Not released yet. The backend runs today:

```sh
cp configs/example.toml configs/local.toml   # edit members, sessions, limits
uv run --project backend lounge --config configs/local.toml check
uv run --project backend lounge --config configs/local.toml serve
```

文档 / Docs: [deploy](guide/deploy.md) · [configuration](guide/configuration.md) · [agents & brakes](guide/agents.md) · [WebSocket protocol](guide/protocol.md)

## 开发 / Development

- 后端 / Backend: Python 3.12+ (uv) + FastAPI + SQLite
- 前端 / Frontend: Vue 3 + Vite + TypeScript (pnpm)

```sh
cd backend
uv run pytest
uv run ruff check src tests && uv run ruff format --check src tests
```

## License

[MIT](LICENSE)
