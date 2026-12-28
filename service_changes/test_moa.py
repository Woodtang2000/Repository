"""MOA contract (moa.py): depreciation, oversize, loss and damage receipts, the quarterly inventory report, follow-ups."""
import json
import os
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from . import moa
from .context import ALASKA
from .test_desk import setup  # noqa: F401

MOA = "4321-1-00001"
VALUES = ("item,kind,description,skus,value\n"
          "7,coverall,Basic Coverall,2-CT10NV,38.50\n"
          "1,shirt,Men's Short Sleeve Work Shirt,2-SY20NV,15.00\n"
          "B1,mat,Walk-Off Mat 3' x 10',,161.75\n")
ROWS = [{"barcode": "000004729628", "cust_code": MOA, "wearer": "37", "sku": "2-CT10NV", "item": "COVERALL NAVY",
         "size_a": "44", "size_b": "R", "in_service_date": "2027-01-05"},
        {"barcode": "000004729629", "cust_code": MOA, "wearer": "37", "sku": "2-CT10NV", "item": "COVERALL NAVY",
         "size_a": "54", "size_b": "R", "in_service_date": "2026-01-05"},
        {"barcode": "000004729630", "cust_code": MOA, "wearer": "38", "sku": "2-SY20NV", "item": "SHIRT WORK NAVY",
         "size_a": "L", "size_b": "", "in_service_date": "2027-01-05"},
        {"barcode": "000004729631", "cust_code": MOA, "wearer": "38", "sku": "2-ZZ99", "item": "MYSTERY",
         "size_a": "M", "size_b": "", "in_service_date": "2027-01-05"},
        {"barcode": "000009999999", "cust_code": "2000-1-00001", "wearer": "1", "sku": "2-SY20NV", "item": "SHIRT",
         "size_a": "M", "size_b": "", "in_service_date": "2027-01-05"}]


def ts(y, m, d, h=10):
    return datetime(y, m, d, h, tzinfo=ALASKA).timestamp()


@pytest.fixture
def m(setup, tmp_path, monkeypatch):
    slack, d = setup
    d.data_dir = str(tmp_path)
    (tmp_path / "moa_replacement_values.csv").write_text(VALUES)
    (tmp_path / "moa_designees.csv").write_text("account,department,name,email\n"
                                               f"{MOA},Street Maintenance,Pat Designee,pat@muni.example\n")
    monkeypatch.setattr(d.alliant, "by_barcode", {r["barcode"]: r for r in ROWS}, raising=False)
    in_service = {}
    for r in ROWS:
        in_service.setdefault((r["cust_code"], r["wearer"]), []).append(r)
    monkeypatch.setattr(d.alliant, "in_service", in_service, raising=False)
    monkeypatch.setattr(d.alliant, "customers", [
        SimpleNamespace(account=MOA, name="MOA STREET MAINTENANCE", route="12", service_days=["Tue", "Fri"]),
        SimpleNamespace(account="2000-1-00001", name="OTHER CO", route="3", service_days=["Mon"])])
    monkeypatch.setattr(d.alliant, "stops", [], raising=False)
    monkeypatch.setattr(d.alliant, "wearers", {MOA: [SimpleNamespace(employee="37", name="Mike Example"),
                                                     SimpleNamespace(employee="38", name="Ann Other")]}, raising=False)
    slack.msgs["CSTOCK"] = []
    slack.msgs["DOWNER"] = []
    slack.conversations_open = lambda users: {"channel": {"id": "DOWNER"}}
    monkeypatch.setenv("MOA_CHANNEL_ID", "CSTOCK")
    monkeypatch.setenv("INVENTORY_CHANNEL_ID", "CSTOCK")
    monkeypatch.setenv("MOA_ACCOUNTS", "4321")
    monkeypatch.delenv("MOA_TEST", raising=False)
    monkeypatch.delenv("MOA_TEST_TO", raising=False)
    sent = []
    from . import bird
    monkeypatch.setattr(bird, "send", lambda to, subject, text, **kw: sent.append({"to": to, "subject": subject,
                                                                                   "text": text, **kw}))
    monkeypatch.setattr(bird, "signature", lambda company="": "Donna")
    return slack, d, sent


def test_depreciation_is_3_percent_a_month_from_first_service_and_nothing_after_3_years():
    s = date(2027, 1, 15)
    assert moa.months_in_service(s, date(2027, 2, 14)) == 0 and moa.months_in_service(s, date(2027, 2, 15)) == 1
    assert moa.depreciated(100, s, date(2027, 1, 20))["amount"] == 100.0
    assert moa.depreciated(100, s, date(2027, 7, 15))["amount"] == 82.0  # 6 months
    assert moa.depreciated(100, s, date(2027, 7, 15), uplift=True) == {"full": 125.0, "months": 6, "left": 0.82,
                                                                       "amount": 102.5}
    assert moa.depreciated(100, s, date(2029, 10, 15))["amount"] == 1.0  # 33 months
    assert moa.depreciated(100, s, date(2029, 11, 15))["amount"] == 0.0  # 34: fully depreciated
    assert moa.depreciated(100, None, date(2027, 7, 15))["amount"] == 0.0  # no date placed in service: no charge


def test_oversize_tall_and_long_sizes_add_25_percent():
    assert moa.oversize("shirt", "3XL") == "oversize" and moa.oversize("shirt", "XXXL") == "oversize"
    assert moa.oversize("shirt", "2XL") == "" and moa.oversize("shirt", "XLT") == "tall"
    assert moa.oversize("shirt", "L", "TALL") == "tall" and moa.oversize("jacket", "4X") == "oversize"
    assert moa.oversize("pants", "42", "30") == "oversize" and moa.oversize("pants", "40", "34") == "long"
    assert moa.oversize("pants", "38", "32") == ""
    assert moa.oversize("coverall", "52", "R") == "oversize" and moa.oversize("coverall", "46", "L") == "long"
    assert moa.oversize("coverall", "46 LNG") == "long" and moa.oversize("coverall", "50", "R") == ""


def test_the_command_reads_barcodes_mats_and_dates():
    c = moa.parse_command("Donna MOA lost 4729628 000004729630 mat 3x10 2 since 1/5/2027")
    assert c == {"what": "lost", "barcodes": ["4729628", "000004729630"], "mats": [("3x10", 2, date(2027, 1, 5))]}
    assert moa.parse_command("donna moa damaged 4729629")["what"] == "damaged"
    assert moa.parse_command("Donna lost 123") is None


def test_values_and_accounts(m, tmp_path):
    v = moa.load_values(str(tmp_path))
    assert v["by_sku"]["2-CT10NV"]["value"] == 38.5 and v["mats"]["3x10"]["item"] == "B1"
    assert moa.is_moa("4321-1-00001") and moa.is_moa("4321") and not moa.is_moa("2000-1-00001")


def test_a_receipt_in_test_mode_without_a_test_address_emails_nobody_and_shows_no_prices_in_slack(m):
    slack, d, sent = m
    said = d.moa().receipt("lost", ["4729628", "4729629", "4729631", "9999999"], now=ts(2027, 7, 6))
    assert not sent
    assert "MOA-R-" in said and "Street Maintenance: 2 item(s)" in said and "test mode: not emailed" in said
    assert "pat@muni.example" in said
    assert "2-ZZ99 has no replacement value" in said and "isn't an MOA account" in said
    card = slack.msgs["CSTOCK"][-1]["text"]
    assert "MOA receipt" in card and "$" not in card
    rec = next(iter(d.moa().load()["receipts"].values()))
    # 4729628: since 1/5/2027, 6 months, 38.50 * .82; 4729629: 54 chest = oversize, 18 months, 48.13 * .46
    assert [ln["amount"] for ln in rec["lines"]] == [31.57, 22.14] and rec["lines"][1]["uplift"] == "oversize"
    assert os.path.exists(os.path.join(d.data_dir, f"{rec['ref']}.pdf"))


def test_a_receipt_in_test_mode_goes_only_to_the_test_address_with_the_pdf(m, monkeypatch):
    slack, d, sent = m
    monkeypatch.setenv("MOA_TEST_TO", "scott@example.com")
    d.moa().receipt("damaged", ["4729630"], [("3x10", 1, date(2027, 1, 5))], now=ts(2027, 2, 10))
    assert [s["to"] for s in sent] == ["scott@example.com"]
    s = sent[0]
    assert s["subject"].startswith("Snow White Linen: [TEST – would go to pat@muni.example] Loss and damage receipt")
    assert s["attachments"][0]["filename"].endswith(".pdf") and s["attachments"][0]["content"][:4] == b"%PDF"
    assert "Damaged items go to you for inspection" in s["text"] and "next delivery (" in s["text"]
    rec = next(iter(d.moa().load()["receipts"].values()))
    assert rec["total"] == 171.45  # 1/5 -> 2/10 is 1 whole month: 15.00 * .97 = 14.55, 161.75 * .97 = 156.90


def test_live_mode_emails_the_designee(m, monkeypatch):
    slack, d, sent = m
    monkeypatch.setenv("MOA_TEST", "off")
    d.moa().receipt("lost", ["4729628"], now=ts(2027, 1, 10))
    assert [s["to"] for s in sent] == ["pat@muni.example"] and "[TEST" not in sent[0]["subject"]
    assert "Hello Pat Designee" in sent[0]["text"] and "sign it and reply" in sent[0]["text"]


def test_slack_command_by_dm_from_the_office(m, monkeypatch):
    slack, d, sent = m
    monkeypatch.setattr(d, "is_office", lambda u: u == "U2")
    slack.msgs["DSONJA"] = []
    ev = slack.say("DSONJA", "U2", "Donna MOA lost 4729628")
    assert d.dm(dict(ev, channel="DSONJA")) == "moa receipt"
    assert "MOA-R-" in slack.msgs["DSONJA"][-1]["text"]
    slack.msgs["DOTHER"] = []
    ev = slack.say("DOTHER", "U1", "Donna MOA lost 4729628")
    assert d.dm(dict(ev, channel="DOTHER")) != "moa receipt"  # a driver can't


def test_inventory_scan_sends_the_quarterly_report_and_the_follow_up_after_two_weeks(m, monkeypatch):
    slack, d, sent = m
    monkeypatch.setenv("MOA_TEST_TO", "scott@example.com")
    monkeypatch.setattr("time.time", lambda: ts(2027, 4, 1))
    out = d.inventory().new({"account": MOA, "who": "Kirk", "barcodes": ["4729628", "4729631"]})
    assert out["ok"] and out["missing"] == 2
    rep = next(iter(d.moa().load()["reports"].values()))
    assert [ln["barcode"] for ln in rep["missing"]] == ["000004729629", "000004729630"]
    assert rep["window_ends"] == "2027-04-15" and rep["in_service"] == 4
    assert {e["employee"]: (e["issued"], e["missing"]) for e in rep["employees"]} == {"Mike Example": (2, 1),
                                                                                      "Ann Other": (2, 1)}
    assert "Quarterly garment inventory" in sent[-1]["subject"] and sent[-1]["to"] == "scott@example.com"
    assert "please let us know about any you find by 04/15/2027".lower() in sent[-1]["text"].lower()
    card = next(x["text"] for x in slack.msgs["CSTOCK"] if "MOA inventory report" in x["text"])
    assert "2 missing" in card and "$" not in card
    # someone finds 4729630 a week later
    monkeypatch.setattr("time.time", lambda: ts(2027, 4, 8))
    d.inventory().new({"account": MOA, "who": "Kirk", "barcodes": ["4729630"]})
    assert d.moa().pass_(ts(2027, 4, 14)) == []  # window still open
    out = d.moa().pass_(ts(2027, 4, 16))
    assert any(x.startswith(rep["ref"] + ": 1 to invoice") for x in out)
    dm = slack.msgs["DOWNER"][-1]["text"]
    assert "1 still missing" in dm and "000004729629" in dm and "$" in dm
    assert d.moa().pass_(ts(2027, 4, 17)) == [] or all(not x.startswith(rep["ref"]) for x in d.moa().pass_(ts(2027, 4, 17)))


def test_quarterly_reminder_once_per_period(m, monkeypatch):
    slack, d, sent = m
    monkeypatch.setenv("MOA_CONTRACT_START", "2027-01-01")
    assert d.moa().pass_(ts(2027, 3, 1)) == []  # more than 2 weeks before 4/1
    assert d.moa().pass_(ts(2027, 3, 20)) == ["reminded 1"]
    assert "due by 04/01/2027" in slack.msgs["CSTOCK"][-1]["text"]
    assert d.moa().pass_(ts(2027, 3, 21)) == []
