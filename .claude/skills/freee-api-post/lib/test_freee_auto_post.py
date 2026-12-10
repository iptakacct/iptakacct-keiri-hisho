"""freee_auto_post.py と freee_cli.py の create-deals／create-transfers／ignore-zero のテスト。freee API はモックする。"""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import freee_api  # noqa: E402
import freee_auto_post as fap  # noqa: E402
import freee_cli  # noqa: E402

TODAY = date(2026, 11, 21)
NAMES = {"accounts": {891: "旅費交通費", 892: "役員借入金", 893: "固定資産仮勘定"}, "taxes": {2: "課対仕入10%"},
         "walletables": {10: "カード", 11: "銀行A", 12: "銀行B"}, "partners": {}, "items": {}, "sections": {}}
RISKY = {"交際費"}


def txn(i, date_, amount=1000, desc="ガソリン", status=1, wid=10, side="expense", **kw):
    return {"id": i, "date": date_, "amount": amount, "description": desc, "status": status, "walletable_id": wid,
            "entry_side": side, **kw}


def deal(i, date_, amount=1000, account=891, wid=10):
    return {"id": i, "issue_date": date_, "type": "expense", "partner_id": None,
            "details": [{"account_item_id": account, "tax_code": 2, "item_id": None, "section_id": None}],
            "payments": [{"date": date_, "from_walletable_id": wid, "amount": amount}], "due_amount": 0}


def history(account=891, n=3, start_day=1):
    txns = [txn(100 + i, f"2026-10-{start_day + i:02d}", status=2) for i in range(n)]
    deals = [deal(200 + i, f"2026-10-{start_day + i:02d}", account=account) for i in range(n)]
    return txns, deals


class TestPlanCreateDeals(unittest.TestCase):
    def plan(self, txns, deals, rules=None, unsettled=None, names=NAMES):
        return fap.plan_create_deals(txns, deals, rules or [], unsettled or [], RISKY, names, TODAY)

    def test_plans_established_pattern(self):
        h, d = history()
        r = self.plan(h + [txn(1, "2026-11-20", 1500)], d)
        self.assertEqual(len(r["plans"]), 1)
        self.assertEqual(r["plans"][0]["body"], {"deal_lines": [{"amount": 1500, "account_item_id": 891, "tax_code": 2}]})

    def test_needs_three(self):
        h, d = history(n=2)
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20")], d)["excluded"], {fap.R_FEW: 1})

    def test_複数行や複数決済の履歴がある組み合わせは登録しない(self):
        h, d = history()
        d[1]["details"].append(dict(d[1]["details"][0]))
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20", 1500)], d)["excluded"], {fap.R_MULTI: 1})
        h, d = history()
        d[0]["payments"].append(dict(d[0]["payments"][0]))
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20", 1500)], d)["excluded"], {fap.R_MULTI: 1})

    def test_old_history_excluded(self):
        h = [txn(100 + i, f"2026-03-0{i + 1}", status=2) for i in range(3)]
        d = [deal(200 + i, f"2026-03-0{i + 1}") for i in range(3)]
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20")], d)["excluded"], {fap.R_OLD: 1})

    def test_amount_over_twice_max(self):
        h, d = history()
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20", 2001)], d)["excluded"], {fap.R_AMOUNT: 1})
        self.assertEqual(len(self.plan(h + [txn(1, "2026-11-20", 2000)], d)["plans"]), 1)

    def test_risky_accounts_never_planned(self):
        for acct in (892, 893):
            h, d = history(account=acct)
            names = {**NAMES, "accounts": {**NAMES["accounts"], 891: "旅費交通費"}}
            r = self.plan(h + [txn(1, "2026-11-20")], d, names=names)
            self.assertEqual(r["plans"], [], acct)
            self.assertEqual(r["excluded"], {fap.R_RISKY: 1})

    def test_rule_covered_left_to_apply_rules(self):
        h, d = history()
        rule = {"act": 1, "active": True, "condition": 0, "description": "ガソリン", "walletable": "カード",
                "entry_side_str": "expense"}
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20")], d, rules=[rule])["excluded"], {fap.R_RULE: 1})

    def test_reconcile_candidate_excluded(self):
        h, d = history()
        unsettled = [{"id": 9, "issue_date": "2026-11-01", "due_amount": 1000, "type": "expense", "partner_id": 3}]
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20", 1000)], d, unsettled=unsettled)["excluded"],
                         {fap.R_RECONCILE: 1})

    def test_unstable_account_excluded(self):
        h, d = history()
        d[0] = deal(200, "2026-10-01", account=893)
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20")], d)["excluded"], {fap.R_UNSTABLE: 1})

    def test_other_walletable_not_mixed(self):
        h, d = history()
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20", wid=11)], d)["excluded"], {fap.R_FEW: 1})

    def test_latest_ignored_blocks(self):
        h, d = history()
        h.append(txn(150, "2026-11-10", status=3))
        self.assertEqual(self.plan(h + [txn(1, "2026-11-20")], d)["excluded"], {fap.R_LATEST: 1})

    def test_limit(self):
        h, d = history()
        r = fap.plan_create_deals(h + [txn(i, "2026-11-20", 100 + i) for i in range(1, 6)], d, [], [], RISKY, NAMES,
                                  TODAY, limit=2)
        self.assertEqual(len(r["plans"]), 2)


class TestTransfers(unittest.TestCase):
    HIST = {(11, 12): 2}

    def test_unique_pair(self):
        t = [txn(1, "2026-11-20", 50000, "振替", wid=11, walletable_type="bank_account"),
             txn(2, "2026-11-21", 50000, "入金", wid=12, side="income", walletable_type="bank_account")]
        r = fap.plan_create_transfers(t, self.HIST, TODAY)
        self.assertEqual(len(r["plans"]), 1)
        self.assertEqual(r["plans"][0]["body"]["transfer_from_line"]["walletable_id"], 11)
        self.assertEqual(r["plans"][0]["body"]["transfer_to_lines"][0]["amount"], 50000)

    def test_ambiguous_excluded(self):
        t = [txn(1, "2026-11-20", 50000, wid=11), txn(2, "2026-11-20", 50000, wid=12, side="income"),
             txn(3, "2026-11-21", 50000, wid=12, side="income")]
        r = fap.plan_create_transfers(t, self.HIST, TODAY)
        self.assertEqual(r["plans"], [])
        self.assertEqual(r["excluded"], {"相手が一意でない": 1})

    def test_no_history_excluded(self):
        t = [txn(1, "2026-11-20", 50000, wid=11), txn(2, "2026-11-20", 50000, wid=12, side="income")]
        self.assertEqual(fap.plan_create_transfers(t, {(11, 12): 1}, TODAY)["excluded"], {"過去の振替の実績が無い組": 1})

    def test_far_dates_and_same_wallet(self):
        t = [txn(1, "2026-11-10", 50000, wid=11), txn(2, "2026-11-20", 50000, wid=12, side="income"),
             txn(3, "2026-11-20", 7, wid=11), txn(4, "2026-11-20", 7, wid=11, side="income")]
        self.assertEqual(fap.plan_create_transfers(t, self.HIST, TODAY)["plans"], [])

    def test_history_pairs(self):
        self.assertEqual(fap.transfer_history([{"from_walletable_id": 11, "to_walletables": [{"walletable_id": 12}]},
                                               {"from_walletable_id": 12, "to_walletable_id": 11}]),
                         {(11, 12): 1, (12, 11): 1})


class TestIgnoreAndTransient(unittest.TestCase):
    def test_zero_only(self):
        t = [txn(1, "2026-11-20", 0), txn(2, "2026-11-20", 5), txn(3, "2026-11-20", 0, status=2)]
        self.assertEqual([x["id"] for x in fap.plan_ignore_zero(t, TODAY)], [1])

    def test_missing_amount_not_zero(self):
        t = [txn(1, "2026-11-20", None), txn(2, "", 0), txn(3, "2026-11-20", 0)]
        self.assertEqual([x["id"] for x in fap.plan_ignore_zero(t, TODAY)], [3])

    def test_is_transient(self):
        self.assertTrue(fap.is_transient(freee_api.FreeeApiError("HTTP 503: x")))
        self.assertTrue(fap.is_transient(OSError("getaddrinfo failed")))
        self.assertFalse(fap.is_transient(freee_api.FreeeApiError("HTTP 400: x")))
        self.assertFalse(fap.is_transient(freee_api.FreeeApiError("HTTP 401: x")))


def _write(d, extra, auto_post=None):
    entry = {"name": "テスト", "company_id": 5, "instance": "test", "credentials_path": "c.json", **extra}
    if auto_post is not None:
        entry["auto_post"] = auto_post
    p = os.path.join(d, "companies.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"companies": [entry]}, f)
    return p


class Api:
    def __init__(self, txns, after_status=2, post_error=None, get_error=None, status_by_id=None,
                 status_on_error=None):
        self.txns, self.after_status, self.post_error, self.get_error = txns, after_status, post_error, get_error
        self.status_by_id, self.status_on_error = status_by_id or {}, status_on_error
        self.posted = []
        self.errored = False

    def __call__(self, token, company_id, method, path, body=None, company_query=True):
        if self.get_error:
            raise self.get_error
        if method == "POST":
            if self.post_error:
                self.errored = True
                raise self.post_error
            self.posted.append((path, body, company_query))
            return {"deal_ids": [77]}
        if path.startswith("/api/1/wallet_txns?"):
            return {"wallet_txns": self.txns} if "offset=0" in path else {"wallet_txns": []}
        if path.startswith("/api/1/wallet_txns/"):
            txn_id = int(path.rsplit("/", 1)[1])
            if self.posted and txn_id in self.status_by_id:
                return {"wallet_txn": {"status": self.status_by_id[txn_id]}}
            if self.errored and self.status_on_error is not None:
                return {"wallet_txn": {"status": self.status_on_error}}
            return {"wallet_txn": {"status": self.after_status if self.posted else 1}}
        if path.startswith("/api/1/deals?"):
            return {"deals": DEALS} if ("status=settled" in path and "offset=0" in path) else {"deals": []}
        if path.startswith("/api/1/transfers?"):
            return {"transfers": [{"from_walletable_id": 11, "to_walletables": [{"walletable_id": 12}]}] * 2
                    if "offset=0" in path else []}
        if path.startswith("/api/1/user_matchers"):
            return {"data": []}
        if path == "/api/1/account_items":
            return {"account_items": [{"id": 891, "name": "旅費交通費"}]}
        if path == "/api/1/taxes/codes":
            return {"taxes": [{"code": 2, "name_ja": "課対仕入10%"}]}
        if path in ("/api/1/items", "/api/1/sections"):
            return {path.rsplit("/", 1)[1]: []}
        if path == "/api/1/walletables":
            return {"walletables": [{"id": 10, "name": "カード"}]}
        if path.startswith("/api/1/partners"):
            return {"partners": []}
        raise AssertionError(path)


HIST_TXNS, DEALS = history()


def run(kind, repo, txns, extra, api, execute=True, auto_post=None):
    args = argparse.Namespace(companies_json=_write(repo, extra, auto_post), repo_root=repo, company_key=None,
                              execute=execute, days=90, history_days=365)
    os.makedirs(os.path.join(repo, ".claude", "hooks"), exist_ok=True)
    with open(os.path.join(repo, ".claude", "hooks", "journal-risk-rules.json"), "w", encoding="utf-8") as f:
        json.dump({"always_deny_accounts": {}, "confirm_accounts": {}}, f)
    err = io.StringIO()
    with mock.patch("freee_api.api_call", side_effect=api), \
            mock.patch("freee_api.ensure_access_token", return_value="t"), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        rc = {"deal": freee_cli.cmd_create_deals, "transfer": freee_cli.cmd_create_transfers,
              "ignore": freee_cli.cmd_ignore_zero}[kind](args)
    log = os.path.join(repo, "test", "work", freee_cli.AUTO_POST_LOGS[kind])
    lines = [json.loads(x) for x in open(log, encoding="utf-8")] if os.path.exists(log) else []
    return rc, lines, err.getvalue()


ON = {"auto_create_deal": {"enabled": True, "execute": True}, "auto_create_transfer": {"enabled": True, "execute": True},
      "auto_ignore_zero": {"enabled": True, "execute": True}}


class TestCli(unittest.TestCase):
    def test_deal_execute_posts_without_company_query_and_logs(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)])
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("deal", d, api.txns, ON, api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.posted, [("/api/1/wallet_txns/1/create_deal",
                                       {"company_id": 5, "deal_lines": [{"amount": 1500, "account_item_id": 891,
                                                                         "tax_code": 2}]}, False)])
        self.assertEqual(log[0]["result"], "done")
        self.assertEqual(log[0]["evidence"], 3)

    def test_deal_dry_run_does_not_post(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)])
        with tempfile.TemporaryDirectory() as d:
            rc, log, err = run("deal", d, api.txns, ON, api, execute=False)
        self.assertEqual((rc, api.posted, log), (0, [], []))
        self.assertIn("予定", err)

    def test_execute_false_in_settings_does_not_post(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)])
        with tempfile.TemporaryDirectory() as d:
            run("deal", d, api.txns, {"auto_create_deal": {"enabled": True, "execute": False}}, api)
        self.assertEqual(api.posted, [])

    def test_auto_post_false_never_writes(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)])
        with tempfile.TemporaryDirectory() as d:
            rc, _, _ = run("deal", d, api.txns, ON, api, auto_post=False)
        self.assertEqual((rc, api.posted), (0, []))

    def test_disabled_by_default(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)])
        with tempfile.TemporaryDirectory() as d:
            run("deal", d, api.txns, {}, api)
        self.assertEqual(api.posted, [])

    def test_mismatch_is_failure(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)], after_status=1)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("deal", d, api.txns, ON, api)
        self.assertEqual(rc, 1)
        self.assertEqual(log[0]["result"], "mismatch")

    def test_reconcile_limit_null_does_not_stop_create_deals(self):
        # 消込の設定（limit）が壊れていても、明細からの自動登録は payee_map だけ読んで動く
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)])
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("deal", d, api.txns, {**ON, "auto_reconcile": {"limit": None, "payee_map": {}}}, api)
        self.assertEqual((rc, log[0]["result"]), (0, "done"))

    def test_execute_omitted_is_plan_only(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)])
        with tempfile.TemporaryDirectory() as d:
            rc, log, err = run("deal", d, api.txns, {"auto_create_deal": {"enabled": True}}, api)
        self.assertEqual((rc, api.posted, log), (0, [], []))
        self.assertIn("予定", err)

    def test_409_is_excluded_when_txn_is_confirmed_processed(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)], post_error=freee_api.FreeeApiError("HTTP 409: done"),
                  status_on_error=2)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("deal", d, api.txns, ON, api)
        self.assertEqual((rc, log[0]["result"]), (0, "excluded"))

    def test_409_is_failure_when_txn_is_not_processed(self):
        api = Api(HIST_TXNS + [txn(1, "2026-11-20", 1500)], post_error=freee_api.FreeeApiError("HTTP 409: done"))
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("deal", d, api.txns, ON, api)
        self.assertEqual((rc, log[0]["result"]), (1, "mismatch"))

    def test_transient_error_not_reported(self):
        api = Api([], get_error=freee_api.FreeeApiError("HTTP 503: maintenance"))
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run("deal", d, [], ON, api)
        self.assertEqual(rc, 0)
        self.assertNotIn("FAILURES", err)

    def test_hard_error_reported(self):
        api = Api([], get_error=freee_api.FreeeApiError("HTTP 401: bad"))
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = run("deal", d, [], ON, api)
        self.assertEqual(rc, 1)
        self.assertIn("FAILURES", err)

    def test_ignore_zero(self):
        api = Api([txn(1, "2026-11-20", 0)], after_status=3)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("ignore", d, api.txns, ON, api)
        self.assertEqual((rc, log[0]["result"]), (0, "done"))
        self.assertEqual(api.posted[0][0], "/api/1/wallet_txns/1/ignore")

    def test_ignore_409_needs_ignored_status(self):
        # 無視の409は「無視済み」のときだけ済み。登録済み（決済済み）なら食い違い
        err = freee_api.FreeeApiError("HTTP 409: done")
        api = Api([txn(1, "2026-11-20", 0)], post_error=err, status_on_error=2)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("ignore", d, api.txns, ON, api)
        self.assertEqual((rc, log[0]["result"]), (1, "mismatch"))
        api = Api([txn(1, "2026-11-20", 0)], post_error=err, status_on_error=3)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("ignore", d, api.txns, ON, api)
        self.assertEqual((rc, log[0]["result"]), (0, "excluded"))

    def test_transfer_posts_from_expense_side(self):
        t = [txn(1, "2026-11-20", 50000, "振替", wid=11, walletable_type="bank_account"),
             txn(2, "2026-11-20", 50000, "入金", wid=12, side="income", walletable_type="bank_account")]
        api = Api(t)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("transfer", d, t, ON, api)
        self.assertEqual(rc, 0)
        path, body, cq = api.posted[0]
        self.assertEqual(path, "/api/1/wallet_txns/1/create_transfer")
        self.assertEqual(body["transfer_to_lines"][0]["walletable_id"], 12)
        self.assertEqual(log[0]["pair_txn_id"], 2)


    def test_transfer_incoming_side_unprocessed_is_failure(self):
        t = [txn(1, "2026-11-20", 50000, "振替", wid=11, walletable_type="bank_account"),
             txn(2, "2026-11-20", 50000, "入金", wid=12, side="income", walletable_type="bank_account")]
        api = Api(t, status_by_id={1: 2, 2: 1})
        with tempfile.TemporaryDirectory() as d:
            rc, log, err = run("transfer", d, t, ON, api)
        self.assertEqual((rc, log[0]["result"]), (1, "mismatch"))
        self.assertIn("入金側", err)


    def test_transfer_409_needs_both_sides_processed(self):
        t = [txn(1, "2026-11-20", 50000, "振替", wid=11, walletable_type="bank_account"),
             txn(2, "2026-11-20", 50000, "入金", wid=12, side="income", walletable_type="bank_account")]
        err = freee_api.FreeeApiError("HTTP 409: done")
        # 出金側だけ処理済み → 失敗
        api = Api(t, post_error=err, status_on_error=1, status_by_id={})
        api.status_by_id = {}
        orig = api.__call__

        def call(token, cid, method, path, body=None, company_query=True):
            if method == "GET" and path == "/api/1/wallet_txns/1" and api.errored:
                return {"wallet_txn": {"status": 2}}
            return orig(token, cid, method, path, body, company_query)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("transfer", d, t, ON, call)
        self.assertEqual((rc, log[0]["result"]), (1, "mismatch"))
        # 両方処理済み → 既に済み
        api2 = Api(t, post_error=err, status_on_error=2)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = run("transfer", d, t, ON, api2)
        self.assertEqual((rc, log[0]["result"]), (0, "excluded"))


class TestUndoGuards(unittest.TestCase):
    def _args(self, d, extra, deal_id=77):
        return argparse.Namespace(companies_json=_write(d, extra), repo_root=d, company_key="テスト", deal_id=deal_id,
                                  transfer_id=deal_id)

    def _run(self, extra):
        with tempfile.TemporaryDirectory() as d, mock.patch("freee_api.api_call") as api, \
                mock.patch("freee_api.ensure_access_token", return_value="t"), contextlib.redirect_stderr(io.StringIO()):
            rc = (freee_cli.cmd_create_deals_undo(self._args(d, extra)),
                  freee_cli.cmd_create_transfers_undo(self._args(d, extra)))
            return rc, api.call_count

    def test_undo_refuses_unlogged(self):
        self.assertEqual(self._run(ON), ((1, 1), 0))

    def test_undo_refuses_auto_post_false(self):
        self.assertEqual(self._run({**ON, "auto_post": False}), ((1, 1), 0))


if __name__ == "__main__":
    unittest.main()
