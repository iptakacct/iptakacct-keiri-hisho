"""freee_cli.py の reconcile／reconcile-undo（明細の自動消込）のテスト。freee API はモックする。"""
import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import freee_api  # noqa: E402
from freee_cli import cmd_reconcile, cmd_reconcile_undo, reconcile_options  # noqa: E402

TXN = {"id": 1, "date": "2026-09-30", "amount": 99000, "description": "振込 マルゴトケイリ（ド",
       "entry_side": "expense", "status": 1, "walletable_id": 10}
DEALS = [{"id": 100 + i, "issue_date": f"2026-0{5 + i}-01", "due_amount": 33000, "partner_id": 7,
          "type": "expense", "status": "unsettled", "payments": []} for i in range(3)]


def _write_companies(d, auto_reconcile, auto_post=None):
    entry = {"name": "テスト合同会社", "company_id": 5, "instance": "test",
             "credentials_path": "creds.json", "auto_reconcile": auto_reconcile}
    if auto_post is not None:
        entry["auto_post"] = auto_post
    path = os.path.join(d, "companies.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"companies": [entry]}, f, ensure_ascii=False)
    return path


class _Api:
    """GET は一覧・読み直しを返し、POST を記録する。post_error を入れると POST で例外。"""

    def __init__(self, after_status=2, after_due=0, post_error=None, payments=None):
        self.posted = []
        self.after_status, self.after_due, self.post_error = after_status, after_due, post_error
        # 既定は明細と同じ口座・日付の決済がある（＝この明細で消し込まれた）
        self.payments = payments

    def __call__(self, token, company_id, method, path, body=None, company_query=True):
        if method == "POST":
            # 消込・取り消しは company_id を本文で受け、クエリにあると400（2026-12-01〜）
            assert company_query is False, "wallet_txns系のPOSTは company_query=False"
            self.posted.append((path, body))
            if self.post_error:
                raise self.post_error
            return {"wallet_txn_id": 1, "deal_ids": [d["id"] for d in DEALS], "new_deal_id": None}
        if path.startswith("/api/1/wallet_txns?"):
            return {"wallet_txns": [TXN]} if "offset=0" in path else {"wallet_txns": []}
        if path.startswith("/api/1/deals?status=unsettled"):
            return {"deals": DEALS} if "offset=0" in path else {"deals": []}
        if path.startswith("/api/1/deals?status=settled"):
            return {"deals": []}
        if path.startswith("/api/1/wallet_txns/"):
            return {"wallet_txn": {"id": 1, "status": self.after_status}}
        if path.startswith("/api/1/deals/"):
            deal_id = int(path.rsplit("/", 1)[1])
            due = next(d["due_amount"] for d in DEALS if d["id"] == deal_id)
            payments = self.payments if self.payments is not None else [
                {"from_walletable_id": TXN["walletable_id"], "date": TXN["date"], "amount": due}]
            return {"deal": {"id": deal_id, "due_amount": self.after_due, "payments": payments}}
        raise AssertionError(path)


def _run(repo_root, auto_reconcile, api, dry_run=False, auto_post=None):
    args = argparse.Namespace(companies_json=_write_companies(repo_root, auto_reconcile, auto_post),
                              repo_root=repo_root, dry_run=dry_run, days=90, history_days=365)
    err = io.StringIO()
    with mock.patch("freee_api.api_call", side_effect=api), \
            mock.patch("freee_api.ensure_access_token", return_value="t"), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        rc = cmd_reconcile(args)
    log_path = os.path.join(repo_root, "test", "work", "freee-reconcile-log.jsonl")
    log = []
    if os.path.exists(log_path):
        with open(log_path, encoding="utf-8") as f:
            log = [json.loads(line) for line in f]
    return rc, log, err.getvalue()


MAP = {"マルゴトケイリ": 7}


class TestReconcileOptions(unittest.TestCase):
    def test_default_is_off(self):
        self.assertFalse(reconcile_options({})["enabled"])

    def test_auto_post_false_forces_off(self):
        self.assertFalse(reconcile_options({"auto_post": False, "auto_reconcile": {"enabled": True}})["enabled"])

    def test_execute_defaults_to_false(self):
        opt = reconcile_options({"auto_reconcile": {"enabled": True}})
        self.assertTrue(opt["enabled"])
        self.assertFalse(opt["execute"])
        self.assertEqual(opt["limit"], 20)


class TestCmdReconcile(unittest.TestCase):
    def test_execute_false_only_plans(self):
        api = _Api()
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "payee_map": MAP}, api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.posted, [])
        self.assertEqual([e["result"] for e in log], ["planned"])

    def test_execute_posts_oldest_sum_and_verifies(self):
        api = _Api()
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.posted, [("/api/1/wallet_txns/1/reconcile",
                                       {"company_id": 5, "deals": [{"deal_id": 100, "amount": 33000},
                                                                   {"deal_id": 101, "amount": 33000},
                                                                   {"deal_id": 102, "amount": 33000}]})])
        self.assertEqual(log[0]["result"], "done")
        self.assertEqual(log[0]["kind"], "oldest_sum")

    def test_dry_run_does_not_post_even_when_execute(self):
        api = _Api()
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api, dry_run=True)
        self.assertEqual((rc, api.posted, log), (0, [], []))

    def test_409_is_excluded_not_failed(self):
        api = _Api(post_error=freee_api.FreeeApiError("HTTP 409: 既に消込済み"))
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api)
        self.assertEqual(rc, 0)
        self.assertEqual(log[0]["result"], "excluded")

    def test_409_is_failure_when_txn_not_confirmed_processed(self):
        api = _Api(post_error=freee_api.FreeeApiError("HTTP 409: 既に消込済み"), after_status=1)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api)
        self.assertEqual(rc, 1)
        self.assertEqual(log[0]["result"], "mismatch")

    def test_409_but_planned_deal_still_open_is_failure(self):
        # 明細が別の取引で処理済みでも、予定した取引の残額が残っていれば食い違いとして知らせる
        api = _Api(post_error=freee_api.FreeeApiError("HTTP 409: 既に消込済み"), after_due=33000)
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api)
        self.assertEqual(rc, 1)
        self.assertEqual(log[0]["result"], "mismatch")

    def test_409_but_deal_paid_by_other_txn_is_failure(self):
        # 予定した取引の残額が0でも、この明細の口座・日付の決済が無ければ（別の入金で完済）食い違い
        api = _Api(post_error=freee_api.FreeeApiError("HTTP 409: 既に消込済み"),
                   payments=[{"from_walletable_id": 99, "date": "2026-09-01"}])
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api)
        self.assertEqual(rc, 1)
        self.assertEqual(log[0]["result"], "mismatch")

    def test_409_payment_with_missing_fields_is_failure(self):
        # 決済の口座・日付・金額が欠けていれば一致とみなさない
        api = _Api(post_error=freee_api.FreeeApiError("HTTP 409: 既に消込済み"), payments=[{}])
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api)
        self.assertEqual((rc, log[0]["result"]), (1, "mismatch"))

    def test_other_http_error_fails(self):
        api = _Api(post_error=freee_api.FreeeApiError("HTTP 400: 発生日は決済日以降に設定できません"))
        with tempfile.TemporaryDirectory() as d:
            rc, _, err = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api)
        self.assertEqual(rc, 1)
        self.assertIn("FAILURES:", err)

    def test_mismatch_after_reconcile_fails(self):
        api = _Api(after_due=33000)
        with tempfile.TemporaryDirectory() as d:
            rc, log, err = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api)
        self.assertEqual(rc, 1)
        self.assertEqual(log[0]["result"], "mismatch")
        self.assertIn("残額が0になっていない", err)

    def test_auto_post_false_company_is_untouched(self):
        api = _Api()
        with tempfile.TemporaryDirectory() as d:
            rc, log, _ = _run(d, {"enabled": True, "execute": True, "payee_map": MAP}, api, auto_post=False)
        self.assertEqual((rc, api.posted, log), (0, [], []))


class TestCmdReconcileUndo(unittest.TestCase):
    def test_posts_reset_and_logs(self):
        api = _Api()
        with tempfile.TemporaryDirectory() as d:
            args = argparse.Namespace(companies_json=_write_companies(d, {"enabled": True}), repo_root=d,
                                      company_key="テスト合同会社", txn_id=1)
            with mock.patch("freee_api.api_call", side_effect=api), \
                    mock.patch("freee_api.ensure_access_token", return_value="t"), \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = cmd_reconcile_undo(args)
            with open(os.path.join(d, "test", "work", "freee-reconcile-log.jsonl"), encoding="utf-8") as f:
                log = [json.loads(line) for line in f]
        self.assertEqual(rc, 0)
        self.assertEqual(api.posted, [("/api/1/wallet_txns/1/reset", {"company_id": 5})])
        self.assertEqual(log[0]["result"], "undone")


if __name__ == "__main__":
    unittest.main()
