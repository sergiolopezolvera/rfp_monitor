from __future__ import annotations

import json
from datetime import datetime, timedelta
from html import unescape
from typing import Any

import httpx

from app.logger import logger
from app.schemas import FeedOpportunity
from app.utils.time import utcnow

AFN_BASE_URL = "https://afn.ca"
API_PATH = "/wp-json/wp/v2"
PAGE_SIZE = 100
# AFN keeps every posting online for years. Its deadlines are two to six weeks after
# publication, so anything older than this has closed.
MAX_AGE_DAYS = 120
EXCLUDED_TYPES = {"career"}


class AFNConnector:
    """Assembly of First Nations postings, read from the public WordPress API of afn.ca.

    The "Work with the AFN" page only shows what is open; the API lists the same postings
    with their publication date, type and language.
    """

    source_name = "afn"

    def __init__(self, base_url: str = AFN_BASE_URL, client: httpx.Client | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.Client(
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json",
                "Accept-Language": "en-CA,en-US;q=0.9,en;q=0.8",
            },
            follow_redirects=True,
            timeout=30.0,
        )

    def _get(self, path: str, **params: Any) -> Any:
        response = self.client.get(f"{self.base_url}{API_PATH}{path}", params=params)
        response.raise_for_status()
        return response.json()

    def _types(self) -> dict[int, dict[str, str]]:
        rows = self._get("/opportunity_types", per_page=100, _fields="id,name,slug")
        return {row["id"]: row for row in rows}

    def fetch_feed_items(self, limit: int = 25) -> list[FeedOpportunity]:
        """Return the newest English postings, without careers and French versions."""
        types = self._types()
        published_after = utcnow() - timedelta(days=MAX_AGE_DAYS)
        rows = self._get(
            "/opportunity",
            per_page=PAGE_SIZE,
            orderby="date",
            order="desc",
            after=published_after.strftime("%Y-%m-%dT%H:%M:%S"),
            _fields="id,date,link,title,opportunity_types,lang",
        )

        items: list[FeedOpportunity] = []
        for row in rows:
            link = row["link"]
            if (row.get("lang") or "en") != "en" or "/fr/" in link:
                continue
            row_types = [types[type_id] for type_id in row.get("opportunity_types", []) if type_id in types]
            if any(row_type["slug"] in EXCLUDED_TYPES for row_type in row_types):
                continue

            items.append(
                FeedOpportunity(
                    title=" ".join(unescape(row["title"]["rendered"]).split()),
                    url=link,
                    date_published=datetime.fromisoformat(row["date"]),
                    source_record_id=str(row["id"]),
                    organization="Assembly of First Nations",
                    notice_type=notice_type_name(row_types[0]["name"] if row_types else None),
                )
            )
            if len(items) >= limit:
                break

        logger.info("Fetched %s AFN postings (%s before filtering).", len(items), len(rows))
        return items

    def fetch_notice_json(self, record_id: str) -> str:
        """Return one posting, with its full text, as JSON."""
        logger.info("Fetching AFN posting %s", record_id)
        row = self._get(f"/opportunity/{record_id}", _fields="id,date,link,title,content")
        return json.dumps(row, ensure_ascii=False)


def notice_type_name(name: str | None) -> str:
    return "Request for Proposals" if not name or name.upper() == "RFP" else name
