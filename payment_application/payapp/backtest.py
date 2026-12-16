"""Matching backtest: would the rules have applied each payment to the same invoices Sonja did?

  python3 -m payment_application.payapp.backtest <open_ar_before.csv> <payments.csv> <out_dir>

open_ar_before.csv  Alliant open AR from BEFORE the payments were keyed (e.g. the 3:45 AM hourly open_ar file).
payments.csv        Payments posted that day with the invoices actually paid (the newest hourly
                    payments_today file, or a nightly payments file filtered to one day).

The rules only see what a check or bank line would tell them: company, Alliant account (the stub or a verified
payer alias), check number, amount and payment type. They never see which invoices Sonja picked; that is the
answer key. Read only: nothing here touches Alliant, NetSuite or any shared system.

Rules (handoff section 6): integer cents; amount alone never proves identity; uniqueness or review; credits,
partials, write-offs and anything ambiguous go to Sonja.
  1. the location (cust_code) first, then the whole account (every location and department):
     a. one open invoice equals the payment, and no other combination does;
     b. otherwise exactly one combination of open invoices (at most 40 candidates) adds up to the payment.
  2. nothing unique -> review.
Result per payment: "auto, correct" | "auto, WRONG" | "review" (with the reason).
"""
import csv
import os
import sys
from collections import defaultdict

OPEN_TYPES = {"I", "S", "K", "R"}  # invoices, S-tickets, K and R items: things a payment pays
MAX_ITEMS = 40


def cents(x):
    return int(round(float(x or 0) * 100))


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def account_of(cust_code, branch):
    return (branch, (cust_code or "").split("-")[0])


def load_open(path):
    """Open items by location and by account: (cust_id, invoice, seq) -> balance in cents."""
    by_loc, by_acct = defaultdict(dict), defaultdict(dict)
    for r in read_csv(path):
        bal = cents(r.get("balance"))
        if r.get("type") not in OPEN_TYPES or bal <= 0:
            continue
        key = (r["cust_id"], r["invoice"], r["seq"])
        by_loc[r["cust_code"]][key] = bal
        by_acct[account_of(r["cust_code"], r.get("branch"))][key] = bal
    return by_loc, by_acct


def load_payments(path):
    """Payment lines grouped into payments by (session, check_no, check_amount, type, pay_date)."""
    pays = defaultdict(lambda: {"lines": []})
    for r in read_csv(path):
        k = (r.get("session"), r.get("check_no"), r.get("check_amount"), r.get("type"), r.get("pay_date"))
        p = pays[k]
        p.update(session=k[0], check_no=k[1], type=k[3], pay_date=k[4], cust_code=r["cust_code"],
                 branch=r.get("branch"), name=r.get("name", ""), entered_by=r.get("entered_by", ""))
        p["lines"].append(r)
    out = []
    for p in pays.values():
        p["amount"] = cents(p["lines"][0].get("check_amount")) or sum(cents(l.get("pay_amount")) for l in p["lines"])
        p["truth"] = {(l["cust_id"], l["invoice"], l["seq"]): cents(l.get("pay_amount")) for l in p["lines"]}
        p["writeoff"] = any(l.get("type") == "W" or (l.get("writeoff_code") or "").strip() for l in p["lines"])
        out.append(p)
    return out


def subsets(items, target, limit=2):
    """Up to `limit` distinct sets of keys whose balances add to target (exact cents)."""
    keys = sorted(items, key=lambda k: -items[k])
    found = []
    suffix = [0] * (len(keys) + 1)
    for i in range(len(keys) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + items[keys[i]]

    def walk(i, left, chosen):
        if len(found) >= limit:
            return
        if left == 0:
            found.append(frozenset(chosen))
            return
        if i == len(keys) or left < 0 or suffix[i] < left:
            return
        chosen.append(keys[i])
        walk(i + 1, left - items[keys[i]], chosen)
        chosen.pop()
        walk(i + 1, left, chosen)

    walk(0, target, [])
    return found


def match(p, by_loc, by_acct):
    """-> (set of invoice keys, how) or (None, why it goes to review)."""
    if p["amount"] <= 0:
        return None, "zero or negative amount"
    why = "no open invoices for this account"
    for scope, items in (("location", by_loc.get(p["cust_code"], {})),
                         ("account", by_acct.get(account_of(p["cust_code"], p["branch"]), {}))):
        if not items:
            continue
        if len(items) > MAX_ITEMS:
            singles = [k for k, v in items.items() if v == p["amount"]]
            if len(singles) == 1:
                return {singles[0]}, f"one invoice equals the payment ({scope}; too many open items to rule out combinations)"
            why = f"more than {MAX_ITEMS} open items and no unique single invoice"
            continue
        found = subsets(items, p["amount"])
        if len(found) == 1:
            return set(found[0]), f"unique combination ({scope}, {len(found[0])} invoice(s))"
        why = "several combinations add up to the payment" if found else "no combination of open invoices adds up (partial, overpayment or credit)"
    return None, why


def run(open_path, pay_path, out_dir):
    by_loc, by_acct = load_open(open_path)
    pays = load_payments(pay_path)
    rows, tally = [], defaultdict(lambda: defaultdict(int))
    skipped = defaultdict(int)
    for p in pays:
        if p["type"] == "W":
            skipped["write-off entries (not payments)"] += 1
            continue
        if p["amount"] <= 0 or any(l.get("ach_returned") not in (None, "", "0") for l in p["lines"]):
            skipped["zero, negative or returned payments"] += 1
            continue
        got, how = match(p, by_loc, by_acct)
        truth = {k for k, v in p["truth"].items() if v != 0}
        if got is None:
            result = "review"
        elif got == truth and not p["writeoff"] and all(v > 0 for v in p["truth"].values()):
            result = "auto, correct"
        else:
            result = "auto, WRONG"
        tally[p["type"]][result] += 1
        tally["all"][result] += 1
        rows.append({"type": p["type"], "account": p["cust_code"], "name": p["name"], "session": p["session"],
                     "entered_by": p["entered_by"], "amount": f"{p['amount'] / 100:.2f}", "result": result,
                     "how": how, "rules_picked": " ".join(sorted(f"{k[1]}-{k[2]}" for k in (got or []))),
                     "sonja_applied": " ".join(sorted(f"{k[1]}-{k[2]}" for k in truth)),
                     "had_writeoff_or_credit": "yes" if p["writeoff"] or any(v < 0 for v in p["truth"].values()) else ""})
    os.makedirs(out_dir, exist_ok=True)
    order = {"auto, WRONG": 0, "review": 1, "auto, correct": 2}
    rows.sort(key=lambda r: (order[r["result"]], r["type"], r["account"]))
    if rows:
        with open(os.path.join(out_dir, "backtest_detail.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
    names = {"P": "checks", "E": "cards", "F": "ACH", "all": "all payments"}
    lines = ["| Type | Payments | Auto, correct | Auto, WRONG | Review |", "|---|---|---|---|---|"]
    for t in sorted(tally, key=lambda t: (t == "all", t)):
        c = tally[t]
        n = sum(c.values())
        lines.append(f"| {names.get(t, t)} | {n} | {c['auto, correct']} ({100 * c['auto, correct'] // max(n, 1)}%) "
                     f"| {c['auto, WRONG']} | {c['review']} |")
    reasons = defaultdict(int)
    for r in rows:
        if r["result"] == "review":
            reasons[r["how"]] += 1
    lines += ["", "Review reasons:"] + [f"- {k}: {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])]
    lines += ["", "Left out of the test:"] + ([f"- {k}: {v}" for k, v in skipped.items()] or ["- nothing"])
    summary = "\n".join(lines)
    with open(os.path.join(out_dir, "backtest_summary.md"), "w") as f:
        f.write(summary + "\n")
    return tally, summary


if __name__ == "__main__":
    print(run(sys.argv[1], sys.argv[2], sys.argv[3])[1])
