"""freee_reconcile.py（明細の自動消込の判定）のユニットテスト。
APIレスポンスと同じ構造のdict/listを渡す純粋関数のみを対象にする。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import freee_reconcile as fr  # noqa: E402


def _txn(txn_id, d, amount, description, side="expense", status=1, walletable_id=10):
    return {"id": txn_id, "date": d, "amount": amount, "description": description,
            "entry_side": side, "status": status, "walletable_id": walletable_id,
            "walletable_type": "bank_account"}


def _deal(deal_id, issue_date, due, partner_id, type_="expense", payments=()):
    return {"id": deal_id, "issue_date": issue_date, "due_amount": due, "amount": due,
            "partner_id": partner_id, "type": type_, "status": "unsettled",
            "payments": list(payments)}


def _pay(d, amount, walletable_id=10):
    return {"date": d, "amount": amount, "from_walletable_id": walletable_id,
            "from_walletable_type": "bank_account"}


class TestPayeeKey(unittest.TestCase):
    def test_strips_furikomi_and_corporate_suffix(self):
        self.assertEqual(fr.payee_key("振込 マルゴトケイリ（ド"), "マルゴトケイリ")

    def test_half_width_kana_and_prefix_abbreviation(self):
        self.assertEqual(fr.payee_key("振込  ｶ)ｽｶｲﾊﾞ-ﾄﾞ"), "スカイバ-ド")

    def test_middle_abbreviation_removed(self):
        self.assertEqual(fr.payee_key("フリコミ ヤマダ（カ）トウキヨウ"), "ヤマダトウキヨウ")

    def test_trailing_numbers_removed(self):
        self.assertEqual(fr.payee_key("振込 タナカタロウ 0012345"), "タナカタロウ")

    def test_fixed_words_only_gives_empty(self):
        self.assertEqual(fr.payee_key("振込手数料"), "")
        self.assertEqual(fr.payee_key("デビット 588025"), "")

    def test_too_short_gives_empty(self):
        self.assertEqual(fr.payee_key("振込 アイ"), "")


class TestBuildPayeeMap(unittest.TestCase):
    def test_single_payment_maps_key_to_partner(self):
        txns = [_txn(1, "2026-08-31", 33000, "振込 マルゴトケイリ（ド", status=2)]
        deals = [_deal(100, "2026-08-01", 0, 7, payments=[_pay("2026-08-31", 33000)])]
        self.assertEqual(fr.build_payee_map(txns, deals), {"マルゴトケイリ": 7})

    def test_several_payments_of_one_partner_summing_to_amount(self):
        txns = [_txn(1, "2026-09-30", 99000, "振込 マルゴトケイリ（ド", status=2)]
        deals = [_deal(100 + i, f"2026-0{5 + i}-01", 0, 7, payments=[_pay("2026-09-30", 33000)])
                 for i in range(3)]
        self.assertEqual(fr.build_payee_map(txns, deals), {"マルゴトケイリ": 7})

    def test_other_partners_paid_same_day_do_not_hide_the_match(self):
        txns = [_txn(1, "2026-09-30", 99000, "振込 マルゴトケイリ（ド", status=2)]
        deals = [_deal(100 + i, f"2026-0{5 + i}-01", 0, 7, payments=[_pay("2026-09-30", 33000)])
                 for i in range(3)]
        deals.append(_deal(200, "2026-09-01", 0, 9, payments=[_pay("2026-09-30", 12000)]))
        self.assertEqual(fr.build_payee_map(txns, deals), {"マルゴトケイリ": 7})

    def test_interest_is_not_a_payee(self):
        self.assertEqual(fr.payee_key("普通預金 利息"), "")

    def test_other_walletable_or_date_is_ignored(self):
        txns = [_txn(1, "2026-08-31", 33000, "振込 マルゴトケイリ（ド", status=2)]
        deals = [_deal(100, "2026-08-01", 0, 7, payments=[_pay("2026-08-31", 33000, walletable_id=99)]),
                 _deal(101, "2026-08-01", 0, 8, payments=[_pay("2026-08-30", 33000)])]
        self.assertEqual(fr.build_payee_map(txns, deals), {})

    def test_conflicting_partners_drop_the_key(self):
        txns = [_txn(1, "2026-07-31", 33000, "振込 マルゴトケイリ（ド", status=2),
                _txn(2, "2026-08-31", 33000, "振込 マルゴトケイリ（ド", status=2)]
        deals = [_deal(100, "2026-07-01", 0, 7, payments=[_pay("2026-07-31", 33000)]),
                 _deal(101, "2026-08-01", 0, 8, payments=[_pay("2026-08-31", 33000)])]
        self.assertEqual(fr.build_payee_map(txns, deals), {})

    def test_untreated_txns_are_not_used(self):
        txns = [_txn(1, "2026-08-31", 33000, "振込 マルゴトケイリ（ド", status=1)]
        deals = [_deal(100, "2026-08-01", 0, 7, payments=[_pay("2026-08-31", 33000)])]
        self.assertEqual(fr.build_payee_map(txns, deals), {})


class TestPlanReconciles(unittest.TestCase):
    MAP = {"マルゴトケイリ": 7}

    def _ids(self, plans):
        return [(p["txn"]["id"], [d["deal_id"] for d in p["deals"]], p["kind"]) for p in plans]

    def test_single_candidate_in_company(self):
        txns = [_txn(1, "2026-10-31", 50000, "振込 ナゾノカイシヤ", side="income")]
        deals = [_deal(100, "2026-09-30", 50000, 3, type_="income"),
                 _deal(101, "2026-09-30", 50000, 4, type_="expense")]
        self.assertEqual(self._ids(fr.plan_reconciles(txns, deals, {})), [(1, [100], "single")])

    def test_single_without_resolved_payee_is_flagged_as_candidate(self):
        txns = [_txn(1, "2026-10-31", 50000, "振込 ナゾノカイシヤ", side="income")]
        deals = [_deal(100, "2026-09-30", 50000, 3, type_="income")]
        self.assertFalse(fr.plan_reconciles(txns, deals, {})[0]["payee_resolved"])

    def test_single_with_resolved_payee_is_not_flagged(self):
        txns = [_txn(1, "2026-10-31", 33000, "振込 マルゴトケイリ（ド")]
        deals = [_deal(100, "2026-09-30", 33000, 7)]
        self.assertTrue(fr.plan_reconciles(txns, deals, self.MAP)[0]["payee_resolved"])

    def test_single_is_refused_when_payee_is_another_partner(self):
        txns = [_txn(1, "2026-10-31", 33000, "振込 マルゴトケイリ（ド")]
        deals = [_deal(100, "2026-09-30", 33000, 9)]
        self.assertEqual(fr.plan_reconciles(txns, deals, self.MAP), [])

    def test_direction_must_match(self):
        txns = [_txn(1, "2026-10-31", 50000, "振込 ナゾノカイシヤ", side="income")]
        deals = [_deal(101, "2026-09-30", 50000, 4, type_="expense")]
        self.assertEqual(fr.plan_reconciles(txns, deals, {}), [])

    def test_deal_after_txn_date_is_excluded(self):
        txns = [_txn(1, "2026-09-30", 33000, "振込 ナゾノカイシヤ")]
        deals = [_deal(100, "2026-10-01", 33000, 3)]
        self.assertEqual(fr.plan_reconciles(txns, deals, {}), [])

    def test_two_same_amount_without_partner_is_left(self):
        txns = [_txn(1, "2026-10-31", 33000, "振込 ナゾノカイシヤ")]
        deals = [_deal(100, "2026-08-01", 33000, 3), _deal(101, "2026-09-01", 33000, 3)]
        self.assertEqual(fr.plan_reconciles(txns, deals, {}), [])

    def test_two_same_amount_with_partner_takes_oldest(self):
        txns = [_txn(1, "2026-10-31", 33000, "振込 マルゴトケイリ（ド")]
        deals = [_deal(101, "2026-09-01", 33000, 7), _deal(100, "2026-08-01", 33000, 7),
                 _deal(102, "2026-07-01", 33000, 9)]
        self.assertEqual(self._ids(fr.plan_reconciles(txns, deals, self.MAP)),
                         [(1, [100], "oldest_same_amount")])

    def test_oldest_sum_of_partner(self):
        txns = [_txn(1, "2026-09-30", 99000, "振込 マルゴトケイリ（ド")]
        deals = [_deal(103, "2026-09-01", 33000, 7), _deal(100, "2026-05-31", 33000, 7),
                 _deal(101, "2026-07-01", 33000, 7), _deal(102, "2026-08-01", 33000, 7),
                 _deal(104, "2026-10-01", 33000, 7)]
        plans = fr.plan_reconciles(txns, deals, self.MAP)
        self.assertEqual(self._ids(plans), [(1, [100, 101, 102], "oldest_sum")])
        self.assertEqual([d["amount"] for d in plans[0]["deals"]], [33000, 33000, 33000])

    def test_oldest_sum_overshoot_is_left(self):
        txns = [_txn(1, "2026-09-30", 50000, "振込 マルゴトケイリ（ド")]
        deals = [_deal(100, "2026-07-01", 33000, 7), _deal(101, "2026-08-01", 33000, 7)]
        self.assertEqual(fr.plan_reconciles(txns, deals, self.MAP), [])

    def test_oldest_sum_uses_due_amount(self):
        txns = [_txn(1, "2026-09-30", 43000, "振込 マルゴトケイリ（ド")]
        deals = [_deal(100, "2026-07-01", 10000, 7), _deal(101, "2026-08-01", 33000, 7)]
        self.assertEqual([d["amount"] for d in fr.plan_reconciles(txns, deals, self.MAP)[0]["deals"]],
                         [10000, 33000])

    def test_deal_is_not_used_twice(self):
        txns = [_txn(1, "2026-10-01", 50000, "振込 ナゾノカイシヤ", side="income"),
                _txn(2, "2026-10-02", 50000, "振込 ナゾノカイシヤ", side="income")]
        deals = [_deal(100, "2026-09-30", 50000, 3, type_="income")]
        self.assertEqual(self._ids(fr.plan_reconciles(txns, deals, {})), [(1, [100], "single")])

    def test_older_txn_is_processed_first(self):
        txns = [_txn(2, "2026-10-02", 50000, "振込 ナゾノカイシヤ", side="income"),
                _txn(1, "2026-10-01", 50000, "振込 ナゾノカイシヤ", side="income")]
        deals = [_deal(100, "2026-09-30", 50000, 3, type_="income")]
        self.assertEqual(self._ids(fr.plan_reconciles(txns, deals, {})), [(1, [100], "single")])

    def test_settled_txns_are_ignored(self):
        txns = [_txn(1, "2026-10-01", 50000, "振込 ナゾノカイシヤ", side="income", status=2)]
        deals = [_deal(100, "2026-09-30", 50000, 3, type_="income")]
        self.assertEqual(fr.plan_reconciles(txns, deals, {}), [])

    def test_limit(self):
        txns = [_txn(i, f"2026-10-{i:02d}", 1000 + i, "振込 ナゾノカイシヤ", side="income") for i in range(1, 6)]
        deals = [_deal(100 + i, "2026-09-30", 1000 + i, 3, type_="income") for i in range(1, 6)]
        self.assertEqual(len(fr.plan_reconciles(txns, deals, {}, limit=3)), 3)


if __name__ == "__main__":
    unittest.main()
