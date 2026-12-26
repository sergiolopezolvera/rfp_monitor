import httpx
import pytest

from app.sources.merx import MerxConnector


def test_extract_feed_items_captures_titles_from_search_results() -> None:
    html = """
    <html>
      <body>
        <section class="solicitation-result">
          <h3>Consulting Services Corporate Business Development Plan</h3>
          <a href="/public/supplier/interception/view-notice/443974194108?origin=0">View Notice</a>
        </section>
        <section class="solicitation-result">
          <a
            href="/public/supplier/interception/view-notice/443974194132?origin=0"
            title="Umbraco CMS Professional Support"
          >
            Notice
          </a>
        </section>
      </body>
    </html>
    """

    connector = MerxConnector()
    items = connector._extract_feed_items(html)

    assert len(items) == 2
    assert str(items[0].url).endswith("/443974194108?origin=0")
    assert items[0].title == "Consulting Services Corporate Business Development Plan"
    assert str(items[1].url).endswith("/443974194132?origin=0")
    assert items[1].title == "Umbraco CMS Professional Support"


def test_extract_feed_items_trims_search_card_metadata_from_title() -> None:
    html = """
    <html>
      <body>
        <section class="solicitation-result">
          <a href="/public/supplier/interception/view-notice/443973918860?origin=0">
            8566Q - Traffic Load Balancer Refresh (CY00095) City Of Richmond, BC British Columbia, CAN 26 day(s) left Published 2026/04/17 Closing 2026/05/14 443973918860
          </a>
        </section>
      </body>
    </html>
    """

    connector = MerxConnector()
    items = connector._extract_feed_items(html)

    assert len(items) == 1
    assert items[0].title == "8566Q - Traffic Load Balancer Refresh (CY00095) City Of Richmond, BC British Columbia"


def test_extract_feed_items_deduplicates_urls() -> None:
    html = """
    <html>
      <body>
        <a href="/public/supplier/interception/view-notice/443974194108?origin=0">First</a>
        <a href="/public/supplier/interception/view-notice/443974194108?origin=0">Second</a>
      </body>
    </html>
    """

    connector = MerxConnector()
    items = connector._extract_feed_items(html)

    assert len(items) == 1

def test_extract_feed_items_reads_notices_posted_directly_on_merx() -> None:
    html = """
    <table>
      <tr><td><a href="/public/supplier/interception/view-notice/444274200829?origin=0">Conflict Resolution Services</a></td></tr>
      <tr><td><a href="/solicitations/open-bids/Lytton-First-Nation-Electoral-Officer/0000340632?origin=0">Lytton First Nation - Electoral Officer</a></td></tr>
      <tr><td><a href="/cityofottawa/solicitations/open-bids/Combustion-Systems/0000340616?origin=0">Combustion Enhancement Systems</a></td></tr>
    </table>
    <a href="/public/solicitations/open?category=10043">Clear category filter</a>
    <a href="/public/solicitations/open">Canadian Tenders</a>
    """

    titles = [item.title for item in MerxConnector()._extract_feed_items(html)]

    assert titles == [
        "Conflict Resolution Services",
        "Lytton First Nation - Electoral Officer",
        "Combustion Enhancement Systems",
    ]


@pytest.mark.parametrize("status_code", [403, 429])
def test_fetch_notice_html_reports_refusals(monkeypatch, status_code) -> None:
    monkeypatch.setattr(
        "app.sources.merx.httpx.get",
        lambda url, **_: httpx.Response(status_code, request=httpx.Request("GET", url)),
    )

    with pytest.raises(MerxConnector.RateLimited):
        MerxConnector().fetch_notice_html("https://www.merx.com/x")


def test_fetch_notice_html_waits_between_notices(monkeypatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr("app.sources.merx.sleep", waits.append)
    monkeypatch.setattr(
        "app.sources.merx.httpx.get",
        lambda url, **_: httpx.Response(200, text="ok", request=httpx.Request("GET", url)),
    )
    connector = MerxConnector(min_interval_seconds=5.0)

    connector.fetch_notice_html("https://www.merx.com/1")
    connector.fetch_notice_html("https://www.merx.com/2")

    assert len(waits) == 1
    assert 4.0 < waits[0] <= 5.0
