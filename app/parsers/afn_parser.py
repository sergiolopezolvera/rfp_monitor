from __future__ import annotations

import json
import re
from datetime import date, datetime
from html import unescape
from typing import Any

from bs4 import BeautifulSoup

MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

# "no later than 5:00pm EDT on Friday, June 5, 2026", "The deadline for submitting a proposal
# is Friday, October 23 2026", "must be received by the close of business on December 11, 2026".
DEADLINE_RE = re.compile(
    r"\b(?:no later than|deadline|closing date|received (?:by|on or before)|submitted (?:by|on or before)"
    r"|due (?:by|on|date))\b"
    r"[^\n]{0,120}?"
    r"\b(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?\s*,?\s*(?P<year>20\d{2})\b",
    re.IGNORECASE,
)
NOT_THE_DEADLINE = ("question", "inquir", "enquir", "clarification", "intent to")
BLOCK_TAGS = ["p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "br", "div"]


def html_to_text(html: str) -> str:
    """Text with one line per paragraph; dates split over several spans stay together."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all(BLOCK_TAGS):
        tag.insert_before("\n")
        tag.append("\n")
    for cell in soup.find_all(["td", "th"]):
        cell.append(" ")
    lines = (" ".join(line.split()) for line in soup.get_text().splitlines())
    return "\n".join(line for line in lines if line)


def extract_closing_date(text: str) -> date | None:
    for match in DEADLINE_RE.finditer(text):
        # Only the sentence that holds the date says what the date is for.
        line_start = text.rfind("\n", 0, match.start()) + 1
        sentence_start = max(line_start, text.rfind(". ", 0, match.start()) + 1)
        sentence = text[sentence_start : match.end()].lower()
        if any(word in sentence for word in NOT_THE_DEADLINE):
            continue
        try:
            month = MONTHS.index(match["month"].lower()) + 1
            return date(int(match["year"]), month, int(match["day"]))
        except ValueError:
            continue
    return None


def parse_afn_notice(payload: str) -> dict[str, Any]:
    row = json.loads(payload)
    html = row["content"]["rendered"]
    title = " ".join(unescape(row["title"]["rendered"]).split())
    text = html_to_text(html)
    published = datetime.fromisoformat(row["date"]).date()
    closing = extract_closing_date(text)

    links = [
        f"- {' '.join(anchor.get_text().split())}: {anchor['href']}"
        for anchor in BeautifulSoup(html, "lxml").select("a[href^=http]")
    ]
    header = [
        f"Title: {title}",
        "Organization: Assembly of First Nations",
        f"Publication date: {published.isoformat()}",
    ]
    if closing:
        header.append(f"Closing date: {closing.isoformat()}")
    sections = ["\n".join(header), f"Description:\n{text}"]
    if links:
        sections.append("Links:\n" + "\n".join(links))

    return {
        "title": title,
        "description_raw": text or None,
        "organization": "Assembly of First Nations",
        "publication_date": published,
        "closing_date": closing,
        "raw_text": "\n\n".join(sections),
    }
