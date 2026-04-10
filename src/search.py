from __future__ import annotations

from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import requests
from requests import Session
from requests.exceptions import RequestException

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

GOOGLE_PATENTS_HOST = "patents.google.com"
GOOGLE_PATENTS_QUERY_ENDPOINT = f"https://{GOOGLE_PATENTS_HOST}/xhr/query"


def default_search_output_path(now: datetime | None = None) -> Path:
    timestamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return Path("search_output") / f"gp-search-{timestamp}.csv"


def build_query_download_url(query: str) -> str:
    encoded = urlencode({"url": f"q={query}", "exp": "", "download": "true"})
    return f"{GOOGLE_PATENTS_QUERY_ENDPOINT}?{encoded}"


def download_search_results(
    query: str,
    output_path: Path,
    timeout: float = 20.0,
    session: Session | None = None,
) -> Path:
    active_session = session or requests.Session()
    active_session.headers.update(DEFAULT_HEADERS)
    response = active_session.get(
        GOOGLE_PATENTS_QUERY_ENDPOINT,
        params={"url": f"q={query}", "exp": "", "download": "true"},
        timeout=timeout,
    )
    try:
        response.raise_for_status()
    except RequestException as exc:
        message = f"Failed to download Google Patents CSV: {exc}"
        raise RuntimeError(message) from exc

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(response.content)
    return output_path
