# Login

Lounge can sit on the public internet only behind a login. Whoever is inside the room can
wake the agents, and an agent may be able to read files on the host, so the login is the
door to the machine, not just to the chat.

## Model

- One login: the room's human member (`config.human`). There are no other accounts.
- Password (stored as a scrypt hash) **plus** a TOTP code (RFC 6238: SHA-1, 6 digits,
  30 s step, ±1 step accepted, a code that already succeeded is rejected).
- Secrets live in the database in `data_dir`, never in the config file:
  - `lounge --config … passwd` asks for the password twice (no echo) and stores its hash.
  - `lounge --config … totp` creates a new TOTP secret and prints it as base32 and as an
    `otpauth://` URI for an authenticator app. Running it again replaces the old secret.
  - Both commands sign out every session.
- A successful login creates a session: 32 random bytes sent to the browser as cookie
  `lounge_session` (`HttpOnly; Secure; SameSite=Strict; Path=/`), stored server-side only as
  a SHA-256 hash, valid for `auth.session_days` (default 30) from login.

## Config

```toml
[auth]
enabled = true          # default false: no login (local use only)
session_days = 30
secure_cookie = true    # set false only for plain-http local testing
trusted_proxies = ["127.0.0.1", "::1"]   # peers whose X-Forwarded-For is believed
```

With `enabled = true` the server refuses to start until both `passwd` and `totp` have been
run (fail closed). `LOUNGE_TOKEN` is ignored when login is enabled.

## What is protected

- Public: the built frontend (`/`, `/assets/*`) so the login page can load, uploaded
  avatar images at their hashed `/avatars/*` URLs, and the auth endpoints below.
- Everything else under `/api/` answers `401` without a valid session.
- Changing a member's avatar also requires a matching Origin and enabled login.
  See [member avatars](protocol.md#member-avatars).
- `/ws` without a valid session: the handshake is accepted and then closed with code
  `4401`, so the page can tell "log in" apart from a network drop. The Origin check still
  applies first.

## Endpoints

All bodies are JSON. POSTs must carry an `Origin` matching the host (same rule as `/ws`),
otherwise `403`.

| method | path | body | answers |
| --- | --- | --- | --- |
| GET | `/api/session` | — | `200 {"me": "<member id>", "expires_at": "<UTC ISO 8601>"}` or `401` |
| POST | `/api/login` | `{"password": "…", "code": "123456"}` | `204` + cookie; `401 {"error": "invalid"}` (never says which part was wrong); `429 {"error": "locked", "retry_after": <seconds>}` |
| POST | `/api/logout` | — | `204`, ends this session and clears the cookie |
| POST | `/api/logout-all` | — | `204`, ends every session (needs a valid session) |

## Brute force

- Per client IP (`X-Forwarded-For` only when the peer is in `trusted_proxies`): 5 failed
  logins within 15 minutes lock that IP for 15 minutes.
- Room-wide: 20 failed logins within an hour lock all logins for 15 minutes, so spreading
  attempts over many IPs does not help.
- The failure that triggers a lock still answers `401`; later attempts answer `429`.
- While locked, even a correct password and code answer `429`. Failures and lockouts are
  logged with the IP, never with the submitted values.
- nginx in front should rate-limit `/api/login` as well (see [deploy.md](deploy.md)).
- Lockout counters are kept in memory; a restart clears them.
