"""Command line entry point: `lounge serve` and `lounge check`."""

from __future__ import annotations

import argparse
import logging
import sys

from .config import CONFIG_ENV, ConfigError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lounge", description=__doc__)
    parser.add_argument("--config", help=f"path to the TOML config (default: ${CONFIG_ENV})")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="validate the config and exit")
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
        print(f"config ok: {len(config.members)} members, data in {config.server.data_dir}")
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
    )
    return 0


def main_exit() -> None:
    sys.exit(main())
