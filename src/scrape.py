from __future__ import annotations

import asyncio
import csv
import json
import random
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup, NavigableString, Tag

from src.search import DEFAULT_HEADERS, GOOGLE_PATENTS_HOST

RETRYABLE_STATUS_CODES = {403, 429, 500, 502, 503, 504}
RESULT_LINK_COLUMN = "result link"
INLINE_WHITESPACE_RE = re.compile(r"[ \t\r\f\v]+")
EXCESS_BLANK_LINES_RE = re.compile(r"\n\s*\n\s*\n+")
AVAILABLE_SCRAPE_MODES = {
    "content",
    "dates",
    "parties",
    "classification",
    "citations",
    "legal",
    "full",
}
WRITE_BATCH_SIZE = 100
_WRITE_STOP = object()


class Error(Exception):
    """Base class for scraper exceptions."""


class PatentClassError(Error):
    """Raised when the provided patent value has an invalid type."""


class NoPatentsError(Error):
    """Raised when no patents have been queued for scraping."""


@dataclass
class PatentRequestResult:
    ok: bool
    patent: str
    url: str
    soup: BeautifulSoup | None = None
    status_code: int | None = None
    error_type: str = ""
    error_message: str = ""
    attempts: int = 0


def _normalize_whitespace(value: str) -> str:
    # Single-line helper for cheap whitespace cleanup without block reprocessing.
    if not value:
        return ""
    if (
        "\xa0" not in value
        and "\t" not in value
        and "\r" not in value
        and "  " not in value
        and "\n\n\n" not in value
    ):
        return value.strip()
    value = value.replace("\xa0", " ")
    value = INLINE_WHITESPACE_RE.sub(" ", value)
    value = EXCESS_BLANK_LINES_RE.sub("\n\n", value)
    return value.strip()


def _normalize_block_text(value: str) -> str:
    # Returns block-normalized text with line cleanup applied exactly once.
    if not value:
        return ""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    lines = [_normalize_whitespace(line) for line in value.split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines).strip()


def _normalize_joined_text(parts: list[str]) -> str:
    # Callers pass in block-normalized text; this helper only joins non-empty blocks.
    return "\n\n".join(part for part in parts if part)


def _collect_text(node: Tag, parts: list[str], skip_class: str | None) -> None:
    for child in node.children:
        if isinstance(child, NavigableString):
            parts.append(str(child))
        elif isinstance(child, Tag):
            if skip_class and skip_class in child.get("class", []):
                continue
            if child.name == "br":
                parts.append("\n")
            else:
                _collect_text(child, parts, skip_class)


def _readable_node_text(node: Tag | None, strip_google_source: bool = False) -> str:
    if node is None:
        return ""
    parts: list[str] = []
    _collect_text(node, parts, "google-src-text" if strip_google_source else None)
    # HTML-derived text leaves this helper already block-normalized.
    return _normalize_block_text("".join(parts))


def _extract_tag_text(node: Tag | None, selector: str, default: str = "") -> str:
    if node is None:
        return default
    found = node.select_one(selector)
    return _normalize_whitespace(found.get_text()) if found else default


def _extract_texts(nodes: list[Tag]) -> list[str]:
    texts: list[str] = []
    for node in nodes:
        text = _normalize_whitespace(node.get_text())
        if text:
            texts.append(text)
    return texts


def normalize_patent_url(raw_url: str) -> str:
    value = raw_url.strip()
    if not value:
        raise ValueError("Patent URL is empty")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported patent URL: {raw_url}")
    if parsed.netloc != GOOGLE_PATENTS_HOST:
        raise ValueError(f"Unsupported patent host: {raw_url}")

    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0] != "patent":
        raise ValueError(f"Unsupported patent path: {raw_url}")

    patent = parts[1].strip()
    if not patent:
        raise ValueError(f"Could not determine patent number from URL: {raw_url}")
    return f"https://{GOOGLE_PATENTS_HOST}/patent/{patent}/en"


def patent_number_from_url(raw_url: str) -> str:
    normalized_url = normalize_patent_url(raw_url)
    return urlparse(normalized_url).path.split("/")[2]


def parse_mode_spec(mode_spec: str) -> set[str]:
    modes = {part.strip() for part in mode_spec.split(",") if part.strip()}
    if not modes:
        raise ValueError("Mode must not be empty")
    unknown = sorted(modes - AVAILABLE_SCRAPE_MODES)
    if unknown:
        raise ValueError(f"Unknown mode(s): {', '.join(unknown)}")
    if "full" in modes:
        return {"full"}
    return modes


def load_google_patents_csv(input_path: str) -> list[str]:
    path = Path(input_path)
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")
    if path.suffix.lower() != ".csv":
        raise ValueError("Scrape input must be a Google Patents CSV export")

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            next(reader)
        except StopIteration as exc:
            raise ValueError(f"CSV is empty: {input_path}") from exc
        try:
            headers = next(reader)
        except StopIteration as exc:
            raise ValueError(f"CSV is missing header row: {input_path}") from exc

        missing_columns = [column for column in (RESULT_LINK_COLUMN,) if column not in headers]
        if missing_columns:
            missing = ", ".join(f"'{column}'" for column in missing_columns)
            raise ValueError(f"CSV must contain {missing}: {input_path}")

        link_index = headers.index(RESULT_LINK_COLUMN)
        results: list[str] = []
        for row in reader:
            if len(row) > link_index:
                raw_url = row[link_index].strip()
                if raw_url:
                    results.append(raw_url)
    return results


def load_lines_file(path: str) -> list[str]:
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {path}")

    lines: list[str] = []
    with file_path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            lines.append(line)

    if not lines:
        raise ValueError(f"File contains no usable entries: {path}")
    return lines


def build_task(raw_input: str) -> dict[str, Any]:
    normalized_url = normalize_patent_url(raw_input)
    patent = urlparse(normalized_url).path.split("/")[2]
    return {
        "source_url": raw_input.strip(),
        "patent": patent,
        "normalized_input": normalized_url,
        "candidate_urls": [normalized_url],
    }


def load_failure_tasks(db_path: str | Path) -> list[dict[str, Any]]:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"Output database not found: {path}")

    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            """
            SELECT patent, normalized_input, resolved_url, record_json
            FROM failures
            ORDER BY patent
            """
        ).fetchall()

    tasks: list[dict[str, Any]] = []
    for patent, normalized_input, resolved_url, record_json in rows:
        source_url = ""
        candidate_urls: list[str] = []
        if record_json:
            try:
                record = json.loads(record_json)
            except json.JSONDecodeError:
                record = {}
            source_url = str(record.get("source_url") or "")

        for candidate in (normalized_input, resolved_url, source_url):
            if isinstance(candidate, str):
                candidate = candidate.strip()
            else:
                candidate = ""
            if candidate and candidate not in candidate_urls:
                candidate_urls.append(candidate)

        if not candidate_urls:
            raise ValueError(f"Failure record for patent '{patent}' does not contain a reusable URL")

        normalized_candidate = normalize_patent_url(candidate_urls[0])
        tasks.append(
            {
                "source_url": source_url or candidate_urls[0],
                "patent": patent or urlparse(normalized_candidate).path.split("/")[2],
                "normalized_input": normalized_candidate,
                "candidate_urls": candidate_urls,
            }
        )
    return tasks


class PatentClient:
    def __init__(
        self,
        timeout: float = 12.0,
        retries: int = 2,
        base_delay: float = 0.2,
        jitter: float = 0.05,
        proxies: list[str] | None = None,
        user_agents: list[str] | None = None,
        min_delay: float = 0.0,
        respect_retry_after: bool = True,
        session: aiohttp.ClientSession | Any | None = None,
    ) -> None:
        if min_delay < 0:
            raise ValueError("min_delay must be >= 0")
        self.timeout = timeout
        self.retries = retries
        self.base_delay = base_delay
        self.jitter = jitter
        self.proxies = list(proxies or [])
        self.user_agents = list(user_agents or [])
        self.min_delay = min_delay
        self.respect_retry_after = respect_retry_after
        self._session = session
        self._owns_session = session is None
        self._selection_lock = asyncio.Lock()
        self._delay_lock = asyncio.Lock()
        self._proxy_index = 0
        self._user_agent_index = 0
        self._last_request_at: float | None = None
        self._stop_event = asyncio.Event()

    def set_stop_event(self, stop_event: asyncio.Event | None) -> None:
        self._stop_event = stop_event or asyncio.Event()

    async def open(self) -> None:
        if self._session is not None:
            return
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        self._session = aiohttp.ClientSession(headers=dict(DEFAULT_HEADERS), timeout=timeout, trust_env=False)
        self._owns_session = True

    async def close(self) -> None:
        if self._session is None or not self._owns_session:
            return
        await self._session.close()
        self._session = None

    async def _ensure_session(self) -> aiohttp.ClientSession | Any:
        if self._session is None:
            await self.open()
        if self._session is None:
            raise RuntimeError("HTTP session is not available")
        return self._session

    async def _next_proxy(self) -> str | None:
        if not self.proxies:
            return None
        async with self._selection_lock:
            proxy_url = self.proxies[self._proxy_index]
            self._proxy_index = (self._proxy_index + 1) % len(self.proxies)
            return proxy_url

    async def _next_user_agent(self) -> str | None:
        if not self.user_agents:
            return None
        async with self._selection_lock:
            user_agent = self.user_agents[self._user_agent_index]
            self._user_agent_index = (self._user_agent_index + 1) % len(self.user_agents)
            return user_agent

    async def _build_request_headers(self) -> dict[str, str]:
        headers = dict(DEFAULT_HEADERS)
        user_agent = await self._next_user_agent()
        if user_agent:
            headers["User-Agent"] = user_agent
        return headers

    def _compute_backoff(self, retry_after: str | None, attempts: int) -> float:
        if self.respect_retry_after and retry_after:
            value = retry_after.strip()
            if value.isdigit():
                return float(value)
        return self.base_delay * (2 ** (attempts - 1)) + random.uniform(0, self.jitter)

    async def _sleep_with_stop(self, delay: float) -> None:
        if delay <= 0:
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
        except TimeoutError:
            return
        raise InterruptedError("Scrape interrupted")

    def _check_stopped(self) -> None:
        if self._stop_event.is_set():
            raise InterruptedError("Scrape interrupted")

    async def _respect_min_delay(self) -> None:
        if self.min_delay <= 0:
            return
        async with self._delay_lock:
            now = time.monotonic()
            if self._last_request_at is not None:
                elapsed = now - self._last_request_at
                if elapsed < self.min_delay:
                    await self._sleep_with_stop(self.min_delay - elapsed)
            self._last_request_at = time.monotonic()

    async def request_patent(self, patent: str, candidate_urls: list[str]) -> PatentRequestResult:
        session = await self._ensure_session()
        last_result = PatentRequestResult(
            ok=False,
            patent=patent,
            url=candidate_urls[0] if candidate_urls else "",
            error_type="NoCandidateURL",
            error_message="No candidate URLs generated",
        )

        for candidate_url in candidate_urls:
            for attempts in range(1, self.retries + 1):
                retry_after: str | None = None
                try:
                    self._check_stopped()
                    await self._respect_min_delay()
                    self._check_stopped()
                    request_headers = await self._build_request_headers()
                    proxy = await self._next_proxy()
                    async with session.get(candidate_url, headers=request_headers, proxy=proxy) as response:
                        retry_after = response.headers.get("Retry-After")
                        if response.status == 200:
                            html_bytes = await response.read()
                            return PatentRequestResult(
                                ok=True,
                                patent=patent,
                                url=candidate_url,
                                soup=BeautifulSoup(html_bytes, features="lxml"),
                                status_code=response.status,
                                attempts=attempts,
                            )
                        last_result = PatentRequestResult(
                            ok=False,
                            patent=patent,
                            url=candidate_url,
                            status_code=response.status,
                            error_type="HTTPError",
                            error_message=f"HTTP {response.status}",
                            attempts=attempts,
                        )
                        if response.status not in RETRYABLE_STATUS_CODES:
                            break
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_result = PatentRequestResult(
                        ok=False,
                        patent=patent,
                        url=candidate_url,
                        error_type=exc.__class__.__name__,
                        error_message=str(exc),
                        attempts=attempts,
                    )
                except InterruptedError:
                    return last_result
                if attempts < self.retries:
                    backoff = self._compute_backoff(retry_after, attempts)
                    try:
                        await self._sleep_with_stop(backoff)
                    except InterruptedError:
                        return last_result

        return last_result


class PatentParser:
    _CITATION_FIELDS = {
        "patent_number": 'span[itemprop="publicationNumber"]',
        "priority_date": 'td[itemprop="priorityDate"]',
        "pub_date": 'td[itemprop="publicationDate"]',
    }
    _LEGAL_FIELDS = {
        "date": 'time[itemprop="date"]',
        "code": 'td[itemprop="code"]',
        "title": 'td[itemprop="title"]',
        "description": 'span[itemprop="value"]',
    }
    _SIMILAR_DOCUMENT_FIELDS = {
        "patent_number": 'span[itemprop="publicationNumber"]',
        "publication_date": 'time[itemprop="publicationDate"]',
        "title": 'td[itemprop="title"]',
    }
    _APP_FIELDS = {
        "app_date": 'time[itemprop="date"]',
        "app_title": 'span[itemprop="title"]',
    }

    def __init__(self, selected_modes: set[str] | None = None, return_abstract: bool = True) -> None:
        self.selected_modes = selected_modes or {"content"}
        self.return_abstract = return_abstract

    def _extract_fields(self, node: Tag, field_map: dict[str, str]) -> dict[str, str]:
        return {key: _extract_tag_text(node, selector) for key, selector in field_map.items()}

    def _extract_records(
        self,
        soup: BeautifulSoup,
        tag_name: str,
        itemprop: str,
        field_map: dict[str, str],
    ) -> list[dict[str, str]]:
        return [self._extract_fields(node, field_map) for node in soup.find_all(tag_name, itemprop=itemprop)]

    def parse_citation(self, single_citation: Tag) -> dict[str, str]:
        return self._extract_fields(single_citation, self._CITATION_FIELDS)

    def process_legal(self, legal_event: Tag) -> dict[str, str]:
        return self._extract_fields(legal_event, self._LEGAL_FIELDS)

    def process_similar_document(self, similar_document: Tag) -> dict[str, str]:
        return self._extract_fields(similar_document, self._SIMILAR_DOCUMENT_FIELDS)

    def process_app(self, app: Tag) -> dict[str, str]:
        return self._extract_fields(app, self._APP_FIELDS)

    def _extract_people(self, soup: BeautifulSoup, itemprop: str, key: str) -> list[dict[str, str]]:
        return [{key: _normalize_whitespace(node.get_text())} for node in soup.find_all("dd", itemprop=itemprop)]

    def _extract_event_dates(self, soup: BeautifulSoup) -> tuple[str, str, str]:
        priority_date = ""
        grant_date = ""
        expiration_date = ""
        for app_event in soup.find_all("dd", itemprop="events"):
            event_type = _extract_tag_text(app_event, 'span[itemprop="type"]')
            event_date = _extract_tag_text(app_event, 'time[itemprop="date"]')
            event_title = _extract_tag_text(app_event, 'span[itemprop="title"]').lower()
            if event_type == "priority":
                priority_date = event_date
            if event_type == "granted":
                grant_date = event_date
            if "expiration" in event_title:
                expiration_date = event_date
        return priority_date, grant_date, expiration_date

    def _extract_abstract_content(self, soup: BeautifulSoup) -> str:
        section = soup.select_one('section[itemprop="abstract"] div[itemprop="content"]')
        if section:
            text = _readable_node_text(section, strip_google_source=True)
            if text:
                return text
        meta = soup.find("meta", attrs={"name": "DC.description"})
        if meta and meta.get("content"):
            return _normalize_block_text(meta["content"])
        return ""

    def _extract_description_content(self, soup: BeautifulSoup) -> str:
        section = soup.select_one('section[itemprop="description"] div[itemprop="content"]')
        if section is None:
            return ""
        parts = []
        for paragraph in section.find_all("p"):
            text = _readable_node_text(paragraph, strip_google_source=True)
            if text:
                parts.append(text)
        if parts:
            return _normalize_joined_text(parts)
        return _readable_node_text(section, strip_google_source=True)

    def _extract_claims_content(self, soup: BeautifulSoup) -> str:
        section = soup.select_one('section[itemprop="claims"] div[itemprop="content"]')
        if section is None:
            return ""
        claims = []
        for claim in section.find_all("claim"):
            claim_text = claim.find("claim-text")
            text = _readable_node_text(claim_text, strip_google_source=True)
            if text:
                claims.append(text)
        return _normalize_joined_text(claims)

    def _extract_content(self, soup: BeautifulSoup) -> dict[str, str]:
        abstract = self._extract_abstract_content(soup) if self.return_abstract else ""
        return {
            "abstract": abstract,
            "description": self._extract_description_content(soup),
            "claims": self._extract_claims_content(soup),
        }

    def process_patent_html(self, soup: BeautifulSoup) -> dict[str, Any]:
        selected = self.selected_modes
        is_full = "full" in selected
        record: dict[str, Any] = {}

        if is_full or "content" in selected:
            record["content"] = self._extract_content(soup)

        if is_full or "dates" in selected:
            application_number = _extract_tag_text(soup, 'dd[itemprop="applicationNumber"]')
            if not application_number:
                application_number = _extract_tag_text(soup, 'span[itemprop="applicationNumber"]')
            filing_date = _extract_tag_text(soup, 'dd[itemprop="filingDate"]') or _extract_tag_text(
                soup, 'span[itemprop="filingDate"]'
            )
            priority_date, grant_date, expiration_date = self._extract_event_dates(soup)
            record.update(
                {
                    "application_number": application_number,
                    "pub_date": _extract_tag_text(soup, 'dd[itemprop="publicationDate"]'),
                    "priority_date": priority_date,
                    "grant_date": grant_date,
                    "filing_date": filing_date,
                    "expiration_date": expiration_date,
                }
            )

        if is_full or "parties" in selected:
            title_meta = soup.find("meta", attrs={"name": "DC.title"})
            title_text = _normalize_whitespace(title_meta["content"]) if title_meta and title_meta.get("content") else ""
            record.update(
                {
                    "title": title_text,
                    "inventor_name": self._extract_people(soup, "inventor", "inventor_name"),
                    "assignee_name_orig": self._extract_people(soup, "assigneeOriginal", "assignee_name"),
                    "assignee_name_current": self._extract_people(soup, "assigneeCurrent", "assignee_name"),
                }
            )

        if is_full or "classification" in selected:
            record["cpc"] = _extract_texts(soup.find_all("span", itemprop="Code"))

        if is_full or "citations" in selected:
            record.update(
                {
                    "forward_cite_no_family": [
                        self.parse_citation(citation)
                        for citation in soup.find_all("tr", itemprop="forwardReferencesOrig")
                    ],
                    "forward_cite_yes_family": [
                        self.parse_citation(citation)
                        for citation in soup.find_all("tr", itemprop="forwardReferencesFamily")
                    ],
                    "backward_cite_no_family": [
                        self.parse_citation(citation)
                        for citation in soup.find_all("tr", itemprop="backwardReferences")
                    ],
                    "backward_cite_yes_family": [
                        self.parse_citation(citation)
                        for citation in soup.find_all("tr", itemprop="backwardReferencesFamily")
                    ],
                    "similar_documents": [
                        self.process_similar_document(similar)
                        for similar in soup.find_all("tr", itemprop="similarDocuments")
                    ],
                }
            )

        if is_full or "legal" in selected:
            record["legal_events"] = [self.process_legal(legal) for legal in soup.find_all("tr", itemprop="legalEvents")]

        return record

    def process_patent_app_html(self, soup: BeautifulSoup) -> dict[str, Any]:
        return {"application_events": self._extract_records(soup, "dd", "events", self._APP_FIELDS)}

    def process_patent_similar_html(self, soup: BeautifulSoup) -> dict[str, Any]:
        return {
            "similar_documents": self._extract_records(
                soup, "tr", "similarDocuments", self._SIMILAR_DOCUMENT_FIELDS
            )
        }

    def parse(self, soup: BeautifulSoup, patent: str, url: str, mode: str = "full") -> dict[str, Any]:
        parsers = {
            "similar": self.process_patent_similar_html,
            "app-events": self.process_patent_app_html,
        }
        parsed = parsers.get(mode, self.process_patent_html)(soup)
        parsed["url"] = url
        parsed["patent"] = patent
        return parsed


class PatentRunner:
    def __init__(
        self,
        client: PatentClient,
        parser: PatentParser,
        mode: str = "full",
        workers: int = 6,
        resume: bool = True,
    ) -> None:
        self.client = client
        self.parser = parser
        self.mode = mode
        self.workers = workers
        self.resume = resume
        self._writer_error: Exception | None = None
        self._stop_event = asyncio.Event()
        self._last_stats = {
            "total": 0,
            "pending": 0,
            "success": 0,
            "failed": 0,
        }

    def run(self, tasks: list[dict[str, Any]], output_path: Path) -> dict[str, int]:
        try:
            return asyncio.run(self._run_async(tasks, output_path))
        except KeyboardInterrupt:
            print("\nInterrupted. Committing pending SQLite changes before exit...")
            return dict(self._last_stats)

    def _open_database_sync(self, db_path: Path) -> sqlite3.Connection:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(db_path, check_same_thread=False)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA temp_store=MEMORY")
        self._initialize_database_sync(connection)
        return connection

    async def _open_database(self, db_path: Path) -> sqlite3.Connection:
        return self._open_database_sync(db_path)

    def _initialize_database_sync(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS patents (
                patent TEXT PRIMARY KEY,
                url TEXT,
                record_json TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS failures (
                patent TEXT PRIMARY KEY,
                normalized_input TEXT,
                resolved_url TEXT,
                error_type TEXT,
                error_message TEXT,
                status_code INTEGER,
                attempts INTEGER,
                record_json TEXT NOT NULL
            )
            """
        )
        connection.commit()

    async def _load_processed_inputs(self, db_path: Path) -> set[str]:
        connection = await self._open_database(db_path)
        try:
            return self._load_processed_inputs_sync(connection)
        finally:
            connection.close()

    def _load_processed_inputs_sync(self, connection: sqlite3.Connection) -> set[str]:
        processed: set[str] = set()
        for table in ("patents", "failures"):
            rows = connection.execute(f"SELECT patent FROM {table}").fetchall()
            processed.update(row[0] for row in rows if row and row[0])
        return processed

    def _serialize_success_record(self, record: dict[str, Any]) -> tuple[Any, ...]:
        return (
            record["patent"],
            record["url"],
            json.dumps(record, ensure_ascii=False),
        )

    def _serialize_failure_record(self, record: dict[str, Any]) -> tuple[Any, ...]:
        return (
            record["patent"],
            record["normalized_input"],
            record["resolved_url"],
            record["error_type"],
            record["error_message"],
            record["status_code"],
            record["attempts"],
            json.dumps(record, ensure_ascii=False),
        )

    async def _flush_success_batch(
        self,
        connection: sqlite3.Connection,
        success_batch: list[tuple[Any, ...]],
    ) -> None:
        if not success_batch:
            return
        self._flush_success_batch_sync(connection, list(success_batch))
        success_batch.clear()

    def _flush_success_batch_sync(
        self,
        connection: sqlite3.Connection,
        success_batch: list[tuple[Any, ...]],
    ) -> None:
        connection.executemany(
            """
            INSERT OR REPLACE INTO patents (patent, url, record_json)
            VALUES (?, ?, ?)
            """,
            success_batch,
        )
        connection.executemany(
            "DELETE FROM failures WHERE patent = ?",
            [(record[0],) for record in success_batch],
        )
        connection.commit()

    async def _flush_failure_batch(
        self,
        connection: sqlite3.Connection,
        failure_batch: list[tuple[Any, ...]],
    ) -> None:
        if not failure_batch:
            return
        self._flush_failure_batch_sync(connection, list(failure_batch))
        failure_batch.clear()

    def _flush_failure_batch_sync(
        self,
        connection: sqlite3.Connection,
        failure_batch: list[tuple[Any, ...]],
    ) -> None:
        connection.executemany(
            """
            INSERT OR REPLACE INTO failures (
                patent, normalized_input, resolved_url, error_type,
                error_message, status_code, attempts, record_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            failure_batch,
        )
        connection.commit()

    async def _flush_writer_batches(
        self,
        connection: sqlite3.Connection,
        success_batch: list[tuple[Any, ...]],
        failure_batch: list[tuple[Any, ...]],
    ) -> None:
        await self._flush_success_batch(connection, success_batch)
        await self._flush_failure_batch(connection, failure_batch)

    async def _writer_loop_async(self, db_path: Path, result_queue: asyncio.Queue[object]) -> None:
        connection = await self._open_database(db_path)
        success_batch: list[tuple[Any, ...]] = []
        failure_batch: list[tuple[Any, ...]] = []
        try:
            while True:
                message = await result_queue.get()
                try:
                    if message is _WRITE_STOP:
                        break
                    if not isinstance(message, dict):
                        raise TypeError(f"Unexpected writer message type: {type(message)!r}")
                    kind = message["kind"]
                    record = message["record"]
                    if kind == "success":
                        success_batch.append(self._serialize_success_record(record))
                    elif kind == "failure":
                        failure_batch.append(self._serialize_failure_record(record))
                    else:
                        raise ValueError(f"Unknown writer message kind: {kind}")

                    if len(success_batch) >= WRITE_BATCH_SIZE:
                        await self._flush_success_batch(connection, success_batch)
                    if len(failure_batch) >= WRITE_BATCH_SIZE:
                        await self._flush_failure_batch(connection, failure_batch)
                finally:
                    result_queue.task_done()
        except Exception as exc:
            self._writer_error = exc
        finally:
            try:
                await self._flush_writer_batches(connection, success_batch, failure_batch)
            finally:
                connection.close()

    async def _put_writer_message_async(self, result_queue: asyncio.Queue[object], message: object) -> None:
        while True:
            if self._writer_error is not None:
                raise self._writer_error
            try:
                await asyncio.wait_for(result_queue.put(message), timeout=0.1)
                return
            except TimeoutError:
                continue

    async def _run_async(self, tasks: list[dict[str, Any]], output_path: Path) -> dict[str, int]:
        stats = {
            "total": len(tasks),
            "pending": 0,
            "success": 0,
            "failed": 0,
        }
        self._last_stats = dict(stats)
        self._writer_error = None
        self._stop_event = asyncio.Event()
        self.client.set_stop_event(self._stop_event)
        result_queue: asyncio.Queue[object] | None = None
        writer_task: asyncio.Task[None] | None = None
        worker_tasks: list[asyncio.Task[dict[str, Any]]] = []
        try:
            processed = await self._load_processed_inputs(output_path) if self.resume else set()
            pending_tasks = [task for task in tasks if task["patent"] not in processed]
            stats["pending"] = len(pending_tasks)
            self._last_stats = dict(stats)
            if not pending_tasks:
                return stats

            await self.client.open()
            semaphore = asyncio.Semaphore(self.workers)
            result_queue = asyncio.Queue(maxsize=max(100, self.workers * 4))
            writer_task = asyncio.create_task(self._writer_loop_async(output_path, result_queue), name="patent-db-writer")

            started_at = time.monotonic()
            worker_tasks = [
                asyncio.create_task(self._run_single_task_async(task, semaphore))
                for task in pending_tasks
            ]

            for index, future in enumerate(asyncio.as_completed(worker_tasks), start=1):
                result = await future
                if result["success"]:
                    stats["success"] += 1
                    await self._put_writer_message_async(result_queue, {"kind": "success", "record": result["record"]})
                else:
                    stats["failed"] += 1
                    await self._put_writer_message_async(result_queue, {"kind": "failure", "record": result["record"]})
                elapsed = max(time.monotonic() - started_at, 0.001)
                speed = index / elapsed
                print(
                    f"\rProgress: {index}/{len(pending_tasks)} | "
                    f"Success: {stats['success']} | Failed: {stats['failed']} | "
                    f"Speed: {speed:.2f}/s",
                    end="",
                    flush=True,
                )
                if self._writer_error is not None:
                    raise self._writer_error
            print()
            return stats
        except asyncio.CancelledError:
            self._stop_event.set()
            raise
        finally:
            self._stop_event.set()
            for task in worker_tasks:
                if not task.done():
                    task.cancel()
            if worker_tasks:
                await asyncio.gather(*worker_tasks, return_exceptions=True)
            if result_queue is not None and writer_task is not None and not writer_task.done():
                await self._put_writer_message_async(result_queue, _WRITE_STOP)
            if writer_task is not None:
                await asyncio.gather(writer_task, return_exceptions=True)
            await self.client.close()
            self.client.set_stop_event(None)
            if self._writer_error is not None:
                raise self._writer_error

    async def _run_single_task_async(
        self,
        task: dict[str, Any],
        semaphore: asyncio.Semaphore,
    ) -> dict[str, Any]:
        patent = task["patent"]
        candidate_urls = task["candidate_urls"]

        async with semaphore:
            try:
                result = await self.client.request_patent(patent, candidate_urls)
                if result.ok and result.soup is not None:
                    record = self.parser.parse(result.soup, result.patent, result.url, mode=self.mode)
                    record["source_url"] = task["source_url"]
                    record["url"] = result.url
                    record["patent"] = result.patent
                    return {"success": True, "record": record}
                failed_record = {
                    "patent": task["patent"],
                    "source_url": task["source_url"],
                    "normalized_input": task["normalized_input"],
                    "resolved_url": result.url,
                    "error_type": result.error_type,
                    "error_message": result.error_message,
                    "status_code": result.status_code,
                    "attempts": result.attempts,
                }
                return {"success": False, "record": failed_record}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return {
                    "success": False,
                    "record": {
                        "patent": task["patent"],
                        "source_url": task["source_url"],
                        "normalized_input": task["normalized_input"],
                        "resolved_url": task["normalized_input"],
                        "error_type": exc.__class__.__name__,
                        "error_message": str(exc),
                        "status_code": None,
                        "attempts": 0,
                    },
                }


class PatentScraper:
    def __init__(self, return_abstract: bool = False):
        self.list_of_patents: list[str] = []
        self.scrape_status: dict[str, Any] = {}
        self.parsed_patents: dict[str, dict[str, Any]] = {}
        self.return_abstract = return_abstract
        self.client = PatentClient()
        self.parser = PatentParser(return_abstract=return_abstract)

    def add_patents(self, patent: str) -> None:
        if not isinstance(patent, str):
            raise PatentClassError("'patent' variable must be a string")
        self.list_of_patents.append(patent)

    def delete_patents(self, patent: str) -> None:
        if patent in self.list_of_patents:
            self.list_of_patents.remove(patent)
        else:
            print(f"Patent {patent} not in patent list")

    def add_scrape_status(self, patent: str, success_value: Any) -> None:
        self.scrape_status[patent] = success_value

    async def _request_single_patent_async(self, patent_url: str):
        normalized_url = normalize_patent_url(patent_url)
        patent = patent_number_from_url(normalized_url)
        await self.client.open()
        try:
            result = await self.client.request_patent(patent, [normalized_url])
        finally:
            await self.client.close()
        if result.ok:
            return ("Success", result.soup, result.url)
        return (result.status_code or result.error_type or "Error", "", result.url)

    def request_single_patent(self, patent_url: str):
        return asyncio.run(self._request_single_patent_async(patent_url))

    def get_scraped_data(self, soup: BeautifulSoup, patent: str, url: str):
        return self.parser.parse(soup, patent, url, mode="full")

    def scrape_all_patents(self) -> None:
        if not self.list_of_patents:
            raise NoPatentsError(
                "no patents to scrape specified in 'patent' variable: add patent using class.add_patents([<PATENT_URL>])"
            )
        for patent_url in self.list_of_patents:
            error_status, soup, url = self.request_single_patent(patent_url)
            self.add_scrape_status(patent_url, error_status)
            if error_status == "Success":
                patent = patent_number_from_url(url)
                self.parsed_patents[patent_url] = self.get_scraped_data(soup, patent, url)
            else:
                self.parsed_patents[patent_url] = {}


scraper_class = PatentScraper
