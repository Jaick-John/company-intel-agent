"""Google Sheet input and output."""

import ipaddress
import json
import os
import re
from datetime import datetime
from urllib.parse import urlsplit

import gspread
from gspread.utils import rowcol_to_a1

OUTPUTS = ["Fit", "Score", "Confidence", "Reasoning", "Evidence", "Follow-up question", "Updated at"]
HEADERS = ["Company", "Website", "Status", *OUTPUTS, "Processed URL"]

# Many companies share these hosts, so a page on them cannot identify one company.
SHARED_HOSTS = {
    "linkedin.com", "facebook.com", "instagram.com", "x.com", "twitter.com", "youtube.com", "github.com",
    "crunchbase.com", "medium.com", "linktr.ee", "docs.google.com", "sites.google.com",
    "notion.site", "tinyurl.com", "bit.ly", "play.google.com", "apps.apple.com", "wellfound.com", "g.page",
}


def normalize_domain(url: str) -> str | None:
    """Return the hostname that identifies a company, or None if the URL cannot."""
    url = url.strip()
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
        host = (parts.hostname or "").rstrip(".").encode("idna").decode().lower()
    except ValueError:
        return None
    if len(host) > 253 or len(url) > 2000:
        return None
    if parts.scheme not in ("http", "https") or parts.username or " " in host or "." not in host:
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    if not re.fullmatch(r"[a-z0-9._-]+", host):
        return None  # Other characters could change the Wikidata search.
    host = host.removeprefix("www.")
    if "." not in host:
        return None  # "www.com" leaves only "com".
    shared = host in SHARED_HOSTS or host.split(".", 1)[1] in SHARED_HOSTS - {"notion.site"}
    return None if shared and parts.path.strip("/") else host


def is_rerun(row: dict) -> bool:
    return row["Status"].strip().lower() == "rerun"


def needs_work(row: dict, now: datetime) -> bool:
    if not row["Company"].strip() and not row["Website"].strip():
        return False
    if row["Website"] != row["Processed URL"]:
        return True
    status = row["Status"].strip().lower()
    if status.startswith("retry after "):
        try:
            return datetime.fromisoformat(status.removeprefix("retry after ").upper()) <= now
        except (ValueError, TypeError):
            return True
    return status not in ("done", "failed", "needs website")


class Sheet:
    def __init__(self, worksheet):
        self.ws = worksheet

    @classmethod
    def open(cls) -> "Sheet":
        creds = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
        client = gspread.service_account_from_dict(
            creds, scopes=["https://www.googleapis.com/auth/spreadsheets"])
        ws = client.open_by_key(os.environ["SHEET_ID"]).get_worksheet_by_id(0)  # A tab added on the left is not ours.
        if not any(ws.row_values(1)):
            ws.update([HEADERS], "A1", value_input_option="RAW")
        return cls(ws)

    def rows(self) -> list[dict]:
        values = self.ws.get_all_values()
        self.header = values[0] if values else []
        missing = [h for h in HEADERS if h not in self.header]
        if missing:
            raise ValueError(f"Sheet is missing columns: {', '.join(missing)}")
        width = len(self.header)
        return [
            dict(zip(self.header, r + [""] * (width - len(r)), strict=False), _row=i)
            for i, r in enumerate(values[1:], 2)
        ]

    def write_rows(self, rows: list[dict], values: dict) -> None:
        cells = [
            {"range": rowcol_to_a1(r["_row"], self.header.index(col) + 1), "values": [[value]]}
            for r in rows
            for col, value in {**values, "Processed URL": r["Website"]}.items()
        ]
        if cells:
            # RAW keeps scraped or model text from running as a formula.
            self.ws.batch_update(cells, value_input_option="RAW")

    def write_domain(self, domain: str, values: dict, sites: set[str], rerun: bool) -> None:
        """Re-read first: people may have moved or edited rows while the company was being processed.

        Rows edited since the run began are left alone, so the next run picks them up."""
        self.write_rows([r for r in self.rows() if normalize_domain(r["Website"]) == domain
                         and r["Website"].strip() in sites and (rerun or not is_rerun(r))], values)
