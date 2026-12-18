"""Backtest a whole month: rebuild each session's "before" open AR from today's open AR and the payment history.

  python3 -m payment_application.payapp.replay <open_ar_now.csv> <out_dir> <month YYYY-MM> <payments.csv> [<payments.csv> ...]

Hourly open AR snapshots only exist from 2026-12-16, so for older days the "before" picture is rebuilt:
  open balance at time T = balance in today's open AR + every payment, credit or write-off line entered at or after T.
T is the first entry time of the payment's session, so the session's own lines are added back too. Invoices dated
after T's day are left out; everything dated up to T's day counts. That is deliberate: new invoices reach AR in a
batch whose timing varies (the 12/16 6 AM open AR had nothing dated 12/14 or later), and entered_at is a per-session
batch stamp, not keying time, so a morning cut-off hid invoices Sonja really paid and faked a wrong application.
Showing too many invoices can only add reviews; hiding real ones can fake errors. Checked against the real 12/16
open AR: identical at 4 PM; at 6 AM it shows 319 extra not-yet-loaded invoices and nothing missing. Items missing from today's open AR (fully paid since) take their
company and location from the payment lines that paid them.

Known limits (say them when reporting): adjustments and voids after T are not replayed, and another session updated
before this one but entered later is treated as not yet applied. Both make the picture slightly off, never the
answer key, so they show up as extra reviews, not as wrong applications that would otherwise have been right.

Payments must include every line entered from the start of the month to the open AR's date. Read only.
"""
import os
import sys
import tempfile
from collections import defaultdict

from .backtest import OPEN_TYPES, cents, read_csv, run

OPEN_COLS = ["cust_id", "cust_code", "branch", "name", "invoice", "seq", "inv_date", "type", "balance"]


def rebuild(open_now, lines, as_of):
    """Open items at `as_of` (ISO timestamp) as rows in open_ar.csv shape."""
    items = {}
    for r in open_now:
        items[(r["cust_id"], r["invoice"], r["seq"])] = dict(r, bal=cents(r.get("balance")))
    for l in lines:
        if (l.get("entered_at") or "") < as_of:
            continue
        key = (l["cust_id"], l["invoice"], l["seq"])
        if key not in items:
            items[key] = {"cust_id": l["cust_id"], "cust_code": l["cust_code"], "branch": l.get("branch"),
                          "name": l.get("name", ""), "invoice": l["invoice"], "seq": l["seq"],
                          "inv_date": l.get("inv_date", ""), "type": "I" if cents(l.get("inv_amount")) > 0 else "C",
                          "bal": 0}
        items[key]["bal"] += cents(l.get("pay_amount"))
    day = as_of[:10]
    out = []
    for it in items.values():
        if it["bal"] <= 0 or it.get("type") not in OPEN_TYPES or (it.get("inv_date") or "") > day:
            continue
        out.append({c: it.get(c, "") for c in OPEN_COLS[:-1]} | {"balance": f"{it['bal'] / 100:.2f}"})
    return out


def write_csv(path, rows, cols):
    import csv
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def replay(open_now_path, pay_paths, month, out_dir):
    open_now = read_csv(open_now_path)
    lines = [l for p in pay_paths for l in read_csv(p)]
    pay_cols = list(lines[0].keys())
    sessions = defaultdict(list)
    for l in lines:
        if (l.get("pay_date") or "")[:7] == month:
            sessions[l["session"]].append(l)
    tally = defaultdict(lambda: defaultdict(int))
    detail = []
    with tempfile.TemporaryDirectory() as tmp:
        for s, sl in sorted(sessions.items(), key=lambda kv: min(l["entered_at"] for l in kv[1])):
            as_of = min(l["entered_at"] for l in sl)
            op, pp, od = (os.path.join(tmp, n) for n in ("open.csv", "pay.csv", "out"))
            write_csv(op, rebuild(open_now, lines, as_of), OPEN_COLS)
            write_csv(pp, sl, pay_cols)
            t, _ = run(op, pp, od)
            for typ, c in t.items():
                for res, n in c.items():
                    tally[typ][res] += n
            dp = os.path.join(od, "backtest_detail.csv")
            if os.path.exists(dp):
                detail += [dict(r, as_of=as_of) for r in read_csv(dp)]
    os.makedirs(out_dir, exist_ok=True)
    if detail:
        write_csv(os.path.join(out_dir, "replay_detail.csv"), detail, list(detail[0].keys()))
    names = {"P": "checks", "E": "cards", "F": "ACH", "all": "all payments"}
    rows = ["| Type | Payments | Auto, correct | Auto, WRONG | Review |", "|---|---|---|---|---|"]
    for t in sorted(tally, key=lambda t: (t == "all", t)):
        c = tally[t]
        n = sum(c.values())
        rows.append(f"| {names.get(t, t)} | {n} | {c['auto, correct']} ({100 * c['auto, correct'] // max(n, 1)}%) "
                    f"| {c['auto, WRONG']} | {c['review']} |")
    reasons = defaultdict(int)
    for r in detail:
        if r["result"] == "review":
            reasons[r["how"]] += 1
    rows += ["", "Review reasons:"] + [f"- {k}: {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])]
    summary = "\n".join(rows)
    with open(os.path.join(out_dir, "replay_summary.md"), "w") as f:
        f.write(summary + "\n")
    return tally, detail, summary


if __name__ == "__main__":
    print(replay(sys.argv[1], sys.argv[4:], sys.argv[3], sys.argv[2])[2])
