"""Tests for the all-organizations search (opportunities.bidsandtenders.com).

The real page could not be fetched while writing this, so the fixtures cover the
layouts it may use: a table with headers, a responsive table with data-label cells,
cards with inline labels, and rows with unlabelled dates.
"""

from __future__ import annotations

from datetime import datetime

import httpx

from app.sources.bidsandtenders import OPPORTUNITIES_SEARCH_URL, BidsAndTendersConnector

ST_JOHNS = "https://stjohns.bidsandtenders.ca/Module/Tenders/en/Tender/Detail/be187537-9564-49eb-a347-d94554fea702"
HALIFAX = "https://halifax.bidsandtenders.ca/Module/Tenders/en/Tender/Detail/c93c690c-3c9a-422c-bba0-b7d2c4eacdae"

TABLE_WITH_HEADERS = f"""
<html><body>
<h1>Bid opportunities search and results</h1>
<p>1050 bids found</p>
<table>
  <thead><tr>
    <th><a href="?sort=Name">Bid</a></th><th>Status</th><th>Publish date</th>
    <th>Closing date</th><th>Organization</th><th>Fees apply</th><th>Bid type</th>
  </tr></thead>
  <tbody>
    <tr>
      <td><a href="{ST_JOHNS}">RFSQRF2026046 - Miscellaneous Fleet Services</a></td>
      <td>Open</td>
      <td><time datetime="2026-12-10T15:00:00.0000000Z">Dec 10, 2026</time></td>
      <td><time datetime="2036-05-30T02:30:00.0000000Z">May 29, 2036</time></td>
      <td>City of St. John's</td><td>No</td><td>Public</td>
    </tr>
    <tr>
      <td><a href="{HALIFAX}">HRM-2026-0524 - Accessibility Audits</a></td>
      <td>Open</td><td>2026-12-01T13:00:00.0000000Z</td><td>2029-11-30T18:00:00.0000000Z</td>
      <td>Halifax Regional Municipality</td><td>Yes</td><td>Public</td>
    </tr>
  </tbody>
</table>
<p>Showing 1 to 2 of 1050 results</p>
</body></html>
"""

DATA_LABEL_TABLE = f"""
<table><tbody><tr>
  <td data-label="Bid"><a href="{HALIFAX}">HRM-2026-0524 - Accessibility Audits</a></td>
  <td data-label="Organization">Halifax Regional Municipality</td>
  <td data-label="Closing date">2029-11-30T18:00:00.0000000Z</td>
  <td data-label="Status">Open</td>
</tr></tbody></table>
"""

CARDS = f"""
<div class="results">
  <div class="bid-card">
    <h3><a href="{ST_JOHNS}">RFSQRF2026046 - Miscellaneous Fleet Services</a></h3>
    <div>Organization: City of St. John's</div>
    <div>Closing date: 2036-05-30T02:30:00.0000000Z</div>
    <div>Status: Open</div>
  </div>
  <div class="bid-card">
    <h3><a href="{HALIFAX}">HRM-2026-0524 - Accessibility Audits</a></h3>
    <div>Organization: Halifax Regional Municipality</div>
    <div>Closing date: 2029-11-30T18:00:00.0000000Z</div>
  </div>
</div>
"""

UNLABELLED = f"""
<table><tr>
  <td><a href="{HALIFAX}">HRM-2026-0524 - Accessibility Audits</a></td>
  <td>2026-12-01T13:00:00Z</td><td>2029-11-30T18:00:00Z</td>
</tr></table>
"""


def _connector() -> BidsAndTendersConnector:
    return BidsAndTendersConnector(request_delay=0, retry_backoff=0)


def test_table_with_headers() -> None:
    records, total = _connector()._parse_search_html(TABLE_WITH_HEADERS, OPPORTUNITIES_SEARCH_URL)

    assert total == 1050
    assert len(records) == 2
    item = _connector()._search_record_to_item(records[0])
    assert str(item.url) == ST_JOHNS
    assert item.title == "Miscellaneous Fleet Services"
    assert item.reference_number == "RFSQRF2026046"
    assert item.organization == "City of St. John's"
    assert item.bid_status == "Open"
    assert item.notice_type == "Public"
    assert item.closing_date == datetime(2036, 5, 29, 21, 30)
    assert item.date_published == datetime(2026, 12, 10, 10, 0)
    assert item.source_record_id == "be187537-9564-49eb-a347-d94554fea702"

    second = _connector()._search_record_to_item(records[1])
    assert "document fees" in (second.summary or "")


def test_data_label_cells() -> None:
    records, _ = _connector()._parse_search_html(DATA_LABEL_TABLE, OPPORTUNITIES_SEARCH_URL)
    item = _connector()._search_record_to_item(records[0])
    assert item.organization == "Halifax Regional Municipality"
    assert item.closing_date == datetime(2029, 11, 30, 13, 0)


def test_card_layout_with_inline_labels() -> None:
    records, _ = _connector()._parse_search_html(CARDS, OPPORTUNITIES_SEARCH_URL)
    assert len(records) == 2
    items = [_connector()._search_record_to_item(r) for r in records]
    assert [i.organization for i in items] == ["City of St. John's", "Halifax Regional Municipality"]
    assert items[1].closing_date == datetime(2029, 11, 30, 13, 0)


def test_unlabelled_dates_use_later_as_closing() -> None:
    records, _ = _connector()._parse_search_html(UNLABELLED, OPPORTUNITIES_SEARCH_URL)
    item = _connector()._search_record_to_item(records[0])
    assert item.closing_date == datetime(2029, 11, 30, 13, 0)
    assert item.date_published == datetime(2026, 12, 1, 8, 0)


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_fetch_uses_search_with_paging_and_newest_first() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        page = int(request.url.params["page"])
        rows = "".join(
            f'<tr><td><a href="https://x.bidsandtenders.ca/Module/Tenders/en/Tender/Detail/{page}-{i}">'
            f"B{page}{i} - Bid {page}.{i}</a></td><td>Org {i}</td></tr>"
            for i in range(25)
        )
        return httpx.Response(200, html=f"<p>60 bids found</p><table>{rows}</table>")

    connector = BidsAndTendersConnector(client=_client(handler), request_delay=0, retry_backoff=0)
    items = connector.fetch_feed_items(limit=60)

    assert len(items) == 60
    assert [r.url.params["page"] for r in requests] == ["0", "1", "2"]
    assert requests[0].url.params["sort"] == "UtcPublishDate"
    assert requests[0].url.params["dir"] == "DESC"
    assert requests[0].url.params["status"] == "Open"
    assert "X-Requested-With" not in requests[0].headers


def test_falls_back_to_portal_when_search_has_no_rows() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "opportunities.bidsandtenders.com":
            return httpx.Response(200, html="<p>1050 bids found</p><div>new layout</div>")
        if request.method == "GET":
            return httpx.Response(
                200,
                html='<input id="NodeId" value="0f1d2c3b-4a59-4687-9a8b-7c6d5e4f3a21" />'
                '<input name="__RequestVerificationToken" value="t" />',
            )
        return httpx.Response(
            200,
            json={"success": True, "data": [{"Id": "abc", "Title": "P-1 - Portal bid"}], "total": 1},
        )

    connector = BidsAndTendersConnector(client=_client(handler), request_delay=0, retry_backoff=0)
    items = connector.fetch_feed_items(limit=5)

    assert hosts[0] == "opportunities.bidsandtenders.com"
    assert "bids.bidsandtenders.ca" in hosts
    assert [i.title for i in items] == ["Portal bid"]


def test_search_stops_when_page_repeats() -> None:
    page_html = (
        '<table><tr><td><a href="https://x.bidsandtenders.ca/Module/Tenders/en/Tender/Detail/1">'
        "Same bid</a></td></tr></table>"
    )
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, html=page_html)

    connector = BidsAndTendersConnector(client=_client(handler), request_delay=0, retry_backoff=0)
    connector.page_size = 1
    items = connector.fetch_search_items(limit=50)
    assert len(items) == 1
    assert calls["n"] <= 2


def _live_card(url: str, name: str, *, mark: str = "", link: str = "View") -> str:
    """One result as the site shows it since December 2026: heading, terms and a button."""
    return f"""
    <li>
      <div><h4>{name}{mark}</h4><span>Open</span></div>
      <dl>
        <dt>Published date</dt><dd>Dec 24, 2026, 7:00 PM</dd>
        <dt>Organization</dt><dd>City of London</dd>
      </dl>
      <div><a href="{url}" aria-label="View opportunity details for {name} (opens in new tab)">{link}</a></div>
    </li>"""


def test_cards_with_a_view_button_use_the_heading_as_name() -> None:
    html = (
        "<h2>Bid opportunities search and results</h2><h3>Search results</h3><ul>"
        + _live_card(ST_JOHNS, "RFP-2026-411 - Transit Signal Plan", mark="<span> $</span>")
        + _live_card(HALIFAX, "4463 - Inflow Reduction Strategy")
        + "</ul>"
    )
    connector = _connector()
    records, _ = connector._parse_search_html(html, OPPORTUNITIES_SEARCH_URL)
    items = [connector._search_record_to_item(record) for record in records]

    assert [item.title for item in items] == ["Transit Signal Plan", "Inflow Reduction Strategy"]
    assert [item.reference_number for item in items] == ["RFP-2026-411", "4463"]


def test_view_button_without_heading_uses_its_label() -> None:
    connector = _connector()
    card = _live_card(HALIFAX, "4463 - Inflow Reduction Strategy").replace("<h4>", "<b>").replace("</h4>", "</b>")
    records, _ = connector._parse_search_html(f"<ul>{card}{card.replace('c93c', 'aaaa')}</ul>", OPPORTUNITIES_SEARCH_URL)

    assert [record["name"] for record in records] == ["4463 - Inflow Reduction Strategy"] * 2
