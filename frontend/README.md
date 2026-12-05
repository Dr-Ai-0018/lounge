# Lounge frontend

Vue 3 + TypeScript single-page chat UI. No router, component library or web fonts; the only
runtime dependency is Vue.

## Develop

```sh
pnpm install
pnpm dev        # Vite proxies /ws and /api to 127.0.0.1:8790 — run the backend there
pnpm test       # protocol/transport unit tests (node --test)
pnpm build      # vue-tsc type check + production build into dist/
```

The backend serves `dist/` at `/` once built. If the server sets `LOUNGE_TOKEN`, open the
page with `?token=...`; it is passed through to the WebSocket and never stored.

## Behaviour

- Same-origin WebSocket with exponential backoff reconnect (0.5 s → 10 s); every reconnect
  replaces state with the fresh `snapshot`.
- Messages typed while offline are queued and sent after reconnecting. A message that was
  sent but not acknowledged is marked failed for the user to check and retry — never
  replayed automatically.
- Message bodies are rendered as plain text (no HTML); mentions are highlighted.
- Streaming agent replies show as drafts keyed by `run_id`, replaced by the final message.
- Reply/quote, history paging with stable scroll position, @-mention completion (IME-safe),
  typing indicator, presence, light/dark theme, reduced motion, layouts down to 360 px.

## Code map

- `src/lib/protocol.ts` — wire types and frame validation; `socket.ts` — connection,
  reconnect, unsent queue; `presentation.ts` — member colours, excerpts, mention tokens.
- `src/stores/room.ts` — snapshot, history, pending messages, drafts, reply state.
- `src/components/` — Header, MessageList, MessageItem, Composer, TypingBar, MentionPicker.
- `tests/transport.test.mjs` — unit tests. `tests/browser-smoke.js` + `run-browser.mjs` — a
  browser acceptance run against a mocked `/ws` using an existing Playwright install
  (`LOUNGE_PLAYWRIGHT_MODULE` points at it); it installs nothing.
