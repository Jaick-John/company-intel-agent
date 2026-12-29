from datetime import UTC, datetime

import pytest

from app import sheet
from app.sheet import HEADERS, Sheet, needs_work, normalize_domain

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)


@pytest.mark.parametrize("url,domain", [
    ("https://www.Acme.com/about?x=1", "acme.com"),
    ("acme.com", "acme.com"),
    ("http://shop.acme.co.uk:8080/", "shop.acme.co.uk"),
    ("", None),
    ("not a url", None),
    ("localhost", None),
    ("http://127.0.0.1/", None),
    ("ftp://acme.com", None),
    ("https://user:pw@acme.com", None),
    ("www.com", None),
    ("ev.com|p31=q4830453", None), ("https://b\u00fccher.de", "xn--bcher-kva.de"),
    ("https://acme.com/" + "x" * 2000, None),
    ("http://[bad", None),
    ("https://www.linkedin.com/company/acme", None),
    ("https://www.linkedin.com", "linkedin.com"),
    ("https://in.linkedin.com/company/acme", None),
    ("https://tinyurl.com/abc", None),
    ("https://acme.github.io", "acme.github.io"),
])
def test_normalize_domain(url, domain):
    assert normalize_domain(url) == domain


def row(status="", website="acme.com", processed="", company="Acme"):
    return {"Company": company, "Website": website, "Status": status, "Processed URL": processed}


@pytest.mark.parametrize("r,expected", [
    (row(), True),
    (row("rerun", processed="acme.com"), True),
    (row("Rerun ", processed="acme.com"), True),
    (row("done", processed="acme.com"), False),
    (row("failed", processed="acme.com"), False),
    (row("done", website="new.com", processed="acme.com"), True),
    (row("needs website", website="", processed=""), False),
    (row("needs website", website="acme.com", processed=""), True),
    (row("retry after 2026-12-30T11:00:00+00:00", processed="acme.com"), True),
    (row("retry after 2026-12-30T13:00:00+00:00", processed="acme.com"), False),
    (row("retry after nonsense", processed="acme.com"), True),
    (row(website="", company=""), False),
])
def test_needs_work(r, expected):
    assert needs_work(r, NOW) is expected


class FakeWorksheet:
    def __init__(self, values):
        self.values, self.calls = values, []

    def get_all_values(self):
        return [list(v) for v in self.values]

    def batch_update(self, data, value_input_option):
        self.calls.append((data, value_input_option))


def test_write_domain_updates_every_matching_row_as_raw_text():
    ws = FakeWorksheet([
        ["Website", "Company", *HEADERS[2:]],
        ["https://acme.com", "Acme"],
        ["other.com", "Other"],
        ["www.acme.com/x", "Acme again"],
    ])
    Sheet(ws).write_domain("acme.com", {"Status": "done", "Reasoning": "=IMPORTXML(1)"},
                           {"https://acme.com", "www.acme.com/x"}, rerun=False)
    data, option = ws.calls[0]
    assert option == "RAW"
    cells = {d["range"]: d["values"][0][0] for d in data}
    assert cells["C2"] == cells["C4"] == "done"
    assert "C3" not in cells
    processed = "ABCDEFGHIJKLMN"[HEADERS.index("Processed URL")]
    assert cells[f"{processed}2"] == "https://acme.com"
    assert cells[f"{processed}4"] == "www.acme.com/x"


def test_missing_header_is_a_clear_error():
    with pytest.raises(ValueError, match="Website"):
        Sheet(FakeWorksheet([["Company"]])).rows()


def test_an_extra_tab_on_the_left_is_ignored(monkeypatch):
    class Book:
        sheet1 = None

        def get_worksheet_by_id(self, gid):
            return {0: Tab()}[gid]

    class Tab:
        def row_values(self, n):
            return ["Company"]

    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")
    monkeypatch.setenv("SHEET_ID", "x")
    fake = type("Client", (), {"open_by_key": lambda self, key: Book()})()
    monkeypatch.setattr(sheet.gspread, "service_account_from_dict", lambda *a, **k: fake)
    assert isinstance(Sheet.open().ws, Tab)
