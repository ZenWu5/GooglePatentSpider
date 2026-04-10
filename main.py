from __future__ import annotations

import argparse
from pathlib import Path

from src.scrape import (
    PatentClient,
    PatentParser,
    PatentRunner,
    build_task,
    load_failure_tasks,
    load_google_patents_csv,
    load_lines_file,
    parse_mode_spec,
)
from src.search import default_search_output_path, download_search_results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Google Patents CSV downloader and scraper.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    search_parser = subparsers.add_parser("search", help="Download a Google Patents CSV export.")
    search_parser.add_argument("--query", "-q", required=True, help="Search query for Google Patents.")
    search_parser.add_argument("--output", "-o", help="Path to write the downloaded CSV.")

    scrape_parser = subparsers.add_parser("scrape", help="Scrape patents from a Google Patents CSV export.")
    scrape_parser.add_argument("--input", "-i", required=True, help="Path to the Google Patents CSV export.")
    scrape_parser.add_argument("--output", "-o", required=True, help="Path to the SQLite output database.")
    scrape_parser.add_argument(
        "--mode",
        "-m",
        default="content",
        help="Comma-separated export groups. Default: content. Available: content,dates,parties,classification,citations,legal,full.",
    )
    scrape_parser.add_argument("--workers", "-w", type=int, default=100, help="Number of concurrent scraping workers.")
    scrape_parser.add_argument("--no-resume", action="store_true", help="Disable resume mode.")
    scrape_parser.add_argument(
        "--failures-only",
        action="store_true",
        help="Ignore CSV input and rerun every patent currently recorded in the failures table.",
    )
    scrape_parser.add_argument("--proxy-file", help="Path to a proxy list file, one proxy URL per line.")
    scrape_parser.add_argument("--user-agent-file", help="Path to a User-Agent list file, one value per line.")
    scrape_parser.add_argument(
        "--min-delay",
        type=float,
        default=0.0,
        help="Minimum delay in seconds between requests made by the same worker thread.",
    )

    return parser


def run_search(args: argparse.Namespace) -> None:
    output_path = Path(args.output) if args.output else default_search_output_path()
    saved_path = download_search_results(args.query, output_path, timeout=20.0)
    print(f"Saved CSV to {saved_path}")


def run_scrape(args: argparse.Namespace) -> None:
    output_path = Path(args.output)
    if args.failures_only:
        tasks = load_failure_tasks(output_path)
    else:
        rows = load_google_patents_csv(args.input)
        tasks = [build_task(row) for row in rows]
    selected_modes = parse_mode_spec(args.mode)
    proxies = load_lines_file(args.proxy_file) if args.proxy_file else None
    user_agents = load_lines_file(args.user_agent_file) if args.user_agent_file else None

    client = PatentClient(
        timeout=12.0,
        retries=2,
        base_delay=0.2,
        jitter=0.05,
        proxies=proxies,
        user_agents=user_agents,
        min_delay=args.min_delay,
    )
    parser = PatentParser(selected_modes=selected_modes, return_abstract=True)
    runner = PatentRunner(
        client=client,
        parser=parser,
        mode="full",
        workers=args.workers,
        resume=False if args.failures_only else not args.no_resume,
    )
    try:
        stats = runner.run(tasks, output_path=output_path)
    except KeyboardInterrupt:
        print("\nStopped.")
        return
    print(
        f"Done. Total: {stats['total']} | Pending: {stats['pending']} | "
        f"Success: {stats['success']} | Failed: {stats['failed']}"
    )


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "search":
        run_search(args)
        return
    if args.command == "scrape":
        run_scrape(args)
        return
    parser.error(f"Unknown command: {args.command}")


if __name__ == "__main__":
    main()
