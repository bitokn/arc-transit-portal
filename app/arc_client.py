"""myarc.ca ASP.NET WebForms export scraper and Arc transaction CSV parser."""

from __future__ import annotations

import csv
import datetime as dt
import io
import os
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.myarc.ca"
LOGIN_URL = f"{BASE_URL}/customer-login/"
EXPORT_URL = f"{BASE_URL}/customer-login/manage-gopass/export-transaction-history"

USERNAME_FIELD = "ctl00$MainContent$login$input_username"
PASSWORD_FIELD = "ctl00$MainContent$login$input_password"
LOGIN_BUTTON = "ctl00$MainContent$login$input_login"
DATE_FROM_FIELD = "ctl00$MainContent$input_date_from"
DATE_TO_FIELD = "ctl00$MainContent$input_date_to"
EXPORT_BUTTON = "ctl00$MainContent$input_export"
EXPORT_LINK = "ctl00$MainContent$export_link"

REQUIRED_COLUMNS = {"Date", "Time", "Description", "Location"}


class ArcFetchError(Exception):
    """Generic myarc.ca scraping/network/format error."""


class ArcAuthError(ArcFetchError):
    """Raised when myarc.ca explicitly rejects credentials."""


class ArcFormatError(ValueError):
    """The file is not a readable Arc export. The message is written for the user."""


@dataclass(frozen=True)
class RawTap:
    timestamp: dt.datetime
    location: str
    service_type: str
    is_lrt: bool
    tap_type: str  # "entry" | "exit" | "missing"
    description: str


def extract_form_fields(html: str, required_field: str) -> dict[str, str]:
    """Extracts all named <input> values from the HTML form containing required_field."""
    soup = BeautifulSoup(html, "html.parser")
    for form in soup.find_all("form"):
        if form.find(attrs={"name": required_field}):
            return {
                inp["name"]: inp.get("value", "")
                for inp in form.find_all("input")
                if inp.get("name")
            }
    raise ArcFetchError(
        f"myarc.ca page is missing expected field '{required_field}'; "
        "the site markup may have changed."
    )


def login_myarc(
    session: requests.Session,
    email: str,
    password: str,
    *,
    login_url: str = LOGIN_URL,
) -> str:
    """Signs in to myarc.ca and returns the account overview HTML."""
    try:
        page = session.get(login_url, timeout=30)
        page.raise_for_status()
    except requests.RequestException as exc:
        raise ArcFetchError(f"Failed to load myarc.ca login page: {exc}") from exc

    data = extract_form_fields(page.text, USERNAME_FIELD)
    data.update(
        {
            "__EVENTTARGET": LOGIN_BUTTON,
            "__EVENTARGUMENT": "",
            USERNAME_FIELD: email,
            PASSWORD_FIELD: password,
        }
    )

    try:
        resp = session.post(login_url, data=data, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise ArcFetchError(f"Failed to submit myarc.ca login form: {exc}") from exc

    if USERNAME_FIELD in resp.text:
        raise ArcAuthError(
            "myarc.ca rejected the login. Verify MYARC_EMAIL and MYARC_PASSWORD in .env "
            "(auto-retries are paused during cooldown to prevent account lockout)."
        )
    return resp.text


def _card_label(href: str, link_text: str) -> str:
    card_id = (parse_qs(urlsplit(href).query).get("card") or [""])[0].strip()
    text = " ".join(link_text.split())
    if text and card_id:
        return text if card_id in text else f"{text} (card {card_id})"
    if card_id:
        return f"card {card_id}"
    return text or href


def _find_card_links_with_labels(overview_html: str) -> list[tuple[str, str]]:
    """Finds all distinct Arc card transaction-history links with human-readable labels."""
    soup = BeautifulSoup(overview_html, "html.parser")
    cards: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tag in soup.find_all("a", href=re.compile(r"transaction-history\?card=")):
        href = str(tag.get("href") or "").strip()
        if href and href not in seen:
            seen.add(href)
            cards.append((href, _card_label(href, tag.get_text(" ", strip=True))))
    if not cards:
        raise ArcFetchError(
            "No Arc card transaction-history link found on account overview; "
            "the site may have changed."
        )
    return cards


def find_card_history_links(overview_html: str) -> list[str]:
    """Finds all distinct Arc card transaction-history links on the account overview page."""
    return [href for href, _ in _find_card_links_with_labels(overview_html)]


def open_export_page(
    session: requests.Session,
    overview_html: str,
    *,
    base_url: str = BASE_URL,
    card_href: str | None = None,
) -> str:
    """Navigates overview -> transaction-history -> export-transaction-history via postback."""
    href = card_href if card_href is not None else find_card_history_links(overview_html)[0]

    history_url = urljoin(base_url, href)
    try:
        history = session.get(history_url, timeout=30)
        history.raise_for_status()
    except requests.RequestException as exc:
        raise ArcFetchError(f"Failed to load myarc.ca transaction history page: {exc}") from exc

    data = extract_form_fields(history.text, "__VIEWSTATE")
    data.update({"__EVENTTARGET": EXPORT_LINK, "__EVENTARGUMENT": ""})
    try:
        page = session.post(history_url, data=data, timeout=30)
        page.raise_for_status()
    except requests.RequestException as exc:
        raise ArcFetchError(f"Failed to open myarc.ca export page: {exc}") from exc
    return page.text


def download_export_csv(
    session: requests.Session,
    export_html: str,
    start: dt.date,
    end: dt.date,
    *,
    export_url: str = EXPORT_URL,
) -> tuple[str, bytes]:
    """Downloads the Arc CSV export for [start, end] inclusive."""
    data = extract_form_fields(export_html, DATE_FROM_FIELD)
    data.update(
        {
            "__EVENTTARGET": EXPORT_BUTTON,
            "__EVENTARGUMENT": "",
            DATE_FROM_FIELD: start.strftime("%m/%d/%Y"),
            DATE_TO_FIELD: end.strftime("%m/%d/%Y"),
        }
    )

    try:
        resp = session.post(export_url, data=data, timeout=60)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise ArcFetchError(f"Failed to download Arc CSV export: {exc}") from exc

    if not resp.content.lstrip(b"\xef\xbb\xbf").startswith(b"Date,"):
        raise ArcFetchError(
            "myarc.ca did not return a CSV export (got HTML or unexpected content). "
            "You can upload a manually downloaded Arc CSV as a fallback."
        )

    cd = resp.headers.get("Content-Disposition", "")
    match = re.search(r'filename="?([^";]+)"?', cd)
    filename = (
        os.path.basename(match.group(1))
        if match
        else f"transaction_export_{start:%Y%m%d}_{end:%Y%m%d}.csv"
    )
    return filename, resp.content


def fetch_arc_exports(
    email: str,
    password: str,
    start: dt.date,
    end: dt.date,
    *,
    session: requests.Session | None = None,
    base_url: str = BASE_URL,
    login_url: str = LOGIN_URL,
    export_url: str = EXPORT_URL,
    failures_out: list[str] | None = None,
) -> list[tuple[str, bytes]]:
    """Logs in to myarc.ca once and downloads the CSV export for every Arc card on the account.

    If one card fails while others succeed, returns the successful exports and appends a message
    naming each failed card to ``failures_out``. Raises ArcFetchError only if every card fails.
    """
    if not email or not password:
        raise ArcFetchError(
            "MYARC_EMAIL and MYARC_PASSWORD are not configured in .env on the server."
        )

    own_session = session is None
    sess = session or requests.Session()
    try:
        sess.headers["User-Agent"] = "Mozilla/5.0 (arc-transit-portal)"
        overview_html = login_myarc(sess, email, password, login_url=login_url)
        card_links = _find_card_links_with_labels(overview_html)
        exports: list[tuple[str, bytes]] = []
        failures: list[str] = []
        for href, label in card_links:
            try:
                export_html = open_export_page(
                    sess, overview_html, base_url=base_url, card_href=href
                )
                exports.append(
                    download_export_csv(sess, export_html, start, end, export_url=export_url)
                )
            except ArcFetchError as exc:
                failures.append(f"Failed to export {label}: {exc}")
        if failures_out is not None:
            failures_out.extend(failures)
        if not exports:
            raise ArcFetchError("; ".join(failures))
        return exports
    finally:
        if own_session:
            sess.close()


def fetch_arc_export(
    email: str,
    password: str,
    start: dt.date,
    end: dt.date,
    *,
    session: requests.Session | None = None,
    base_url: str = BASE_URL,
    login_url: str = LOGIN_URL,
    export_url: str = EXPORT_URL,
) -> tuple[str, bytes]:
    """Performs a full myarc.ca login + CSV download for the first Arc card."""
    if not email or not password:
        raise ArcFetchError(
            "MYARC_EMAIL and MYARC_PASSWORD are not configured in .env on the server."
        )

    own_session = session is None
    sess = session or requests.Session()
    try:
        sess.headers["User-Agent"] = "Mozilla/5.0 (arc-transit-portal)"
        overview_html = login_myarc(sess, email, password, login_url=login_url)
        export_html = open_export_page(sess, overview_html, base_url=base_url)
        return download_export_csv(sess, export_html, start, end, export_url=export_url)
    finally:
        if own_session:
            sess.close()


def parse_arc_csv_bytes(content: bytes) -> list[RawTap]:
    """Parses raw Arc CSV bytes into RawTap entries, newest first as Arc writes them.

    Raises ArcFormatError if a tap's date cannot be read. Leaving that tap out would pair the taps
    around it wrongly. A tap without any date or time is skipped.
    """
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    reader.fieldnames = [name.strip() for name in reader.fieldnames or []]
    if not REQUIRED_COLUMNS.issubset(reader.fieldnames):
        raise ArcFormatError(
            "This is not an Arc transaction export: "
            "it needs the columns Date, Time, Description and Location."
        )

    taps: list[RawTap] = []
    for row in reader:
        description = (row.get("Description") or "").strip()
        desc_lower = description.lower()
        service_type = (row.get("Service Type") or "").strip()

        if "missing" in desc_lower:
            tap_type = "missing"
        elif "entry" in desc_lower:
            tap_type = "entry"
        elif "exit" in desc_lower:
            tap_type = "exit"
        else:
            continue

        date_str = (row.get("Date") or "").strip()
        time_str = (row.get("Time") or "").strip()
        if not date_str or not time_str:
            continue

        try:
            timestamp = dt.datetime.strptime(f"{date_str} {time_str}", "%b-%d-%Y %I:%M %p")
        except ValueError as exc:
            raise ArcFormatError(
                f'Line {reader.line_num}: cannot read the date "{date_str} {time_str}". Import the '
                "file as myarc.ca gave it: saving it from a spreadsheet can change the dates."
            ) from exc

        location = (row.get("Location") or "").strip()
        taps.append(
            RawTap(
                timestamp=timestamp,
                location=location,
                service_type=service_type,
                is_lrt=service_type == "ETS LRT",
                tap_type=tap_type,
                description=description,
            )
        )
    if len(taps) >= 2 and taps[0].timestamp < taps[-1].timestamp:
        taps.reverse()  # someone sorted the file oldest first
    return taps
