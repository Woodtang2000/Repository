"""Synthetic checks for the month replay's open-AR rebuild."""
import unittest

from payment_application.payapp.replay import rebuild


def item(inv, bal, typ="I", date="2026-11-03"):
    return {"cust_id": "1", "cust_code": "5001-1-00000", "branch": "1", "name": "TEST", "invoice": inv, "seq": "00",
            "inv_date": date, "type": typ, "balance": bal}


def line(inv, amt, at, inv_amt="50.00", date="2026-11-03"):
    return {"cust_id": "1", "cust_code": "5001-1-00000", "branch": "1", "name": "TEST", "invoice": inv, "seq": "00",
            "inv_date": date, "inv_amount": inv_amt, "pay_amount": amt, "entered_at": at}


class Rebuild(unittest.TestCase):
    def bal(self, rows):
        return {r["invoice"]: r["balance"] for r in rows}

    def test_paid_later_is_open_before(self):
        now = [item("A", "10.00")]
        lines = [line("B", "50.00", "2026-11-10T14:00:00"), line("A", "40.00", "2026-11-12T10:00:00")]
        self.assertEqual(self.bal(rebuild(now, lines, "2026-11-10T13:00:00")), {"A": "50.00", "B": "50.00"})
        self.assertEqual(self.bal(rebuild(now, lines, "2026-11-11T09:00:00")), {"A": "50.00"})
        self.assertEqual(self.bal(rebuild(now, lines, "2026-11-13T09:00:00")), {"A": "10.00"})

    def test_future_invoices_and_credits_left_out(self):
        now = [item("A", "50.00", date="2026-11-20"), item("P1", "-30.00", typ="P")]
        self.assertEqual(rebuild(now, [], "2026-11-19T15:00:00"), [])

    def test_writeoff_added_back(self):
        lines = [line("A", "5.00", "2026-11-05T10:00:00"), line("A", "45.00", "2026-11-05T10:00:00")]
        self.assertEqual(self.bal(rebuild([], lines, "2026-11-05T09:00:00")), {"A": "50.00"})


if __name__ == "__main__":
    unittest.main()
