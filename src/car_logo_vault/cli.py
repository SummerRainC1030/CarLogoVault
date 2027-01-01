"""Command line entry point for batch crawls and maintenance."""

from __future__ import annotations

import argparse
import json

from .config import load_all_sites, load_site_config
from .crawl import crawl_site
from .db import get_stats, init_db
from .models import Paths
from .web import create_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="car-logo-vault", description="Official logo database")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Initialize the SQLite database")
    crawl = sub.add_parser("crawl", help="Run a compliant crawl for one or all sites")
    crawl.add_argument("site", nargs="?", help="Site slug (omit for all configured sites)")
    crawl.add_argument("--max-pages", type=int, default=None)
    sub.add_parser("stats", help="Print database statistics")
    serve = sub.add_parser("serve", help="Start the local web app")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    paths = Paths.discover()
    conn = init_db(paths)

    if args.command == "init":
        print(f"Database ready: {paths.db_path}")
        return
    if args.command == "stats":
        print(json.dumps(get_stats(conn), indent=2, ensure_ascii=False))
        return
    if args.command == "serve":
        import uvicorn

        uvicorn.run(create_app(paths, conn), host=args.host, port=args.port)
        return
    if args.command == "crawl":
        if args.site:
            cfg = load_site_config(paths.config_dir / "sites" / f"{args.site}.yaml")
            sites = [cfg]
        else:
            sites = load_all_sites(paths.config_dir)
        for cfg in sites:
            result = crawl_site(conn, paths, cfg, max_pages=args.max_pages)
            print(json.dumps(result, ensure_ascii=False))
        return


if __name__ == "__main__":
    main()
