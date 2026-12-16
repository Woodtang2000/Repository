"""AR collections: build the working file, today's batch and the reminder drafts.

  python3 -m ar_collections.build <data_dir> <out_dir> [YYYY-MM-DD]

<data_dir> holds what the agent pulls each morning (read-only sources):
  ns_open.json          NetSuite open CustInvc rows: id, tranid, externalid, sub, code, nm, parent,
                        trandate, duedate, memo, bal  (SuiteQL, see README)
  customer_detail.csv   Alliant Feed: contacts, route, delivery days, active
  open_ar.csv           Alliant Feed: unapplied credits (types P/F)
  payments_YYYY-MM.csv  Alliant Feed: last payment date (any months present are used)
  receipts_to_post.csv  Alliant Feed: Sonja's list (bank receipts not yet applied)
  log/*.csv, log.csv    AR Collections log (optional): customer,name,route_day,contacted_on,action,amount,
                        response (older files use "date" instead of "contacted_on")
  holds.csv, holds/*.csv  AR Collections holds (optional): customer,reason  (Scott/Sonja holds, Slack requests)
  intraday/             Alliant Feed hourly files for today (optional; Guardrail, 12/16): the newest
                        payments_today_*.csv (posted today), payments_pending_*.csv (entered, Update not run)
                        and open_ar_*.csv. Anyone who paid today gets no reminder; the newest open_ar
                        replaces the nightly one.

Rules are the ones in "AR Collections Agent - brief 2026-10-08.md" and its v2. Nothing here writes to
NetSuite or Alliant; output is files for Sonja and Scott.
"""
import csv
import glob
import json
import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

SUBS = {8: "SW", 9: "TLG"}
COMPANY = {"SW": "Snow White Linen", "TLG": "The Laundry Group"}
MAILBOX = {"SW": "accounting@snowwhitelinen.com", "TLG": "accounting@thelaundrygroup.com"}
# Unifirst subcontract accounts: list balances for Scott, never contact.
UNIFIRST = re.compile(r"SAFEWAY|COSTCO|\bLSG\b|LSG-|UNIFIRST|ALBERTSONS|CARRS", re.I)
# COD / route remnant accounts.
COD_ACCOUNTS = {str(n) for n in range(990001, 990016)} | {"1030"}
# Brief: check these before any contact (receipts waiting, possible misapplications).
CHECK_FIRST = {
    "6001": "Alaska Regional / HCA: big July HCA receipts and a $55K HCA receipt on Sonja's list; "
            "ask Scott whether old items are misapplications before contacting",
    "6002": "Lakefront: $21.7K + $8.2K receipts waiting to be applied; check those first",
    "5013": "Lakefront (SW): $8.2K receipt waiting to be applied; check first",
    "6003": "SCF departments: $725 items may be applied to the wrong department; check first",
    # Billed to another linen company, like the Unifirst accounts. Asked Scott 10/8 whether to contact.
    "1864": "billed to Cintas (national accounts: NTW/TCI Tire, Duluth Trading, Key Bank, ...): ask Scott whether this is a subcontract like Unifirst",
    "5041": "Defense Commissaries billed to Vestis (AP FSSC): ask Scott whether this is a subcontract like Unifirst",
}
GENERIC = {"ALASKA", "ANCHORAGE", "RESTAURANT", "SERVICES", "SERVICE", "COMPANY", "HOTEL", "FOODS", "GROUP",
           "CORPORATION", "PAYMENT", "CREDIT", "PREAUTHORIZED", "GENERAL", "NORTH", "SOUTH", "COFFEE", "SUPPLY"}
# Former customers Scott has sent to an outside collection agency: never contact, keep the balance listed.
AGENCY = {
    ("SW", "7542"): "Stalk Steakhouse: no longer a customer; sent to collections (Scott, 10/8)",
}
# Companies whose customers get no reminder emails; their balances stay on the lists for Scott and Sonja.
NO_EMAIL_COMPANIES = {"TLG": "The Laundry Group's customers are large accounts handled directly (Scott, 10/8)"}
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
WRITE_OFF_BEFORE = date(2025, 1, 1)  # items dated 2022-2024: list for Scott, don't chase


def d(s):
    s = (s or "").strip()[:10]
    if not s:
        return None
    if "/" in s:
        return datetime.strptime(s, "%m/%d/%Y").date()
    return date.fromisoformat(s)


KEEP_UPPER = {"MV", "US", "AK", "LLC", "ER", "II", "III", "DOI", "SCF", "ANTHC", "HCA", "NTW", "TCI", "VFW", "AMC",
              "BP", "PTP", "TLG", "SW", "USA", "ATM", "EVS", "NOG"}


def nice(name):
    # Letters right after a digit are an ordinal or unit ("10th", "33rd", "4x6"): keep them lower case.
    def cap(m):
        return m.group(0).lower() if m.start() and m.string[m.start() - 1].isdigit() else m.group(0).capitalize()
    return " ".join(w if w.strip("().,#&'") in KEEP_UPPER else re.sub(r"[A-Za-z]+('[A-Za-z]+)?", cap, w)
                    for w in name.split())


def money(x):
    return f"${x:,.2f}"


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def norm_name(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def account_name(items, depts):
    """Name for the account: NetSuite parent if it matches a current name, else the Alliant main account."""
    parent = items[0]["parent_name"]
    current = [i["name"] for i in items] + [n for c in depts for n in (c["name"], c["bill_to_name"]) if n]
    first = re.findall(r"[A-Z0-9]{3,}", (parent or "").upper())[:1]
    if any(norm_name(parent)[:5] and norm_name(parent)[:5] == norm_name(n)[:5] for n in current) or (
            first and any(first[0] in re.findall(r"[A-Z0-9]{3,}", n.upper()) for n in current)):
        return parent
    main = sorted(depts, key=lambda c: (c["dept"] != "00000", c["active"] != "1", c["dept"]))
    if main and main[0]["name"].strip():
        return main[0]["name"].strip()
    return sorted(items, key=lambda i: i["code"])[0]["name"]


def contact_day(delivery):
    """Business day before the delivery day (Mon delivery -> previous Fri)."""
    return {"Mon": "Fri", "Tue": "Mon", "Wed": "Tue", "Thu": "Wed", "Fri": "Thu", "Sat": "Fri"}.get(delivery)


def week_start(day):
    return day - timedelta(days=day.weekday())


def load_invoices(data_dir):
    rows = []
    for r in json.load(open(os.path.join(data_dir, "ns_open.json"))):
        co = SUBS.get(r["sub"])
        if not co:
            continue
        ext = r.get("externalid") or ""
        memo = r.get("memo") or ""
        if ext.startswith("ALL-OPEN"):
            m = re.search(r"Alliant (\d+)(?:-\d+)? dated (\d{4}-\d\d-\d\d)", memo)
            inv, orig = (m.group(1), d(m.group(2))) if m else (r["tranid"], d(r["trandate"]))
            due = orig + timedelta(days=30)
        else:
            inv, orig, due = r["tranid"], d(r["trandate"]), d(r["duedate"])
        code = r["code"]
        account = code.split("-")[0]
        parent = r.get("parent") or f"{account} {r['nm']}"
        cid = re.match(r"ALL-(?:OPEN|INV)-(\d+)-", ext)
        rows.append({"co": co, "code": code, "name": r["nm"], "account": account, "cust_id": cid.group(1) if cid else "",
                     "group": (co, parent.split(" ")[0]), "parent_name": parent.split(" ", 1)[-1],
                     "invoice": inv, "date": orig, "due": due, "balance": float(r["bal"])})
    return rows


def newest_intraday(data_dir, prefix):
    """Newest hourly file named <prefix>_<date>_<HHMM>.csv in data_dir/intraday/, or None."""
    files = sorted(glob.glob(os.path.join(data_dir, "intraday", f"{prefix}_????-??-??_????.csv")))
    return files[-1] if files else None


def paid_today_by_account(data_dir):
    """(company, account) -> what was paid today in Alliant, from the newest hourly files: payments posted
    today and payments entered but not yet Updated. Write-offs and zero/negative lines don't count."""
    paid = defaultdict(set)
    for prefix, label, amount_col in (("payments_today", "posted", "pay_amount"),
                                      ("payments_pending", "entered, waiting for Update", "amount_applied")):
        path = newest_intraday(data_dir, prefix)
        for p in read_csv(path) if path else []:
            if p.get("type") == "W" or float(p.get(amount_col) or p.get("payment_amount") or 0) <= 0:
                continue
            co = "SW" if p.get("branch") == "1" else "TLG" if p.get("branch") == "2" else None
            acct = (p.get("cust_code") or "").split("-")[0]
            if co and acct:
                paid[(co, acct)].add(label)
    return paid


def main(data_dir, out_dir, today):
    os.makedirs(out_dir, exist_ok=True)
    invoices = load_invoices(data_dir)

    # Alliant customers by code (codes are reused: prefer the active row).
    cust = {}
    for c in read_csv(os.path.join(data_dir, "customer_detail.csv")):
        key = (c["cust_code"])
        if key not in cust or (c["active"] == "1" and cust[key]["active"] != "1"):
            cust[key] = c
    code_to_id = {k: v["cust_id"] for k, v in cust.items()}
    by_group_codes = defaultdict(set)
    for k, c in cust.items():
        co = "SW" if c["branch"] == "1" else "TLG" if c["branch"] == "2" else None
        if co:
            by_group_codes[(co, c["account"])].add(k)

    # Last payment (Alliant) by cust_id; write-offs don't count.
    last_pay = {}
    for path in glob.glob(os.path.join(data_dir, "payments_*.csv")):
        for p in read_csv(path):
            if p["type"] == "W" or float(p["pay_amount"] or 0) <= 0:
                continue
            pd = d(p["pay_date"])
            if pd and pd > last_pay.get(p["cust_id"], date.min):
                last_pay[p["cust_id"]] = pd
    pay_months = sorted(os.path.basename(p)[9:16] for p in glob.glob(os.path.join(data_dir, "payments_*.csv")))

    # Open credits (any Alliant AR item with a negative balance: unapplied payments, credit memos) by code,
    # and what Alliant still shows open per invoice: a reminder never lists an invoice Alliant has closed
    # since NetSuite was posted.
    credits = defaultdict(list)
    alliant_open = defaultdict(float)
    # The newest hourly open AR (if today's is there) is fresher than last night's file.
    for r in read_csv(newest_intraday(data_dir, "open_ar") or os.path.join(data_dir, "open_ar.csv")):
        bal = float(r.get("balance") or 0)
        if bal < -0.005:
            credits[r["cust_code"]].append({"code": r["cust_code"], "name": r["name"], "invoice": r["invoice"],
                                            "date": d(r["inv_date"]), "amount": -bal})
        else:
            alliant_open[(r["cust_code"], r["invoice"])] += bal

    # Receipts at the bank not yet applied in Alliant (Sonja's list, part a) -> hold the account.
    pending = defaultdict(list)
    unmatched_payers = []
    for r in read_csv(os.path.join(data_dir, "receipts_to_post.csv")):
        if not r["list"].startswith("a"):
            continue
        codes = set(re.findall(r"\b(\d{4})-([12])-\d{5}\b", r.get("suggested_invoices") or ""))
        for acct, br in codes:
            pending[("SW" if br == "1" else "TLG", acct)].append(f"{r['date']} {money(float(r['amount']))}")
        if not codes:
            unmatched_payers.append((r["payer"].upper(), f"{r['date']} {money(float(r['amount']))}"))

    # Paid today in Alliant (hourly files): no reminder to anyone who paid today (Scott, 12/16).
    paid_today = paid_today_by_account(data_dir)

    # Holds Sonja/Scott keep in holds.csv, plus holds/YYYY-MM-DD.csv files the agent writes from Slack requests.
    hold_rows = read_csv(os.path.join(data_dir, "holds.csv"))
    for path in sorted(glob.glob(os.path.join(data_dir, "holds", "*.csv"))):
        hold_rows += read_csv(path)
    holds = {row["customer"].strip(): row.get("reason", "") for row in hold_rows if row.get("customer")}
    # The Dropbox connector can only create files, so the log is one file per day in log/ (plus log.csv if
    # someone keeps one by hand).
    log = read_csv(os.path.join(data_dir, "log.csv"))
    for path in sorted(glob.glob(os.path.join(data_dir, "log", "*.csv"))):
        log += read_csv(path)

    groups = defaultdict(list)
    for inv in invoices:
        groups[inv["group"]].append(inv)

    work, unifirst, writeoffs, batch, sonja_fix = [], [], [], [], []
    for (co, acct), items in groups.items():
        key = f"{co} {acct}"
        codes = by_group_codes.get((co, acct), set()) | {i["code"] for i in items}
        # Account numbers are reused in Alliant, and some NetSuite parent records still carry a former
        # customer's name (7871 "Full Circle" is now Northrim Bank Palmer). Use the parent name only when it
        # matches one of the account's current names; otherwise the account's own name.
        name = account_name(items, [cust[c] for c in sorted(codes) if c in cust])
        # Every invoice must belong to the Alliant customer that now has its code; if not, don't contact.
        wrong_owner = sorted({i["invoice"] for i in items if i["cust_id"] and code_to_id.get(i["code"])
                              and i["cust_id"] != code_to_id[i["code"]]})
        open_amt = sum(i["balance"] for i in items)
        age = lambda i: (today - i["date"]).days
        past_due = [i for i in items if i["due"] < today]
        over45 = sum(i["balance"] for i in items if age(i) > 45)
        over90 = sum(i["balance"] for i in items if age(i) > 90)
        oldest = min(i["date"] for i in items)
        lp = max((last_pay.get(code_to_id.get(c, ""), date.min) for c in codes), default=date.min)
        lp = None if lp == date.min else lp
        no_pay = lp is None or (today - lp).days >= 45
        credit = [c for code in sorted(codes) for c in credits.get(code, [])]
        # A bank receipt with no suggested account: hold any customer whose name shows up in the payer text.
        words = [w for w in re.findall(r"[A-Z]{5,}", name.upper()) if w not in GENERIC]
        # Also the name as a phrase, "&" read as "AND", with and without its last word: "10th & M Seafoods"
        # pays as "ALASKA SEA PACK 10TH AND M" (12/14 batch). Phrases under 8 characters are too loose.
        toks = re.sub(r"\s*&\s*", " AND ", name.upper()).split()
        phrases = [p for p in {" ".join(toks), " ".join(toks[:-1])} if len(p) >= 8]
        for payer, what in unmatched_payers:
            # Whole words only: "HEALTH" (Active Health) must not match "HEALTHCARE" (an HCA receipt).
            if (any(re.search(rf"\b{re.escape(w)}\b", payer) for w in words)
                    or any(re.search(rf"(?<![A-Z0-9]){re.escape(p)}(?![A-Z0-9])", payer) for p in phrases)):
                pending[(co, acct)].append(what + " (matched by name)")

        billing_emails = " ".join(cust[c]["email"] for c in codes if c in cust)
        if (UNIFIRST.search(name) or any(UNIFIRST.search(i["name"]) for i in items)
                or re.search(r"@unifirst\.com", billing_emails, re.I)):
            unifirst.append({"company": co, "account": acct, "name": name, "open_ar": round(open_amt, 2),
                             "over_45": round(over45, 2), "over_90": round(over90, 2), "oldest_item": oldest})
            continue
        if acct in COD_ACCOUNTS:
            continue
        old = [i for i in items if i["date"] < WRITE_OFF_BEFORE]
        for i in old:
            writeoffs.append({"company": co, "account": acct, "customer": i["name"], "code": i["code"],
                              "invoice": i["invoice"], "date": i["date"], "balance": round(i["balance"], 2)})
        chase = []
        for i in past_due:
            left = min(i["balance"], alliant_open.get((i["code"], i["invoice"]), 0.0))
            if i["date"] >= WRITE_OFF_BEFORE and left > 0.005:
                chase.append(dict(i, balance=left))
        chase_over45 = [i for i in chase if age(i) > 45]
        if over45 <= 0:
            continue  # brief: working file is the over-45 customers

        # Contact and schedule, from the parent account (dept 00000) first, else the other active depts.
        depts = sorted((cust[c] for c in codes if c in cust), key=lambda c: c["dept"])
        active = [c for c in depts if c["active"] == "1"]
        email = next((c["email"] for c in depts if c["email"].strip()), "")
        contact_name = next((c["contact"] for c in depts if c["email"].strip()), "")
        days = []
        for c in (active[:1] if active and active[0]["delivery_days"] else active):
            days += [x for x in c["delivery_days"].split(";") if x]
        if not days:
            for c in active:
                days += [x for x in c["delivery_days"].split(";") if x]
        delivery = min(days, key=DAYS.index) if days else ""
        if delivery == "Sun":
            delivery = ""
        cday = contact_day(delivery) if delivery else "Fri"

        # Escalation from log.csv: weeks with a contact so far.
        mine = [r for r in log if r["customer"] in (key, name)]
        contact_weeks = sorted({week_start(d(r.get("contacted_on") or r.get("date"))) for r in mine
                                if r["action"] in ("reminder", "follow-up", "call")})
        contacted_this_week = week_start(today) in contact_weeks
        last_contact_week = max((w for w in contact_weeks if w < week_start(today)), default=None)
        step = len([w for w in contact_weeks if w < week_start(today)]) + 1

        reason = ""
        if co in NO_EMAIL_COMPANIES:
            reason = "no collection emails: " + NO_EMAIL_COMPANIES[co]
        elif (co, acct) in AGENCY:
            reason = "collections agency: " + AGENCY[(co, acct)]
        elif wrong_owner:
            reason = ("check first: invoices belong to a different Alliant customer than the one on this account "
                      "number now: " + ", ".join(wrong_owner[:5]))
        elif key in holds or name in holds:
            reason = "hold: " + (holds.get(key) or holds.get(name) or "Scott/Sonja hold")
        elif acct in CHECK_FIRST:
            reason = "check first: " + CHECK_FIRST[acct]
        elif paid_today.get((co, acct)):
            reason = "paid today in Alliant (" + " and ".join(sorted(paid_today[(co, acct)])) + "): no reminder"
        elif pending.get((co, acct)):
            reason = "receipt at bank not yet applied: " + "; ".join(pending[(co, acct)])
        elif not active:
            reason = "inactive in Alliant: Scott to decide (not a route customer)"
        elif not chase_over45 and any(age(i) > 45 and i["date"] >= WRITE_OFF_BEFORE for i in items):
            # NetSuite still shows recent over-45 invoices, but Alliant has closed them (paid, credited or
            # written off there): nothing to chase, and the books don't match.
            reason = ("over-45 invoices are closed in Alliant but still open in NetSuite: Scott/CFO to check "
                      "(no reminder)")
        elif not chase_over45:
            reason = "only 2022-2024 items over 45 days: write-off candidates for Scott"
        elif credit and sum(c["amount"] for c in credit) >= sum(i["balance"] for i in chase) - 0.005:
            # Open credits cover everything we'd chase: a reminder would ask for money they don't owe.
            reason = "open credits cover the past-due invoices: Sonja to apply them (or ask Scott)"
        elif not email:
            reason = "no billing email in Alliant: Sonja to call or add one"

        group = "no payment 45+ days" if no_pay else "paying, has old items"
        action = ("hold" if reason else
                  "friendly reminder" if step == 1 else "follow-up" if step == 2 else "flag for phone call")
        row = {"company": co, "account": acct, "name": name, "email": email, "contact": contact_name,
               "delivery_day": delivery or "(none)", "contact_day": cday,
               "open_ar": round(open_amt, 2), "past_due": round(sum(i["balance"] for i in past_due), 2),
               "over_45": round(over45, 2), "over_90": round(over90, 2), "oldest_item": oldest,
               "last_payment": lp or f"none since {pay_months[0] if pay_months else '?'}",
               "group": group, "unapplied_credit": round(sum(c["amount"] for c in credit), 2), "escalation_step": step,
               "suggested_action": action, "hold_reason": reason,
               "last_contact_week": last_contact_week}
        work.append(row)
        if not delivery and active:
            sonja_fix.append({"company": co, "account": acct, "name": name, "issue": "no delivery day in Alliant"})
        if reason.startswith("open credits cover"):
            sonja_fix.append({"company": co, "account": acct, "name": name,
                              "issue": "open credits cover the past-due invoices: apply them in Alliant, no reminder sent"})
        if reason.startswith("no billing email"):
            sonja_fix.append({"company": co, "account": acct, "name": name,
                              "issue": f"no billing email in Alliant ({money(row['past_due'])} past due)"})

        todays_contact_day = DAYS[today.weekday()]
        if (not reason and cday == todays_contact_day and not contacted_this_week):
            batch.append((row, chase, credit))

    work.sort(key=lambda r: -r["over_45"])
    write(os.path.join(out_dir, "working_file.csv"), work)
    write(os.path.join(out_dir, "unifirst_balances.csv"), sorted(unifirst, key=lambda r: -r["open_ar"]))
    write(os.path.join(out_dir, "writeoff_candidates.csv"), sorted(writeoffs, key=lambda r: (r["date"], r["account"])))
    write(os.path.join(out_dir, "sonja_fix_in_alliant.csv"), sonja_fix)

    # One message per billing contact: accounts that share a billing email are combined.
    merged = {}
    for row, chase, credit in batch:
        k = (row["company"], row["email"].lower())
        if k in merged:
            m = merged[k]
            m[0] = dict(m[0], name=m[0]["name"] + " / " + row["name"], account=m[0]["account"] + "+" + row["account"],
                        group=m[0]["group"] if m[0]["group"] == row["group"] else "paying, has old items")
            m[1] = m[1] + chase
            m[2] = m[2] + credit
        else:
            merged[k] = [row, chase, credit]
    batch = list(merged.values())
    # Week 3 is a phone call (brief v2): no email for those customers, they go on the call list instead.
    calls = [b for b in batch if b[0]["suggested_action"] == "flag for phone call"]
    batch = [b for b in batch if b[0]["suggested_action"] != "flag for phone call"]

    ddir = os.path.join(out_dir, "drafts", today.isoformat())
    os.makedirs(ddir, exist_ok=True)
    brows = []
    for row, chase, credit in sorted(batch, key=lambda b: -sum(i["balance"] for i in b[1])):
        fname = re.sub(r"[^A-Za-z0-9]+", " ", f"{row['company']} {row['account']} {row['name']}").strip() + ".md"
        with open(os.path.join(ddir, fname), "w") as f:
            f.write(draft(row, chase, credit, today))
        brows.append({"company": row["company"], "account": row["account"], "name": row["name"],
                      "to": row["email"], "from": MAILBOX[row["company"]], "step": row["suggested_action"],
                      "past_due": round(sum(i["balance"] for i in chase), 2), "group": row["group"],
                      "delivery_day": row["delivery_day"], "draft": fname,
                      "note": "billing email looks like an invoice-intake portal; a person may be better"
                      if re.search(r"@[^;, ]*(invoic|ghx|coupa|ariba|tungsten|basware)", row["email"], re.I) else ""})
    write(os.path.join(out_dir, f"batch_{today.isoformat()}.csv"), brows)
    # The same emails ready for a mail connector (Gmail/Superhuman create-draft): one entry per email.
    with open(os.path.join(out_dir, f"emails_{today.isoformat()}.json"), "w") as f:
        json.dump([email_parts(open(os.path.join(ddir, b["draft"])).read()) for b in brows], f, indent=1)
    # Everything in one file too, for Sonja to work down when the drafts can't go into the mailbox.
    with open(os.path.join(ddir, f"All drafts {today.isoformat()}.md"), "w") as f:
        f.write(f"# Reminder drafts for {today:%A %-m/%-d/%Y} ({len(brows)})\n\n"
                "Review each one, then send it from the accounting mailbox shown. Tell me about any replies.\n")
        for b in brows:
            f.write("\n---\n\n" + open(os.path.join(ddir, b["draft"])).read())
    # Contact log (goes to the shared /Accounting/AR Collections/log/ for Sonja): customer-level only.
    write(os.path.join(out_dir, f"log_{today.isoformat()}.csv"), [
        {"customer": f"{b['company']} {a}", "name": b["name"], "route_day": b["delivery_day"],
         "contacted_on": today.isoformat(),
         "action": "reminder" if b["step"] == "friendly reminder" else b["step"],
         "amount": b["past_due"], "response": "drafted for Sonja"}
        for b in brows for a in b["account"].split("+")] + [
        {"customer": f"{r['company']} {a}", "name": r["name"], "route_day": r["delivery_day"],
         "contacted_on": today.isoformat(), "action": "flag for phone call",
         "amount": round(sum(i["balance"] for i in ch), 2), "response": "call list for Sonja/Scott (no email)"}
        for r, ch, cr in calls for a in r["account"].split("+")])
    # Batch list for Sonja (shared folder): who to contact today and the items to mention. No company totals.
    with open(os.path.join(out_dir, f"batch_list_{today.isoformat()}.md"), "w") as f:
        f.write(f"# Collections batch for {today:%A %-m/%-d/%Y}\n\n"
                f"{len(batch)} customers with emails. The emails are in the accounting@snowwhitelinen.com Drafts folder.\n"
                f"{len(calls)} more are on the call list (week 3: Sonja/Scott phone call, no email), listed at the end.\n")
        for row, chase, credit in sorted(batch, key=lambda b: -sum(i["balance"] for i in b[1])):
            f.write(f"\n## {nice(row['name'])}\n\n"
                    f"- Email: {row['email']}\n- Route day: {row['delivery_day']}\n"
                    f"- Step: {row['suggested_action']}\n")
            note = next((b["note"] for b in brows if b["name"] == row["name"] and b["note"]), "")
            if note:
                f.write(f"- Note: {note}\n")
            f.write("\n| Invoice | Date | Amount |\n|---|---|---|\n")
            for i in sorted(chase, key=lambda i: i["date"]):
                f.write(f"| {i['invoice']} | {i['date']:%m/%d/%Y} | {money(i['balance'])} |\n")
            for c in credit:
                f.write(f"| Credit {c['invoice']} | {c['date']:%m/%d/%Y} | -{money(c['amount'])} |\n")
        if calls:
            f.write("\n# Call list (week 3, no email)\n")
        for row, chase, credit in sorted(calls, key=lambda b: -sum(i["balance"] for i in b[1])):
            f.write(f"\n## {nice(row['name'])}\n\n"
                    f"- Email on file: {row['email']}\n- Route day: {row['delivery_day']}\n"
                    f"- Past due: {money(sum(i['balance'] for i in chase))} on {len(chase)} invoice(s); "
                    f"oldest {min(i['date'] for i in chase):%m/%d/%Y}\n")
    return work, unifirst, writeoffs, brows, sonja_fix


def draft(row, chase, credit, today):
    co = row["company"]
    company = COMPANY[co]
    chase = sorted(chase, key=lambda i: i["date"])
    credit = sorted(credit, key=lambda c: c["date"] or date.min)
    total = sum(i["balance"] for i in chase)
    credit_total = sum(c["amount"] for c in credit)
    # Scott, 10/8: every email opens "Dear Valued Customer," and lists each past-due invoice and amount,
    # and open credits are listed too (with their credit number) so customers can apply them.
    rows = [(i["name"], i["invoice"], i["date"], money(i["balance"])) for i in chase]
    rows += [(c["name"], f"Credit {c['invoice']}", c["date"], "-" + money(c["amount"])) for c in credit]
    fmt = lambda dt: dt.strftime("%m/%d/%Y") if dt else ""
    if len({i["code"] for i in chase} | {c["code"] for c in credit}) == 1:
        table = "| Invoice | Date | Amount |\n|---|---|---|\n" + "\n".join(
            f"| {inv} | {fmt(dt)} | {amt} |" for _, inv, dt, amt in rows)
    else:
        table = "| Location | Invoice | Date | Amount |\n|---|---|---|---|\n" + "\n".join(
            f"| {nice(nm)} | {inv} | {fmt(dt)} | {amt} |" for nm, inv, dt, amt in rows)
    subject_name = nice(row["name"])
    if row["suggested_action"] == "follow-up":
        subject = f"Following up: open invoices for {subject_name}"
        lcw = row.get("last_contact_week")
        when = ("my note from last week" if lcw is None or (week_start(today) - lcw).days <= 7
                else "my earlier note")
        opener = (f"I'm following up on {when} about the open invoices on your account. "
                  "I know these can get buried, so here they are again.")
    elif row["group"] == "paying, has old items":
        subject = f"A few invoices that may have slipped through - {subject_name}"
        opener = ("Thank you for your recent payments. While reconciling the account I noticed a few older "
                  "invoices that look like they may have slipped through.")
    else:
        subject = f"Open invoices for {subject_name} - copies available"
        opener = ("I'm reaching out because some invoices on your account are still showing open. "
                  "It's possible they never made it to the right inbox.")
    if credit_total > 0.005:
        net = total - credit_total
        totals = (f"**Total past due: {money(total)}**\n**Open credits: -{money(credit_total)}**\n"
                  f"**Balance due: {money(max(net, 0))}**\n\n")
        if net > 0.005:
            totals += ("The credits on your account are listed above with a minus sign. They haven't been applied "
                       "to a specific invoice yet. You're welcome to take them off your payment, or let us know "
                       "which invoices you'd like them applied to.\n")
        else:
            totals += ("The credits on your account are listed above with a minus sign and are enough to cover "
                       "these invoices. Just let us know how you'd like them applied.\n")
    else:
        totals = f"**Total past due: {money(total)}**\n"
    return f"""<!-- To: {row['email']} | From: {MAILBOX[co]} | {row['suggested_action']} | {row['group']} -->
**Subject:** {subject}

Dear Valued Customer,

{opener}

{table}

{totals}
If you need copies of any of these, just reply and I'll send them right over. If they're already paid,
please let me know the date and check or reference number so I can match it up.

You can make payments by check, ACH, or credit card. You can also go to our website and log into our
customer portal to see all open invoices and make payments.

Thank you for your business. We appreciate you!

Sonja Burke
Accounts Receivable
{company}
"""


def email_parts(md):
    """Split a markdown draft into to/from/subject plus plain-text and HTML bodies."""
    head, rest = md.split("\n", 1)
    meta = re.match(r"<!-- To: (.*?) \| From: (\S+)", head)
    lines = [l for l in rest.split("\n") if not l.startswith("<!--")]
    subject = lines[0].replace("**Subject:** ", "")
    body = "\n".join(lines[1:]).strip("\n")
    html, text, table = [], [], []

    def flush():
        if table:
            rows = [[c.strip() for c in r.strip("|").split("|")] for r in table if not r.startswith("|---")]
            html.append('<table border="1" cellpadding="4" style="border-collapse:collapse">' + "".join(
                "<tr>" + "".join(f"<{'th' if i == 0 else 'td'}>{c}</{'th' if i == 0 else 'td'}>" for c in r)
                + "</tr>" for i, r in enumerate(rows)) + "</table>")
            text.append("\n".join("   ".join(r) for r in rows))
            table.clear()

    para = []
    for line in body.split("\n") + [""]:
        if line.startswith("|"):
            table.append(line)
            continue
        flush()
        if line.strip():
            para.append(line)
        elif para:
            # Signature and total lines keep their line breaks; wrapped prose joins into one paragraph.
            keep_lines = para[0] == "Sonja Burke" or all(p.startswith("**") for p in para)
            joined = ("<br>" if keep_lines else " ").join(para)
            html.append("<p>" + re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", joined) + "</p>")
            text.append(("\n" if keep_lines else " ").join(p.replace("**", "") for p in para))
            para = []
    return {"to": [a.strip() for a in meta.group(1).split(";") if a.strip()], "from": meta.group(2),
            "subject": subject, "text": "\n\n".join(text), "html": "\n".join(html)}


def write(path, rows):
    with open(path, "w", newline="") as f:
        if not rows:
            f.write("")
            return
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    today = date.fromisoformat(sys.argv[3]) if len(sys.argv) > 3 else date.today()
    work, unifirst, writeoffs, batch, fix = main(sys.argv[1], sys.argv[2], today)
    used = [os.path.basename(f) for f in (newest_intraday(sys.argv[1], x) for x in
                                          ("payments_today", "payments_pending", "open_ar")) if f]
    print("intraday files: " + (", ".join(used) if used else "none (nightly files only)"))
    print(f"working file: {len(work)} customers; batch {today}: {len(batch)}; "
          f"unifirst: {len(unifirst)}; write-off items: {len(writeoffs)}; Sonja fixes: {len(fix)}")
