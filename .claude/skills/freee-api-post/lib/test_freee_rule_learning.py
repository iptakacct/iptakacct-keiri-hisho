"""freee_rule_learning（過去の明細→取引から自動登録ルールの候補を作る）のテスト。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import freee_rule_learning as frl  # noqa: E402

WALLET = 4001


def txn(tid, date, amount, desc, side="expense", status=2, wallet=WALLET):
    return {"id": tid, "date": date, "amount": amount, "description": desc, "entry_side": side,
            "walletable_id": wallet, "status": status}


def deal(did, date, amount, account=100, tax=136, partner=None, details=1, payments=None, wallet=WALLET,
         issue_date=None):
    det = [{"account_item_id": account, "tax_code": tax, "item_id": None, "section_id": None,
            "amount": amount}] * details
    pays = payments if payments is not None else [{"date": date, "from_walletable_id": wallet, "amount": amount}]
    return {"id": did, "issue_date": issue_date or date, "partner_id": partner, "details": det, "payments": pays}


class LinkTest(unittest.TestCase):
    def test_link_unique_payment(self):
        out = frl.link_txns_to_deals([txn(1, "2026-10-01", 500, "A")], [deal(10, "2026-10-01", 500)])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["deal"]["id"], 10)
        self.assertTrue(out[0]["single"])

    def test_link_ambiguous_payment_excluded(self):
        out = frl.link_txns_to_deals([txn(1, "2026-10-01", 500, "A")],
                                     [deal(10, "2026-10-01", 500), deal(11, "2026-10-01", 500)])
        self.assertIsNone(out[0]["deal"])

    def test_link_split_payment_not_single(self):
        out = frl.link_txns_to_deals([txn(1, "2026-10-01", 500, "A")], [deal(10, "2026-10-01", 500, details=2)])
        self.assertFalse(out[0]["single"])

    def test_link_multi_payment_deal_not_single(self):
        pays = [{"date": "2026-10-01", "from_walletable_id": WALLET, "amount": 500},
                {"date": "2026-10-05", "from_walletable_id": WALLET, "amount": 300}]
        out = frl.link_txns_to_deals([txn(1, "2026-10-01", 500, "A")], [deal(10, "2026-10-01", 800, payments=pays)])
        self.assertFalse(out[0]["single"])

    def test_untreated_txn_excluded(self):
        out = frl.link_txns_to_deals([txn(1, "2026-10-01", 500, "A", status=1)], [deal(10, "2026-10-01", 500)])
        self.assertEqual(out, [])


NAMES = {"accounts": {100: "通信費", 101: "雑費", 102: "接待交際費", 103: "消耗品費", 104: "地代家賃"},
         "taxes": {136: "課対仕入10%", 2: "対象外"}, "partners": {7: "株式会社テスト"},
         "items": {}, "sections": {}, "walletables": {WALLET: "みずほ銀行"}}
RISKY = {"接待交際費"}


def entries(*rows):
    """rows: (id, date, amount, desc, account) → link 済みの形と、明細の一覧を返す。"""
    txns, linked = [], []
    for tid, date, amount, desc, account in rows:
        t = txn(tid, date, amount, desc)
        txns.append(t)
        linked.append({"txn": t, "deal": deal(tid * 10, date, amount, account=account), "single": True})
    return linked, txns


def rule(rid, desc, act=1, condition=0, account="通信費", tax="課対仕入10%", side="expense", wallet="みずほ銀行"):
    return {"id": rid, "description": desc, "act": act, "condition": condition, "account_item_name": account,
            "tax_name": tax, "entry_side_str": side, "walletable": wallet, "active": True, "priority": 0}


class ConditionTest(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(frl.decide_condition(["お名前．ｃｏｍ", "お名前．ｃｏｍ"]), (3, "お名前．ｃｏｍ"))

    def test_prefix_condition(self):
        self.assertEqual(frl.decide_condition(["AMAZON MKTP 123", "AMAZON MKTP 456"]), (1, "AMAZON MKTP"))

    def test_partial(self):
        self.assertEqual(frl.decide_condition(["10/1 NTTドコモ", "11/1 NTTドコモ"]), (0, "NTTドコモ"))

    def test_too_short_none(self):
        self.assertIsNone(frl.decide_condition(["ア 1", "ア 2"]))

    def test_matches(self):
        self.assertTrue(frl.matches(0, "ドコモ", "10/1 NTTドコモ"))
        self.assertTrue(frl.matches(1, "AMAZON", "AMAZON MKTP"))
        self.assertFalse(frl.matches(1, "MKTP", "AMAZON MKTP"))
        self.assertTrue(frl.matches(2, "MKTP", "AMAZON MKTP"))
        self.assertFalse(frl.matches(3, "AMAZON", "AMAZON MKTP"))
        self.assertTrue(frl.matches(4, "", "なんでも"))


class CandidatesTest(unittest.TestCase):
    def build(self, linked, txns, rules=()):
        return frl.build_candidates(linked, txns, list(rules), RISKY, NAMES)

    def same2(self, desc="お名前．ｃｏｍ"):
        return entries((1, "2026-07-01", 500, desc, 100), (2, "2026-08-01", 500, desc, 100))

    def test_candidate_two_same(self):
        linked, txns = entries((1, "2026-09-01", 1100, "お名前．ｃｏｍ", 100), (2, "2026-10-01", 1100, "お名前．ｃｏｍ", 100))
        out = self.build(linked, txns)
        self.assertEqual(len(out["candidates"]), 1)
        c = out["candidates"][0]
        self.assertEqual((c["condition"], c["text"], c["account_item_name"], c["tax_name"]),
                         (3, "お名前．ｃｏｍ", "通信費", "課対仕入10%"))
        self.assertEqual((c["kind"], c["count"], c["last_date"], c["walletable_name"], c["entry_side"]),
                         ("new", 2, "2026-10-01", "みずほ銀行", "expense"))
        self.assertIsNone(c["partner_name"])

    def test_one_is_not_enough(self):
        linked, txns = entries((1, "2026-09-01", 1100, "お名前．ｃｏｍ", 100))
        out = self.build(linked, txns)
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["rejected"], {"件数が足りない": 1})

    def test_recent_run_after_change(self):
        linked, txns = entries((1, "2026-05-01", 500, "ABC 1", 101), (2, "2026-06-01", 500, "ABC 2", 101),
                               (3, "2026-07-01", 500, "ABC 3", 100), (4, "2026-08-01", 500, "ABC 4", 100))
        c = self.build(linked, txns)["candidates"][0]
        self.assertEqual((c["account_item_name"], c["count"], c["earlier_other"], c["earlier_last_month"]),
                         ("通信費", 2, 2, "2026-06"))

    def test_mixed_in_recent_rejected(self):
        linked, txns = entries((1, "2026-07-01", 500, "ABC 1", 100), (2, "2026-08-01", 500, "ABC 2", 101))
        self.assertEqual(self.build(linked, txns)["rejected"], {"件数が足りない": 1})

    def test_multi_line_rejected(self):
        linked, txns = self.same2("ABC")
        linked[1]["single"] = False
        self.assertEqual(self.build(linked, txns)["rejected"], {"複数行": 1})

    def test_risky_account_rejected(self):
        linked, txns = entries((1, "2026-07-01", 5000, "スシロー", 102), (2, "2026-08-01", 5000, "スシロー", 102))
        self.assertEqual(self.build(linked, txns)["rejected"], {"税務リスクのある科目": 1})

    def test_large_varying_amount_rejected(self):
        linked, txns = entries((1, "2026-07-01", 120000, "AMAZON", 103), (2, "2026-08-01", 98000, "AMAZON", 103))
        self.assertEqual(self.build(linked, txns)["rejected"], {"10万円以上で金額が毎回違う": 1})

    def test_large_fixed_amount_allowed(self):
        linked, txns = entries((1, "2026-07-01", 150000, "ヤチン", 104), (2, "2026-08-01", 150000, "ヤチン", 104))
        self.assertEqual(len(self.build(linked, txns)["candidates"]), 1)

    def test_empty_key_ignored(self):
        linked, txns = entries((1, "2026-07-01", 500, "123", 100), (2, "2026-08-01", 500, "456", 100))
        out = self.build(linked, txns)
        self.assertEqual((out["candidates"], out["rejected"]), ([], {}))

    def test_condition_too_broad_rejected(self):
        linked, txns = entries((1, "2026-07-01", 500, "ヤマト運輸 1", 100), (2, "2026-08-01", 500, "ヤマト運輸 2", 100))
        txns.append(txn(9, "2026-08-05", 800, "ヤマト運輸ヒキオトシ"))
        self.assertEqual(self.build(linked, txns)["rejected"], {"条件が広すぎる": 1})

    def test_partner_name_filled(self):
        linked, txns = self.same2("テスト")
        for e in linked:
            e["deal"]["partner_id"] = 7
        self.assertEqual(self.build(linked, txns)["candidates"][0]["partner_name"], "株式会社テスト")

    def test_existing_act1_covers(self):
        linked, txns = self.same2()
        self.assertEqual(self.build(linked, txns, [rule(5, "お名前")])["rejected"], {"既にルールがある": 1})

    def test_rule_other_wallet_not_cover(self):
        linked, txns = self.same2()
        out = self.build(linked, txns, [rule(5, "お名前", wallet="JCBカード（API）")])
        self.assertEqual(len(out["candidates"]), 1)

    def test_act0_same_promote(self):
        linked, txns = self.same2()
        c = self.build(linked, txns, [rule(5, "お名前", act=0)])["candidates"][0]
        self.assertEqual((c["kind"], c["rule_id"]), ("promote", 5))

    def test_act0_differs_reported(self):
        linked, txns = self.same2()
        out = self.build(linked, txns, [rule(5, "お名前", act=0, account="雑費")])
        self.assertEqual(out["rejected"], {"推測ルールと実績が違う": 1})

    def test_act7_covers(self):
        linked, txns = self.same2()
        self.assertEqual(self.build(linked, txns, [rule(5, "お名前", act=7)])["rejected"], {"既にルールがある": 1})

    def test_ignored_counted(self):
        txns = [txn(1, "2026-07-01", 500, "ムシ", status=3), txn(2, "2026-08-01", 500, "ムシ", status=3)]
        self.assertEqual(self.build([], txns)["rejected"], {"無視": 1})

    def test_unlinked_counted(self):
        t = txn(1, "2026-07-01", 500, "フリカエ")
        out = self.build([{"txn": t, "deal": None, "single": False}], [t])
        self.assertEqual(out["rejected"], {"取引が特定できない（振替など）": 1})


def cand(key, text="お名前．ｃｏｍ", kind="new", earlier=0):
    return {"key": key, "kind": kind, "rule_id": None, "entry_side": "expense", "walletable_name": "みずほ銀行",
            "condition": 3, "text": text, "account_item_name": "通信費", "tax_name": "課対仕入10%",
            "partner_name": None, "item_name": None, "section_name": None, "count": 2, "last_date": "2026-10-01",
            "earlier_other": earlier, "earlier_last_month": "2026-06" if earlier else None}


class FormatTest(unittest.TestCase):
    def test_format_table(self):
        text = frl.format_candidates("サンプルA合同会社", "2026-11-02", [cand("a", earlier=2)],
                                     {"件数が足りない": 3, "複数行": 1})
        lines = text.splitlines()
        self.assertEqual(lines[0], "freee 自動登録ルールの候補（サンプルA合同会社、2026-11-02 の一覧）")
        self.assertIn("| No. | 収支 | ソース | 摘要（一致の仕方） | 登録する内容 | 過去の件数・最終日 | 種類 |", text)
        self.assertIn("| 1 | 出金 | みずほ銀行 | お名前．ｃｏｍ（完全一致）・過去に別の処理 2件（最終 2026-06） "
                      "| 通信費／課対仕入10% | 2件・最終 2026-10-01 | 新規 |", text)
        self.assertIn("ルールにできないもの 4件（件数が足りない 3件・複数行 1件）", text)


class WeeklyTest(unittest.TestCase):
    def test_weekly_only_new(self):
        state = {"rule_candidates": {"a": {"shown": "2026-10-26", "status": "shown", "reshown": False}}}
        out = frl.select_weekly([cand("a"), cand("b")], state, "2026-11-02")
        self.assertEqual([c["key"] for c in out], ["b"])

    def test_weekly_reshow_after_28_days_once(self):
        state = {"rule_candidates": {"a": {"shown": "2026-10-05", "status": "shown", "reshown": False}}}
        self.assertEqual([c["key"] for c in frl.select_weekly([cand("a")], state, "2026-11-02")], ["a"])
        state["rule_candidates"]["a"]["reshown"] = True
        self.assertEqual(frl.select_weekly([cand("a")], state, "2026-11-30"), [])

    def test_weekly_excluded_never_again(self):
        state = {"rule_candidates": {"a": {"shown": "2026-01-01", "status": "excluded", "reshown": False},
                                     "b": {"shown": "2026-01-01", "status": "created", "reshown": False}}}
        self.assertEqual(frl.select_weekly([cand("a"), cand("b")], state, "2026-11-02"), [])

    def test_mark_shown(self):
        state = {"rule_candidates": {"a": {"shown": "2026-10-05", "status": "shown", "reshown": False}}}
        frl.mark_shown(state, [cand("a"), cand("b")], "2026-11-02")
        self.assertEqual(state["rule_candidates"]["a"], {"shown": "2026-11-02", "status": "shown", "reshown": True})
        self.assertEqual(state["rule_candidates"]["b"], {"shown": "2026-11-02", "status": "shown", "reshown": False})


class ReviewFixTest(unittest.TestCase):
    """2026-11-01 の最終レビュー（C1・I1）の再現。"""

    def build(self, linked, txns):
        return frl.build_candidates(linked, txns, [], RISKY, NAMES)

    def test_reconciled_deal_not_learned(self):
        # 売掛金の消込：取引の発生日（9/30）が入金日より前。新規の登録として学習してはいけない
        txns = [txn(1, "2026-10-10", 33000, "フリコミ カ）テスト", side="income"),
                txn(2, "2026-11-10", 33000, "フリコミ カ）テスト", side="income")]
        deals = [deal(10, "2026-10-10", 33000, issue_date="2026-09-30"),
                 deal(20, "2026-11-10", 33000, issue_date="2026-10-31")]
        out = self.build(frl.link_txns_to_deals(txns, deals), txns)
        self.assertEqual(out["candidates"], [])
        self.assertEqual(out["rejected"], {"消込で処理している": 1})

    def test_latest_ignored_rejects_group(self):
        linked, txns = entries((1, "2026-07-01", 500, "ムシ", 100), (2, "2026-08-01", 500, "ムシ", 100))
        txns.append(txn(3, "2026-09-01", 500, "ムシ", status=3))
        self.assertEqual(self.build(linked, txns)["rejected"], {"無視": 1})

    def test_latest_unlinked_rejects_group(self):
        linked, txns = entries((1, "2026-07-01", 500, "フリカエ", 100), (2, "2026-08-01", 500, "フリカエ", 100))
        t = txn(3, "2026-09-01", 500, "フリカエ")
        txns.append(t)
        linked.append({"txn": t, "deal": None, "single": False})
        self.assertEqual(self.build(linked, txns)["rejected"], {"取引が特定できない（振替など）": 1})

    def test_older_ignored_then_two_registered_ok(self):
        linked, txns = entries((2, "2026-08-01", 500, "ムシ", 100), (3, "2026-09-01", 500, "ムシ", 100))
        txns.insert(0, txn(1, "2026-07-01", 500, "ムシ", status=3))
        c = self.build(linked, txns)["candidates"][0]
        self.assertEqual((c["count"], c["earlier_other"]), (2, 1))


class RiskyTest(unittest.TestCase):
    def test_load_risky_accounts(self):
        import json
        import tempfile
        rules = {"always_deny_accounts": {"_comment": "x", "資本取引": ["資本金"]},
                 "confirm_accounts": {"税務直結": ["接待交際費", "役員報酬"]}}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "journal-risk-rules.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(rules, f, ensure_ascii=False)
            risky = frl.load_risky_accounts(path)
        self.assertEqual(risky, set(frl.DEFAULT_RISKY_ACCOUNTS) | {"資本金", "接待交際費", "役員報酬"})
        self.assertNotIn("通信費", risky)

    def test_ファイルが無ければ組み込みの既定(self):
        risky = frl.load_risky_accounts(os.path.join("no", "such", "journal-risk-rules.json"))
        self.assertEqual(risky, set(frl.DEFAULT_RISKY_ACCOUNTS))
        self.assertIn("役員貸付金", risky)
        self.assertIn("土地", risky)

    def test_設定が不完全なら止める(self):
        import json
        import tempfile
        bad = [{}, {"always_deny_accounts": {}}, {"always_deny_accounts": {}, "confirm_accounts": []},
               {"always_deny_accounts": {}, "confirm_accounts": {"税務": "役員報酬"}},
               {"always_deny_accounts": {}, "confirm_accounts": {"税務": [1]}}]
        for rules in bad:
            with tempfile.TemporaryDirectory() as d:
                path = os.path.join(d, "journal-risk-rules.json")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(rules, f, ensure_ascii=False)
                with self.assertRaises(ValueError, msg=str(rules)):
                    frl.load_risky_accounts(path)

    def test_読めないファイルは止める(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "journal-risk-rules.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{壊れたJSON")
            with self.assertRaises(ValueError):
                frl.load_risky_accounts(path)


if __name__ == "__main__":
    unittest.main()
