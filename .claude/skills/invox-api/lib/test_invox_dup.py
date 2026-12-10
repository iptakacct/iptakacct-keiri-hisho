import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import invox_dup as d  # noqa: E402


def rec(iid, inv, created, plan, status="completed", amt=15000, sup="サンプル商事", dept="管理部", no=None):
    return {"invoice_id": iid, "supplier_name": sup, "department_name": dept, "amt_invoice": amt,
            "invoice_date": inv, "create_datetime": created, "payment_plan_date": plan,
            "invoice_no": no, "status": status, "url": f"https://web.invox.jp/{iid}"}


T = __import__("datetime").date(2026, 11, 10)


def F(invoices):
    return d.find_suspected_duplicates(invoices, today=T)


A = rec("IR8429094869", "2026/10/01", "2026-10-08T09:00:00", "2026/10/30")
B = rec("IR6718677442", "2026/10/31", "2026-11-02T09:00:00", "2026/10/30", status="wait_export")


class FindTest(unittest.TestCase):
    def test_real_case_flagged(self):
        r = F({A["invoice_id"]: A, B["invoice_id"]: B})
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["later"]["invoice_id"], B["invoice_id"])
        self.assertEqual(r[0]["earlier"]["invoice_id"], A["invoice_id"])

    def test_imported_before_due_is_regular(self):
        b = rec("IR2", "2026/10/31", "2026-10-20T09:00:00", "2026/10/30")
        self.assertEqual(F([A, b]), [])

    def test_different_department_or_number_not_flagged(self):
        self.assertEqual(F([A, dict(B, department_name="営業部")]), [])
        self.assertEqual(F([dict(A, invoice_no="X1"), dict(B, invoice_no="X2")]), [])

    def test_same_number_flagged_even_if_dates_look_normal(self):
        a = dict(A, invoice_no="N1")
        b = dict(rec("IR2", "2026/10/01", "2026-10-20T09:00:00", "2026/10/30"), invoice_no="N1")
        self.assertEqual(len(F([a, b])), 1)

    def test_regular_history_suppresses(self):
        pa = rec("P1", "2026/09/01", "2026-09-05T09:00:00", "2026/09/30")
        pb = rec("P2", "2026/09/02", "2026-09-10T09:00:00", "2026/09/30")
        self.assertEqual(F([pa, pb, A, B]), [])

    def test_invoice_and_receipt_monthly_suppresses(self):
        # 毎月「請求日あり＋請求日なし（領収書）」の同じ番号の組が来る相手は、今月の組も出さない
        kw = dict(sup="サンプルAI社", dept="B部", amt=137.5)
        pa = rec("P1", "2026/09/18", "2026-09-20T09:00:00", "2026/09/18", no="N-4", **kw)
        pb = rec("P2", None, "2026-09-20T09:01:00", "2026/09/18", no="N-4", **kw)
        a = rec("A1", "2026/10/18", "2026-10-20T09:00:00", "2026/10/18", no="N-5", **kw)
        b = rec("B1", None, "2026-10-20T09:01:00", "2026/10/18", no="N-5", **kw)
        self.assertNotIn("B1", [x["later"]["invoice_id"] for x in F([pa, pb, a, b])])
        self.assertEqual(len(F([a, b])), 1)  # 前例が無ければ今までどおり出す
        # 前例があっても、今月が同じ請求書（請求日あり同士）の再アップロードなら出す
        b2 = rec("B2", "2026/10/18", "2026-10-25T09:01:00", "2026/10/18", no="N-5", **kw)
        self.assertIn("B2", [x["later"]["invoice_id"] for x in F([pa, pb, a, b2])])
        # 番号が空白だけの組は請求書と領収書の組とみなさない
        self.assertFalse(d._invoice_and_receipt(dict(a, invoice_no=" "), dict(b, invoice_no=None)))

    def test_late_monthly_with_different_due_not_flagged(self):
        b = rec("IR3", "2026/11/01", "2026-11-10T09:00:00", "2026/11/05")
        self.assertEqual(F([A, b]), [])

    def test_different_amount_not_flagged(self):
        self.assertEqual(F([A, dict(B, amt_invoice=16000)]), [])

    def test_missing_payment_date_not_flagged(self):
        self.assertEqual(F([A, dict(B, payment_plan_date=None)]), [])


class BuildTest(unittest.TestCase):
    def test_mf_numbers_in_body(self):
        items = d.build_items(F([A, B]), "サンプル社",
                              {A["invoice_id"]: 1094, B["invoice_id"]: 1177})
        self.assertIn("#1094", items[0]["body"])
        self.assertIn("#1177", items[0]["body"])

    def test_dismissed_is_not_listed_again(self):
        with tempfile.TemporaryDirectory() as t:
            path = str(Path(t) / "d.json")
            invs = {A["invoice_id"]: A, B["invoice_id"]: B}
            items = d.pending_items(invs, "サンプル社", today=T, dismissed_path=path)
            self.assertEqual([i["key"] for i in items], [B["invoice_id"]])
            d.save_dismissed(path, {B["invoice_id"]})
            self.assertEqual(d.pending_items(invs, "サンプル社", today=T, dismissed_path=path), [])


class ScopeTest(unittest.TestCase):
    def test_old_pair_not_flagged(self):
        self.assertEqual(d.find_suspected_duplicates([A, B], today=__import__("datetime").date(2027, 2, 1)), [])

    def test_different_project_not_flagged(self):
        self.assertEqual(F([dict(A, project_code="06_コンテンツ"), B]), [])


class DismissTest(unittest.TestCase):
    def test_broken_dismissed_file_stops(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "d.json"
            p.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ValueError):
                d.load_dismissed(str(p))
            p.write_text('{"keys": [1]}', encoding="utf-8")
            with self.assertRaises(ValueError):
                d.load_dismissed(str(p))


if __name__ == "__main__":
    unittest.main()
