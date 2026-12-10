import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import mf_monthly_check as C  # noqa: E402


def _j(date, partner):
    return {"transaction_date": date, "branches": [{"debitor": {"trade_partner_name": partner}, "creditor": {}}]}


class SimilarPartnersTest(unittest.TestCase):
    P = [{"name": "株式会社サンプル商事", "code": "A1", "invoice_registration_number": "T4110001024784"},
         {"name": "サンプル商事", "code": "A2"},
         {"name": "株式会社Beta", "code": "A3"},
         {"name": "個人Aさん", "code": "A4"},
         {"name": "SMP", "code": "A5", "invoice_registration_number": "T4110001024784"}]

    def test_flags_same_name_and_same_invoice_when_used_this_month(self):
        got = C.check_similar_partners(self.P, [_j("2026-11-30", "株式会社サンプル商事")], "2026-11")
        pairs = {(tuple(f["names"]), f["reason"]) for f in got}
        self.assertIn((("株式会社サンプル商事", "サンプル商事"), "法人格と空白を除くと同じ名前"), pairs)
        self.assertIn((("株式会社サンプル商事", "SMP"), "登録番号が同じ"), pairs)
        self.assertTrue(all(f["severity"] == "B" for f in got))
        self.assertNotIn("個人Aさん", str(got))

    def test_skips_pairs_unused_this_month_and_known_safe(self):
        self.assertEqual(C.check_similar_partners(self.P, [_j("2026-10-30", "サンプル商事")], "2026-11"), [])
        safe = {frozenset(("A1", "A2")), frozenset(("A1", "A5"))}
        self.assertEqual(C.check_similar_partners(self.P, [_j("2026-11-30", "サンプル商事")], "2026-11", safe), [])

    def test_different_invoice_numbers_are_different_companies(self):
        ps = [{"name": "株式会社山本商事", "code": "B1", "invoice_registration_number": "T1000000000001"},
              {"name": "株式会社山本商事東京", "code": "B2", "invoice_registration_number": "T1000000000002"}]
        self.assertEqual(C.check_similar_partners(ps, [_j("2026-11-01", "株式会社山本商事")], "2026-11"), [])

    def test_fetch_error_is_reported(self):
        data = {"target_month": "2026-11", "company_name": "テスト", "journals": [],
                "fetch_errors": {"trade_partners": "取引先の一覧を読めませんでした：x"}}
        self.assertIn("取引先の二重登録チェック: 取引先の一覧を読めませんでした", C.run_monthly_check(data))

    def test_report_runs_with_partners(self):
        data = {"target_month": "2026-11", "company_name": "テスト", "journals": [_j("2026-11-30", "サンプル商事")],
                "trade_partners": self.P}
        report = C.run_monthly_check(data)
        self.assertIn("取引先の二重登録の疑い", report)


if __name__ == "__main__":
    unittest.main()
