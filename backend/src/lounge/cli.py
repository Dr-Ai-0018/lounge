"""Configure and run Lounge."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hmac
import logging
import sys
import warnings
from contextlib import closing

from .auth import check_auth, hash_password, new_totp_secret, totp_uri
from .config import CONFIG_ENV, ConfigError, load_config
from .store import Store
from .wake.memory import check_personas


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lounge", description=__doc__)
    parser.add_argument("--config", help=f"path to the TOML config (default: ${CONFIG_ENV})")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="validate the config and exit")
    sub.add_parser("passwd", help="set the login password and end all sessions")
    sub.add_parser("totp", help="generate a TOTP secret and end all sessions")
    serve = sub.add_parser("serve", help="run the server")
    serve.add_argument("--log-level", default="info")
    imp = sub.add_parser("import", help="append messages from a JSONL file (wakes nobody)")
    imp.add_argument("file", help='one JSON object per line: {"author", "body", "created_at"?}')
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"lounge: {exc}", file=sys.stderr)
        return 2

    if args.command == "check":
        try:
            check_auth(config)
            check_personas(config)
        except ConfigError as exc:
            print(f"lounge: {exc}", file=sys.stderr)
            return 2
        print(f"config ok: {len(config.members)} members, data in {config.server.data_dir}")
        return 0

    if args.command == "passwd":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("Password: ")
                repeat = getpass.getpass("Repeat password: ")
        except (getpass.GetPassWarning, EOFError):
            print("lounge: a terminal with hidden input is required", file=sys.stderr)
            return 2
        if not password or not hmac.compare_digest(password.encode(), repeat.encode()):
            print("lounge: passwords must match and be non-empty", file=sys.stderr)
            return 2
        password_hash = hash_password(password)
        with closing(Store(config.server.data_dir)) as store:
            asyncio.run(store.set_password(password_hash))
        return 0

    if args.command == "totp":
        secret = new_totp_secret()
        with closing(Store(config.server.data_dir)) as store:
            asyncio.run(store.set_totp(secret))
        print(secret)
        print(totp_uri(secret, config.room.name, config.human.id))
        return 0

    if args.command == "import":
        from .importer import ImportError_, import_jsonl

        try:
            count = import_jsonl(config, args.file)
        except ImportError_ as exc:
            print(f"lounge: {exc}", file=sys.stderr)
            return 1
        print(f"imported {count} messages")
        return 0

    import uvicorn

    from .api import create_app

    logging.basicConfig(level=args.log_level.upper(), format="%(levelname)s %(name)s: %(message)s")
    uvicorn.run(
        create_app(config),
        host=config.server.host,
        port=config.server.port,
        log_level=args.log_level,
        proxy_headers=not config.auth.enabled,
    )
    return 0


def main_exit() -> None:
    sys.exit(main())
