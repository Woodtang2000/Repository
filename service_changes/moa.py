"""Municipality of Anchorage garment contract (ITB 2026B096, won 12/11/2026): loss and damage receipts and the quarterly
inventory report, emailed to each department's designee (Scott, 12/11: "these can be done via automated emails").

What the contract asks (ITB 2026B096 Specifications, Garments 1, 5, 6, 7):
- A full inventory of every MOA department every 3 months (the period starts at contract execution), and an itemized
  report to each Department Designee within 7 days: employee, garments issued, date placed in service, what's missing,
  how many, and the itemized DEPRECIATED replacement cost of what's missing. The department then has 2 weeks to find
  them; after that we replace them and invoice the department.
- Lost or damaged garments are paid only with a report or receipt signed by the department: employee, items, garment
  type, quantity, date placed in service and the depreciated replacement cost of each, by the next scheduled delivery.
- Replacement value = our bid's Garments and Mats Price Schedule; oversize and tall/long sizes add 25%. Depreciation is
  3% a month from the date WE first placed the item into service (not the date the MOA got it); nothing after 3 years.
- Fair wear and tear, size changes and repairs are never charged, so they never get a receipt.

Prices: Donna never tells prices to customers, drivers or office staff (GOALS rule 3), with ONE exception Scott approved
12/11: replacement values on MOA receipts and inventory reports, each department seeing only its own employees. The
Slack cards in #stockroom carry counts, never dollars; the follow-up with dollars goes to Scott by DM.

Settings (/etc/service-desk.env):
  MOA_ACCOUNTS        Alliant account numbers of the MOA departments, comma separated; "4321" also covers 4321-1, 4321-2…
  MOA_CONTRACT_START  the contract's execution date (YYYY-MM-DD): the 3-month inventory periods count from it
  MOA_TEST            "on" (default) until Scott switches it off: emails go only to MOA_TEST_TO, marked TEST
  MOA_TEST_TO         where test emails go (comma separated); empty: no email at all, only the Slack card
Data (service_changes/data/, never git: it holds prices):
  moa_replacement_values.csv  item,kind,description,skus,value — skus are the Alliant SKUs (space separated) that are
                              that bid item; kind is shirt, pants, coverall, jacket, labcoat, mat or other
  moa_designees.csv           account,department,name,email — the department's designee(s); without a row Donna uses
                              the account's linked contacts (customer_emails.csv), then its Alliant card

Slack (Scott, Bill or #stockroom): "Donna MOA lost 123456 234567", "Donna MOA damaged 345678",
mats: "Donna MOA lost mat 3x10 2 since 1/5/2027". Command line:
  python -m service_changes.moa receipt --data service_changes/data --kind lost 123456 234567 --out receipt.pdf
"""
import argparse
import csv
import json
import os
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta

from .context import ALASKA

FILE = "moa.json"
RATE = 0.03          # per month
MAX_MONTHS = 36      # no charge for items placed into service more than 3 years earlier
UPLIFT = 0.25        # oversize and tall/long sizes
REPORT_DAYS = 7      # report due within 7 days of the inventory
GRACE_DAYS = 14      # the department has 2 weeks to account for missing items
REMIND_DAYS = 14     # remind #stockroom this long before a 3-month period ends with no inventory yet
KINDS = ("shirt", "pants", "coverall", "jacket", "labcoat", "mat", "other")


# ---------- settings ----------

def test_mode() -> bool:
    return os.environ.get("MOA_TEST", "on").lower() not in ("off", "0", "no", "false")


def test_to() -> list[str]:
    return [e.strip() for e in os.environ.get("MOA_TEST_TO", "").split(",") if e.strip()]


def _accounts() -> set[str]:
    return {a.strip() for a in os.environ.get("MOA_ACCOUNTS", "").split(",") if a.strip()}


def is_moa(account: str | None) -> bool:
    acct = (account or "").strip()
    return bool(acct) and any(acct == a or acct.split("-")[0] == a for a in _accounts())


def contract_start() -> date | None:
    return parse_date(os.environ.get("MOA_CONTRACT_START", ""))


# ---------- dates and depreciation ----------

def parse_date(s) -> date | None:
    """2027-01-05, 01/05/2027, 1/5/27, or an Alliant datetime ("2027-01-05 00:00:00")."""
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    s = str(s or "").strip()
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    try:
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})$", s)
        if m:
            y = int(m.group(3))
            return date(y + 2000 if y < 100 else y, int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None
    return None


def months_in_service(start: date, on: date) -> int:
    """Whole months completed from start to on (1/15 -> 2/14 is 0, 2/15 is 1)."""
    if on <= start:
        return 0
    n = (on.year - start.year) * 12 + on.month - start.month
    if on.day < start.day:
        n -= 1
    return max(0, n)


def depreciated(value: float, start: date | None, on: date, uplift: bool = False) -> dict:
    """{full, months, left (share of value left), amount}: value (+25% if uplift) less 3% a month; 0 from 36 months.
    Without a start date nothing can be charged (the contract needs the date placed in service)."""
    full = round(value * (1 + UPLIFT if uplift else 1), 2)
    if start is None:
        return {"full": full, "months": None, "left": 0.0, "amount": 0.0}
    m = months_in_service(start, on)
    left = 0.0 if m >= MAX_MONTHS else max(0.0, 1 - RATE * m)
    return {"full": full, "months": m, "left": round(left, 4), "amount": round(full * left, 2)}


# ---------- oversize, tall and long ----------

def kind_of(text: str) -> str:
    t = (text or "").lower()
    if "coverall" in t:
        return "coverall"
    if "lab coat" in t or "labcoat" in t:
        return "labcoat"
    if "jacket" in t:
        return "jacket"
    if re.search(r"\b(pants?|jeans?|trousers?|dungarees?)\b", t):
        return "pants"
    if "shirt" in t:
        return "shirt"
    if "mat" in t.split() or re.search(r"\bmat\b", t):
        return "mat"
    return "other"


def _xl(size: str) -> int:
    """How many X's: XL 1, 2XL/XXL 2, 3XL/XXXL/3X 3 …; 0 for anything smaller or not a letter size."""
    s = size.upper().replace(" ", "")
    m = re.match(r"(\d)X", s)
    if m:
        return int(m.group(1))
    m = re.match(r"(X+)L", s)
    return len(m.group(1)) if m else 0


def _num(s: str) -> int:
    m = re.match(r"\s*(\d{2,3})", s or "")
    return int(m.group(1)) if m else 0


def oversize(kind: str, size_a: str, size_b: str = "") -> str:
    """Why this garment's replacement value is +25%, or "" (Specifications 3, and the bid's schedule note):
    oversize: shirts and jackets 3XL and up, pants waist 42 and up, coveralls chest 52 and up;
    tall/long: a T on a letter size (LT, 2XLT), a long length on coveralls (L, LG, LNG, LONG, T, TALL), an inseam of
    34 or more on pants. Lengths as Alliant's sizes show them (size_a, size_b); check with Scott before going live."""
    a, b = (size_a or "").upper().strip(), (size_b or "").upper().strip()
    length = re.sub(r"[^A-Z]", "", b)
    if kind in ("shirt", "jacket", "labcoat"):
        if _xl(a) >= 3:
            return "oversize"
        if re.fullmatch(r"(?:\d?X*L|[SM])T", a.replace(" ", "")) or length in ("T", "TALL", "LT"):
            return "tall"
    elif kind == "pants":
        if _num(a) >= 42:
            return "oversize"
        if _num(b) >= 34 or length in ("L", "LONG", "T", "TALL"):
            return "long"
    elif kind == "coverall":
        if _num(a) >= 52:
            return "oversize"
        if length in ("L", "LG", "LNG", "LONG", "T", "TALL") or re.search(r"\d\s*(?:L|LG|LNG|T)$", a):
            return "long"
    return ""


# ---------- the replacement values (the bid's price schedule) ----------

def load_values(data_dir: str) -> dict:
    """{"by_sku": {sku: row}, "mats": {"3x10": row, …}, "rows": [...]}; empty when the file isn't there yet."""
    out = {"by_sku": {}, "mats": {}, "rows": []}
    path = os.path.join(data_dir, "moa_replacement_values.csv")
    if not os.path.exists(path):
        return out
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
            try:
                r["value"] = float(re.sub(r"[^\d.]", "", r.get("value", "")) or "nan")
            except ValueError:
                continue
            if r["value"] != r["value"]:  # blank value: not usable
                continue
            r["kind"] = (r.get("kind") or kind_of(r.get("description", ""))).lower()
            out["rows"].append(r)
            for s in re.split(r"[\s|;,]+", r.get("skus", "")):
                if s:
                    out["by_sku"][s.upper()] = r
            if r["kind"] == "mat":
                for key in _mat_keys(r.get("description", "") + " " + r.get("item", "")):
                    out["mats"].setdefault(key, r)
    return out


def _mat_keys(text: str) -> list[str]:
    """"3' x 10'" -> ["3x10"]; "3x5 or 3x4" -> ["3x5", "3x4"]; "logo" -> ["logo"]."""
    t = text.lower().replace("'", "").replace("’", "")
    keys = [f"{a}x{b}" for a, b in re.findall(r"(\d+)\s*x\s*(\d+)", t)]
    if "logo" in t:
        keys.append("logo")
    return keys


# ---------- who gets it ----------

def designees(alliant, account: str, data_dir: str) -> tuple[str, list[str], str]:
    """(department, emails, designee name) for an MOA account: moa_designees.csv first (this account, else its base
    number), then the account's linked contacts / Alliant card."""
    rows = []
    path = os.path.join(data_dir, "moa_designees.csv")
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = [{k.strip(): (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(f)]
    mine = [r for r in rows if r.get("account") == account] or [r for r in rows if r.get("account") == account.split("-")[0]]
    cust = next((c for c in alliant.customers if c.account == account), None)
    dept = next((r["department"] for r in mine if r.get("department")), "") or (cust.name if cust else account)
    emails = [r["email"].lower() for r in mine if "@" in r.get("email", "")]
    if not emails:
        from .context import customer_emails
        emails = customer_emails(alliant, account, data_dir)
    names = ", ".join(r["name"] for r in mine if r.get("name"))
    return dept, list(dict.fromkeys(emails)), names


def _wearer_name(alliant, account: str, wearer: str) -> str:
    from .uniform import nice
    w = next((w for w in alliant.wearers.get(account, []) if w.employee == wearer), None)
    return nice(w.name) if w and w.name else (f"Wearer #{wearer}" if wearer else "")


# ---------- lines ----------

def garment_line(alliant, values: dict, barcode: str, on: date, account: str = "") -> dict:
    """One garment's line: who, what, size, in service since, value, +25% why, depreciated amount; or a problem."""
    from .uniform import describe
    b = re.sub(r"\D", "", barcode or "")
    row = alliant.garment(b) if b else None
    if not row:
        return {"barcode": b, "problem": "not in service in Alliant's last file"}
    acct = row.get("cust_code", "")
    if account and acct != account:
        return {"barcode": b, "problem": f"on account {acct}, not {account}"}
    if not is_moa(acct):
        return {"barcode": b, "problem": f"account {acct} isn't an MOA account"}
    item, size = describe(row)
    sku = (row.get("sku") or "").upper()
    v = values["by_sku"].get(sku)
    kind = (v or {}).get("kind") or kind_of(item)
    why = oversize(kind, row.get("size_a", ""), row.get("size_b", ""))
    start = parse_date(row.get("in_service_date"))
    line = {"barcode": row.get("barcode") or b, "account": acct, "wearer": row.get("wearer", ""),
            "employee": _wearer_name(alliant, acct, row.get("wearer", "")), "garment": item, "size": size, "sku": sku,
            "bid_item": (v or {}).get("item", ""), "since": start.isoformat() if start else "", "uplift": why, "qty": 1}
    if not v:
        return {**line, "problem": f"SKU {sku or '?'} has no replacement value in moa_replacement_values.csv"}
    if not start:
        return {**line, "problem": "Alliant has no date placed in service"}
    return {**line, **depreciated(v["value"], start, on, bool(why))}


def mat_line(values: dict, size: str, qty: int, since: date | None, on: date) -> dict:
    key = (_mat_keys(size) or [size.lower().strip()])[0]
    v = values["mats"].get(key)
    line = {"barcode": "", "employee": "", "garment": f"Walk-off mat {size}", "size": "", "sku": "",
            "bid_item": (v or {}).get("item", ""), "since": since.isoformat() if since else "", "uplift": "", "qty": qty}
    if not v:
        return {**line, "problem": f"no replacement value for a {size} mat"}
    if not since:
        return {**line, "problem": "say when the mat was placed in service (… since 1/5/2027)"}
    d = depreciated(v["value"], since, on)
    return {**line, **d, "amount": round(d["amount"] * qty, 2)}


def money(x) -> str:
    return f"${x:,.2f}"


# ---------- documents ----------

def _pdf_lines(lines: list[dict], with_employee: bool = True):
    from xml.sax.saxutils import escape
    brand = _brand()
    from reportlab.lib.units import inch
    head = (["Employee"] if with_employee else []) + ["Garment / item", "Size", "Barcode", "Qty", "Placed in service",
                                                      "Months", "Replacement value", "Depreciated cost"]
    rows = [head]
    for ln in lines:
        rows.append(([brand.P(escape(ln["employee"]))] if with_employee else []) + [
            brand.P(escape(ln["garment"] + (f" ({ln['uplift']} +25%)" if ln.get("uplift") else ""))),
            escape(ln["size"]), ln["barcode"], str(ln["qty"]), _us(ln["since"]), str(ln.get("months", "")),
            money(ln["full"]), money(ln["amount"])])
    total = round(sum(ln["amount"] for ln in lines), 2)
    rows.append(([""] if with_employee else []) + ["Total", "", "", str(sum(ln["qty"] for ln in lines)), "", "", "",
                                                   money(total)])
    w = [1.25, 1.75, 0.55, 0.95, 0.35, 0.8, 0.5, 0.75, 0.8] if with_employee else [2.6, 0.7, 1.0, 0.4, 0.85, 0.5, 0.85, 0.8]
    return brand.table(rows, [x * inch for x in w], total_row=True), total


def _us(iso: str) -> str:
    d = parse_date(iso)
    return d.strftime("%m/%d/%Y") if d else ""


def _brand():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "brand"))
    import brand
    return brand


RULES = ("Replacement values are from the Garments and Mats Price Schedule in Snow White Linen's bid (ITB 2026B096); "
         "oversize and tall/long sizes add 25%. Each is depreciated 3% per month from the date Snow White Linen first "
         "placed it into service, with no charge after 3 years (Specifications, Garments 5 and 6). Fair wear and tear, "
         "size changes and repairs are never charged.")


def receipt_pdf(rec: dict, path: str) -> str:
    brand = _brand()
    from xml.sax.saxutils import escape
    from reportlab.platypus import Spacer, Table
    title = "Loss and Damage Receipt"
    doc = brand.document(path, title, footer=f"{rec['ref']} · ITB 2026B096", companies=("sw",))
    story = brand.header(title, f"Municipality of Anchorage · {rec['department']}", companies=("sw",))
    story.append(brand.P(f"<b>Reported:</b> {escape(rec['what'].title())} · <b>Date:</b> {_us(rec['on'])} · "
                         f"<b>Receipt:</b> {rec['ref']}", brand.BODY))
    story.append(Spacer(1, 8))
    t, _ = _pdf_lines(rec["lines"])
    story += [t, Spacer(1, 8), brand.P(RULES, brand.NOTE), Spacer(1, 6),
              brand.P("Damage is a single occurrence that leaves an item unrepairable and unsuited for service. Damaged "
                      "items go to the Department Designee for inspection no later than the next scheduled delivery.",
                      brand.NOTE), Spacer(1, 22)]
    sig = Table([["MOA Department Representative (signature)", "Printed name", "Date"],
                 ["\n\n_______________________________", "\n\n_______________________", "\n\n__________"]],
                colWidths=[230, 170, 100])
    story.append(sig)
    doc.build(story)
    return path


def inventory_pdf(rep: dict, path: str) -> str:
    brand = _brand()
    from xml.sax.saxutils import escape
    from reportlab.lib.units import inch
    from reportlab.platypus import Spacer
    title = "Quarterly Garment Inventory"
    doc = brand.document(path, title, footer=f"{rep['ref']} · ITB 2026B096", companies=("sw",))
    story = brand.header(title, f"Municipality of Anchorage · {rep['department']}", companies=("sw",))
    story.append(brand.P(f"<b>Inventory completed:</b> {_us(rep['on'])} · <b>Report:</b> {rep['ref']} · "
                         f"<b>Garments in service:</b> {rep['in_service']} · <b>Missing:</b> {len(rep['missing'])}",
                         brand.BODY))
    story += brand.section("Garments issued, by employee")
    rows = [["Employee", "Garments issued", "Placed in service", "Missing"]]
    for e in rep["employees"]:
        rows.append([brand.P(escape(e["employee"])), str(e["issued"]),
                     _us(e["first"]) + (f" – {_us(e['last'])}" if e["last"] != e["first"] else ""), str(e["missing"])])
    story.append(brand.table(rows, [2.6 * inch, 1.2 * inch, 2.0 * inch, 1.0 * inch]))
    story += brand.section("Missing from inventory")
    if rep["missing"]:
        t, _ = _pdf_lines(rep["missing"])
        story += [t, Spacer(1, 6),
                  brand.P(f"Please account for these items by <b>{_us(rep['window_ends'])}</b> (2 weeks). Items still "
                          "missing after that date will be replaced and invoiced to the department at the depreciated "
                          "cost shown.", brand.BODY)]
    else:
        story.append(brand.P("Nothing is missing. Thank you!", brand.BODY))
    if rep.get("problems"):
        story += brand.section("Being checked by Snow White Linen")
        story.append(brand.P(escape(f"{len(rep['problems'])} missing item(s) are being checked and are not listed above."),
                             brand.NOTE))
    story += [Spacer(1, 8), brand.P(RULES, brand.NOTE)]
    doc.build(story)
    return path


# ---------- the desk side: emails, state, Slack ----------

COMMAND = re.compile(r"^\s*donna,?\s+moa\s+(lost|damaged?|damage)\b(.*)$", re.I | re.S)


def parse_command(text: str) -> dict | None:
    """"Donna MOA lost 123456 234567 mat 3x10 2 since 1/5/2027" -> {"what", "barcodes", "mats": [(size, qty, since)]}."""
    m = COMMAND.match(text or "")
    if not m:
        return None
    what = "lost" if m.group(1).lower() == "lost" else "damaged"
    rest = m.group(2)
    mats = []
    for mm in re.finditer(r"\bmats?\s+(logo|\d+\s*x\s*\d+)(?:\s+(?:x\s*)?(\d+))?(?:\s+since\s+(\S+))?", rest, re.I):
        mats.append((mm.group(1).replace(" ", ""), int(mm.group(2) or 1), parse_date(mm.group(3))))
    rest = re.sub(r"\bmats?\s+(logo|\d+\s*x\s*\d+)(?:\s+(?:x\s*)?\d+)?(?:\s+since\s+\S+)?", " ", rest, flags=re.I)
    rest = re.sub(r"\bsince\s+\S+", " ", rest, flags=re.I)
    barcodes = list(dict.fromkeys(re.findall(r"\b\d{4,12}\b", rest)))
    return {"what": what, "barcodes": barcodes, "mats": mats}


def _today(now: float | None = None) -> date:
    return datetime.fromtimestamp(now or time.time(), ALASKA).date()


class Moa:
    def __init__(self, desk):
        self.desk = desk
        self.lock = threading.Lock()

    # state
    @property
    def path(self) -> str:
        return os.path.join(self.desk.data_dir, FILE)

    def load(self) -> dict:
        try:
            return json.load(open(self.path))
        except (OSError, ValueError):
            return {"seq": 100, "receipts": {}, "reports": {}, "reminded": {}}

    def save(self, data: dict) -> None:
        with open(self.path + ".tmp", "w") as f:
            json.dump(data, f)
        os.replace(self.path + ".tmp", self.path)

    def _ref(self, prefix: str) -> str:
        with self.lock:
            data = self.load()
            data["seq"] = int(data.get("seq", 100)) + 1
            self.save(data)
            return f"{prefix}-{data['seq']}"

    def _keep(self, section: str, ref: str, rec: dict) -> None:
        with self.lock:
            data = self.load()
            data.setdefault(section, {})[ref] = rec
            data[section] = dict(list(data[section].items())[-1000:])
            self.save(data)

    def channel(self) -> str:
        from .new_accounts import STOCKROOM_ID
        return os.environ.get("MOA_CHANNEL_ID") or os.environ.get("INVENTORY_CHANNEL_ID", STOCKROOM_ID)

    def values(self) -> dict:
        return load_values(self.desk.data_dir)

    # email
    def _email(self, to: list[str], subject: str, body: str, pdf_path: str, key: str) -> str:
        """Sends (or, in test mode, sends to MOA_TEST_TO only). Returns what happened, for the card."""
        from . import bird
        real = list(to)
        if test_mode():
            to = test_to()
            subject = f"[TEST – would go to {', '.join(real) or 'nobody: no designee email'}] {subject}"
            if not to:
                return f"test mode: not emailed (would go to {', '.join(real) or 'nobody: no designee email yet'})"
        if not to:
            return "not emailed: no designee email on file (moa_designees.csv)"
        att = [{"filename": os.path.basename(pdf_path), "content": open(pdf_path, "rb").read()}]
        for e in to:
            bird.send(e, f"Snow White Linen: {subject}", body + "\n\nThank you,\n\n" + bird.signature("Snow White Linen"),
                      company="Snow White Linen", attachments=att, key=f"{key}/{e}")
        return ("test mode: emailed " if test_mode() else "emailed ") + ", ".join(to)

    def _next_day(self, account: str) -> str:
        from .inventory import FULL, count_day
        return FULL.get(count_day(self.desk.alliant, account), "")

    # receipts
    def receipt(self, what: str, barcodes: list[str], mats: list[tuple] = (), account: str = "",
                now: float | None = None, who: str = "") -> str:
        """Builds the receipt(s), one per department, emails each designee, posts the card. Returns the reply text."""
        on = _today(now)
        values = self.values()
        if not values["rows"]:
            return "I can't make MOA receipts yet: moa_replacement_values.csv (the bid's price schedule) isn't in my data."
        lines = [garment_line(self.desk.alliant, values, b, on, account) for b in barcodes]
        problems = [ln for ln in lines if ln.get("problem")]
        good = [ln for ln in lines if not ln.get("problem")]
        if mats:
            acct = account or next((ln["account"] for ln in good), "") or (sorted(_accounts())[0] if len(_accounts()) == 1 else "")
            for size, qty, since in mats:
                ln = mat_line(values, size, qty, since, on)
                (problems if ln.get("problem") else good).append({**ln, "account": acct})
        by_acct: dict[str, list[dict]] = {}
        for ln in good:
            if not ln.get("account"):
                problems.append({**ln, "problem": "which MOA account? add account to the command"})
            else:
                by_acct.setdefault(ln["account"], []).append(ln)
        said = []
        for acct, lns in by_acct.items():
            dept, to, names = designees(self.desk.alliant, acct, self.desk.data_dir)
            ref = self._ref("MOA-R")
            rec = {"ref": ref, "account": acct, "department": dept, "what": what, "on": on.isoformat(), "lines": lns,
                   "total": round(sum(ln["amount"] for ln in lns), 2), "who": who, "at": time.time()}
            pdf = receipt_pdf(rec, os.path.join(self.desk.data_dir, f"{ref}.pdf"))
            day = self._next_day(acct)
            body = (f"Hello{(' ' + names) if names else ''},\n\nAttached is loss and damage receipt {ref} for {dept}: "
                    f"{sum(ln['qty'] for ln in lns)} item(s) reported {what}. It lists each employee, the item, the date we "
                    "placed it in service and its depreciated replacement cost, as the contract asks.\n\n"
                    f"Please review it, sign it and reply with the signed copy{f' before our next delivery ({day})' if day else ''}. "
                    + ("Damaged items go to you for inspection by then too. " if what == "damaged" else "")
                    + "If anything on it isn't right, just reply and tell us.")
            sent = self._email(to, f"Loss and damage receipt {ref} – {dept}", body, pdf, f"moa-receipt/{ref}")
            rec["sent"] = sent
            self._keep("receipts", ref, rec)
            card = (f"🧾 *MOA receipt {ref}* · {dept} ({acct}): {sum(ln['qty'] for ln in lns)} item(s) {what}. {sent}."
                    + (" Signed copy back by the next delivery, then it goes with the invoice." if not test_mode() else ""))
            self.desk.post(self.channel(), card, {"kind": "moa_receipt", "request_id": ref})
            said.append(f"{ref} for {dept}: {sum(ln['qty'] for ln in lns)} item(s), {sent}")
        if problems:
            said.append("Not on a receipt (fix and send again):\n" + "\n".join(
                f"• {ln.get('barcode') or ln.get('garment')}: {ln['problem']}" for ln in problems[:20]))
        return "\n".join(said) or "Nothing to put on a receipt."

    # quarterly inventory
    def inventory_report(self, scan: dict, now: float | None = None) -> dict | None:
        """After an inventory scan of an MOA account (inventory.py's record): the report to the designee, with the
        missing garments' depreciated costs and the 2-week deadline. None if it isn't an MOA account."""
        acct = scan.get("account", "")
        if not is_moa(acct):
            return None
        on = _today(now or scan.get("at"))
        values = self.values()
        alliant = self.desk.alliant
        from .inventory import in_service
        garments = in_service(alliant, acct)
        missing_set = {b.zfill(12) for b in scan.get("missing", [])}
        lines = [garment_line(alliant, values, b, on, acct) for b in scan.get("missing", [])]
        problems = [ln for ln in lines if ln.get("problem")]
        missing = [ln for ln in lines if not ln.get("problem")]
        emps: dict[str, dict] = {}
        for g in garments:
            w = g.get("wearer", "")
            e = emps.setdefault(w, {"employee": _wearer_name(alliant, acct, w), "issued": 0, "missing": 0, "dates": []})
            e["issued"] += 1
            e["missing"] += (g.get("barcode") or "").zfill(12) in missing_set
            d = parse_date(g.get("in_service_date"))
            if d:
                e["dates"].append(d)
        employees = sorted(({"employee": e["employee"], "issued": e["issued"], "missing": e["missing"],
                             "first": min(e["dates"]).isoformat() if e["dates"] else "",
                             "last": max(e["dates"]).isoformat() if e["dates"] else ""} for e in emps.values()),
                           key=lambda e: e["employee"].split()[-1:] + [e["employee"]])
        dept, to, names = designees(alliant, acct, self.desk.data_dir)
        ref = self._ref("MOA-INV")
        rep = {"ref": ref, "scan": scan.get("ref", ""), "account": acct, "department": dept, "on": on.isoformat(),
               "in_service": len(garments), "employees": employees, "missing": missing, "problems": problems,
               "window_ends": (on + timedelta(days=GRACE_DAYS)).isoformat(), "followed_up": False, "at": time.time()}
        pdf = inventory_pdf(rep, os.path.join(self.desk.data_dir, f"{ref}.pdf"))
        body = (f"Hello{(' ' + names) if names else ''},\n\nAttached is the quarterly garment inventory for {dept} "
                f"({ref}, counted {_us(rep['on'])}): {len(garments)} garments in service"
                + (f", {len(missing)} missing. The report lists each missing item with its employee, the date we placed it "
                   f"in service and its depreciated replacement cost. Please let us know about any you find by "
                   f"{_us(rep['window_ends'])}; after that we'll replace the rest and invoice them."
                   if missing else ", nothing missing. Thank you!")
                + "\n\nQuestions? Just reply to this email.")
        rep["sent"] = self._email(to, f"Quarterly garment inventory {ref} – {dept}", body, pdf, f"moa-inventory/{ref}")
        self._keep("reports", ref, rep)
        self.desk.post(self.channel(), f"📋 *MOA inventory report {ref}* · {dept} ({acct}): {len(garments)} in service, "
                       f"{len(missing)} missing" + (f", {len(problems)} to check" if problems else "")
                       + f". {rep['sent']}." + (f" Two weeks to find them: {_us(rep['window_ends'])}." if missing else ""),
                       {"kind": "moa_inventory", "request_id": ref})
        if problems:
            self._dm_owner(f"MOA inventory {ref} ({dept}): {len(problems)} missing garment(s) left off the report:\n"
                           + "\n".join(f"• {ln.get('barcode')}: {ln['problem']}" for ln in problems[:20]))
        return rep

    def _dm_owner(self, text: str) -> None:
        try:
            owner = os.environ.get("OWNER_SLACK_ID", "U4KFSQCDQ").split(",")[0].strip()
            im = self.desk.slack.conversations_open(users=owner)["channel"]["id"]
            self.desk.slack.chat_postMessage(channel=im, text=text[:3900])
        except Exception as e:
            print(time.strftime("%H:%M"), "moa dm:", str(e)[:200], flush=True)

    def _found_since(self, account: str, since: float) -> set[str]:
        """Barcodes scanned on the account in inventories after `since` (inventory.json): found, not missing."""
        try:
            scans = json.load(open(os.path.join(self.desk.data_dir, "inventory.json"))).get("scans", {})
        except (OSError, ValueError):
            return set()
        return {b.zfill(12) for s in scans.values() if s.get("account") == account and s.get("at", 0) > since
                for b in s.get("enter", [])}

    def pass_(self, now: float | None = None) -> list[str]:
        """Hourly: (1) a report's 2 weeks are up: what to replace and invoice, to Scott by DM with the dollars, a count
        in #stockroom; (2) a 3-month period ends within 2 weeks and an MOA account has no inventory yet: remind
        #stockroom once."""
        if not _accounts():
            return []
        now = now or time.time()
        today = _today(now)
        out = []
        data = self.load()
        for ref, rep in data.get("reports", {}).items():
            if rep.get("followed_up") or today <= parse_date(rep["window_ends"]):
                continue
            found = self._found_since(rep["account"], rep.get("at", 0))
            still = [ln for ln in rep["missing"] if ln["barcode"].zfill(12) not in found]
            with self.lock:
                d = self.load()
                d["reports"][ref]["followed_up"] = True
                d["reports"][ref]["to_invoice"] = [ln["barcode"] for ln in still]
                self.save(d)
            if still:
                self._dm_owner(f"🧾 *MOA {ref}* · {rep['department']} ({rep['account']}): the 2 weeks are up. "
                               f"{len(still)} still missing, {money(sum(ln['amount'] for ln in still))} to invoice:\n"
                               + "\n".join(f"• {ln['employee']}: {ln['garment']} {ln['size']} #{ln['barcode']}, "
                                           f"{money(ln['amount'])}" for ln in still[:40]))
                self.desk.post(self.channel(), f"🔁 *MOA {ref}* · {rep['department']}: 2 weeks are up, {len(still)} "
                               "garment(s) still missing. Replace them; Scott has the invoice list.",
                               {"kind": "moa_followup", "request_id": ref})
            out.append(f"{ref}: {len(still)} to invoice")
        start = contract_start()
        if start and today >= start:
            k = months_in_service(start, today) // 3
            ends = _add_months(start, 3 * (k + 1))
            begins = _add_months(start, 3 * k)
            if (ends - today).days <= REMIND_DAYS:
                done = {r["account"] for r in data.get("reports", {}).values() if parse_date(r["on"]) >= begins}
                todo = sorted(a for a in self._all_moa() if a not in done)
                key = begins.isoformat()
                if todo and data.get("reminded", {}).get(key) is None:
                    with self.lock:
                        d = self.load()
                        d.setdefault("reminded", {})[key] = time.time()
                        self.save(d)
                    self.desk.post(self.channel(), f"⏰ *MOA quarterly inventory* due by {_us(ends.isoformat())}: "
                                   f"{len(todo)} department account(s) not counted yet ({', '.join(todo[:15])}). Scan them "
                                   "on the inventory page; I send each department its report.", {"kind": "moa_reminder"})
                    out.append(f"reminded {len(todo)}")
        return out

    def _all_moa(self) -> list[str]:
        return [c.account for c in self.desk.alliant.customers if is_moa(c.account)]


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    import calendar
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


# ---------- command line (try it on the feed files without Slack or email) ----------

def main(argv=None) -> None:
    from .context import Alliant
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("receipt", help="a loss and damage receipt PDF")
    r.add_argument("--data", default=os.path.join(os.path.dirname(__file__), "data"))
    r.add_argument("--kind", choices=("lost", "damaged"), default="lost")
    r.add_argument("--on", default="", help="date of the receipt (default today)")
    r.add_argument("--out", default="moa_receipt.pdf")
    r.add_argument("barcodes", nargs="+")
    a = p.parse_args(argv)
    alliant = Alliant.from_dir(a.data)
    on = parse_date(a.on) or _today()
    values = load_values(a.data)
    lines = [garment_line(alliant, values, b, on) for b in a.barcodes]
    for ln in lines:
        print(ln.get("barcode"), ln.get("problem") or f"{ln['employee']}: {ln['garment']} {ln['size']} since {ln['since']}, "
              f"{ln['months']} months, {money(ln['full'])} -> {money(ln['amount'])}")
    good = [ln for ln in lines if not ln.get("problem")]
    if good:
        dept = designees(alliant, good[0]["account"], a.data)[0]
        receipt_pdf({"ref": "MOA-R-TEST", "account": good[0]["account"], "department": dept, "what": a.kind,
                     "on": on.isoformat(), "lines": good}, a.out)
        print("wrote", a.out)


if __name__ == "__main__":
    main()
