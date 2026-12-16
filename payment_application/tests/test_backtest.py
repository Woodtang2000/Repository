"""Backtest rules on made-up data (no real customers). Run: python3 -m unittest payment_application.tests.test_backtest"""
import csv
import os
import tempfile
import unittest

from payment_application.payapp import backtest

OPEN = ["cust_id,cust_code,branch,name,invoice,seq,inv_date,amount,tax,type,ref,route,national_acct,group_acct,period,paid_to_date,balance"]
for cid, code, inv, bal in [
    ("1", "5001-1-00000", "A1", "100.00"), ("1", "5001-1-00000", "A2", "250.50"), ("1", "5001-1-00000", "A3", "75.25"),
    ("2", "5002-1-00000", "B1", "50.00"), ("2", "5002-1-00000", "B2", "50.00"),          # two identical invoices
    ("3", "5003-1-00000", "C1", "40.00"), ("4", "5003-1-00001", "C2", "60.00"),          # one account, two locations
    ("5", "5005-1-00000", "D1", "90.00"), ("5", "5005-1-00000", "D2", "10.00"),
    ("5", "5005-1-00000", "D9", "-20.00")]:                                               # a credit: never picked
    OPEN.append(f"{cid},{code},1,Test Co {cid},{inv},00,2026-11-01,{bal},0,I,,1,,,,0,{bal}")

PAY = ["cust_id,cust_code,branch,name,invoice,seq,inv_date,inv_amount,type,pay_amount,pay_date,check_no,check_name,"
       "check_amount,session,entered_at,session_code,ach_returned,writeoff_code,entered_by,national_acct,group_acct"]
def pay(cid, code, inv, amt, check_no, check_amt, typ="P", wo=""):
    PAY.append(f"{cid},{code},1,Test Co {cid},{inv},00,2026-11-01,{amt},{typ},{amt},2026-12-16,{check_no},,"
               f"{check_amt},900,2026-12-16T09:00:00,,0,{wo},SONJA,0,0")
pay("1", "5001-1-00000", "A1", "100.00", "11", "350.50"); pay("1", "5001-1-00000", "A2", "250.50", "11", "350.50")  # unique pair
pay("2", "5002-1-00000", "B2", "50.00", "12", "50.00")                                                            # ambiguous
pay("3", "5003-1-00000", "C1", "40.00", "13", "100.00"); pay("4", "5003-1-00001", "C2", "60.00", "13", "100.00")  # account-wide
pay("5", "5005-1-00000", "D2", "10.00", "14", "10.00")                                                            # single
pay("1", "5001-1-00000", "A3", "30.00", "15", "30.00")                                                            # partial
pay("5", "5005-1-00000", "D1", "90.00", "", "90.00", typ="E")                                                     # card, no check no


class BacktestTest(unittest.TestCase):
    def test_outcomes(self):
        d = tempfile.mkdtemp()
        for name, lines in (("open.csv", OPEN), ("pay.csv", PAY)):
            with open(os.path.join(d, name), "w") as f:
                f.write("\n".join(lines) + "\n")
        tally, summary = backtest.run(os.path.join(d, "open.csv"), os.path.join(d, "pay.csv"), d)
        rows = {r["sonja_applied"]: r for r in csv.DictReader(open(os.path.join(d, "backtest_detail.csv")))}
        self.assertEqual(rows["A1-00 A2-00"]["result"], "auto, correct")
        self.assertEqual(rows["B2-00"]["result"], "review")            # two $50 invoices: never guess
        self.assertEqual(rows["C1-00 C2-00"]["result"], "auto, correct")
        self.assertIn("account", rows["C1-00 C2-00"]["how"])
        self.assertEqual(rows["D2-00"]["result"], "auto, correct")
        self.assertEqual(rows["A3-00"]["result"], "review")            # partial payment goes to Sonja
        self.assertEqual(rows["D1-00"]["result"], "auto, correct")
        self.assertEqual(tally["all"]["auto, WRONG"], 0)
        self.assertNotIn("D9", " ".join(r["rules_picked"] for r in rows.values()))


if __name__ == "__main__":
    unittest.main()
