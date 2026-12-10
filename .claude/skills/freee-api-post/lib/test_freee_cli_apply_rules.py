"""freee_cli.py の apply-rules（自動登録ルールの一括適用）のテスト。freee API はモックする。"""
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
from freee_cli import APPLY_RULES_BATCH, cmd_apply_rules  # noqa: E402


def _write_companies(d, auto_post=None):
    entry = {"name": "テスト合同会社", "company_id": 5, "instance": "test", "credentials_path": "creds.json"}
    if auto_post is not None:
        entry["auto_post"] = auto_post
    path = os.path.join(d, "companies.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"companies": [entry]}, f, ensure_ascii=False)
    return path


class _Api:
    """明細一覧を返し、POST を記録する。POST のあとは settle_after 回目の一覧から applied の明細を処理済みにする。"""

    def __init__(self, untreated_ids, applied=(), settle_after=1, settled_ids=()):
        self.untreated = list(untreated_ids)
        self.applied = set(applied)
        self.settled = list(settled_ids)
        self.settle_after = settle_after
        self.posted = []
        self.reads_after_post = 0

    def __call__(self, token, company_id, method, path, body=None, company_query=True):
        if method == "POST":
            assert company_query is False, "user_matchers/apply は company_id をクエリに付けると400になる"
            self.posted.append((path, body))
            return {}
        assert path.startswith("/api/1/wallet_txns?"), path
        if "offset=0" not in path:
            return {"wallet_txns": []}
        if self.posted:
            self.reads_after_post += 1
        done = self.posted and self.reads_after_post >= self.settle_after
        txns = [{"id": i, "status": 2 if (done and i in self.applied) else 1} for i in self.untreated]
        txns += [{"id": i, "status": 2} for i in self.settled]
        return {"wallet_txns": txns}


def _run(repo_root, api, execute=False, auto_post=None, wait=30, interval=10):
    args = argparse.Namespace(companies_json=_write_companies(repo_root, auto_post), repo_root=repo_root,
                              company_key="テスト合同会社", execute=execute, days=90, wait=wait, interval=interval)
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("freee_api.api_call", side_effect=api), \
            mock.patch("freee_api.ensure_access_token", return_value="t"), \
            mock.patch("time.sleep"), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cmd_apply_rules(args)
    log_path = os.path.join(repo_root, "test", "work", "freee-api-post.log")
    log = ""
    if os.path.exists(log_path):
        with open(log_path, encoding="utf-8") as f:
            log = f.read()
    return rc, out.getvalue(), err.getvalue(), log


class TestApplyRules(unittest.TestCase):
    def test_without_execute_lists_only(self):
        with tempfile.TemporaryDirectory() as d:
            api = _Api([1, 2], settled_ids=[3])
            rc, out, _, log = _run(d, api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.posted, [])
        self.assertIn("未処理の明細 2件", out)
        self.assertIn("--execute", out)
        self.assertEqual(log, "")

    def test_execute_posts_only_untreated_and_counts_after_reread(self):
        with tempfile.TemporaryDirectory() as d:
            api = _Api([1, 2, 3], applied=[1, 2], settled_ids=[9])
            rc, out, _, log = _run(d, api, execute=True)
        self.assertEqual(rc, 0)
        self.assertEqual(api.posted, [("/api/1/user_matchers/apply", {"company_id": 5, "wallet_txn_ids": [1, 2, 3]})])
        self.assertIn("処理済みに変わった2件・未処理のまま1件", out)
        self.assertIn("apply-rules 依頼", log)
        self.assertIn("処理済みに変わった2件", log)

    def test_waits_for_async_reflection(self):
        # 1回目の読み直しではまだ反映されていない。反映されるまで待ってから数える
        with tempfile.TemporaryDirectory() as d:
            api = _Api([1, 2], applied=[1, 2], settle_after=3)
            rc, out, _, _ = _run(d, api, execute=True, wait=60)
        self.assertEqual(rc, 0)
        self.assertIn("処理済みに変わった2件・未処理のまま0件", out)

    def test_nothing_reflected_reports_all_remaining_after_wait(self):
        with tempfile.TemporaryDirectory() as d:
            api = _Api([1, 2])
            rc, out, _, _ = _run(d, api, execute=True, wait=30, interval=10)
        self.assertEqual(rc, 0)
        self.assertIn("処理済みに変わった0件・未処理のまま2件", out)
        self.assertIn("30秒待って確認", out)

    def test_splits_into_batches_of_1000(self):
        ids = list(range(1, APPLY_RULES_BATCH + 6))
        with tempfile.TemporaryDirectory() as d:
            api = _Api(ids, applied=ids)
            _run(d, api, execute=True)
        self.assertEqual([len(b["wallet_txn_ids"]) for _, b in api.posted], [APPLY_RULES_BATCH, 5])

    def test_no_untreated_does_not_post(self):
        with tempfile.TemporaryDirectory() as d:
            api = _Api([], settled_ids=[1])
            rc, out, _, _ = _run(d, api, execute=True)
        self.assertEqual(rc, 0)
        self.assertEqual(api.posted, [])
        self.assertIn("未処理の明細 0件", out)

    def test_txn_missing_from_reread_is_not_counted_as_applied(self):
        # 読み直しで一覧から消えた明細は、反映を確かめられないので処理済みに数えない
        class _Vanish(_Api):
            def __call__(self, token, company_id, method, path, body=None, company_query=True):
                result = super().__call__(token, company_id, method, path, body, company_query)
                if self.posted and "wallet_txns" in result:
                    result["wallet_txns"] = [t for t in result["wallet_txns"] if t["id"] != 2]
                return result

        with tempfile.TemporaryDirectory() as d:
            api = _Vanish([1, 2], applied=[1])
            rc, out, _, _ = _run(d, api, execute=True)
        self.assertEqual(rc, 0)
        self.assertIn("処理済みに変わった1件・未処理のまま1件", out)

    def test_rejects_non_positive_interval(self):
        with tempfile.TemporaryDirectory() as d:
            api = _Api([1])
            rc, _, err, _ = _run(d, api, execute=True, interval=0)
        self.assertEqual(rc, 2)
        self.assertEqual(api.posted, [])
        self.assertIn("--interval", err)

    def test_logs_each_batch(self):
        ids = list(range(1, APPLY_RULES_BATCH + 6))
        with tempfile.TemporaryDirectory() as d:
            _, _, _, log = _run(d, _Api(ids, applied=ids), execute=True)
        self.assertIn(f"（{APPLY_RULES_BATCH}/{len(ids)}件目まで）", log)
        self.assertIn(f"（{len(ids)}/{len(ids)}件目まで）", log)

    def test_auto_post_false_refuses(self):
        with tempfile.TemporaryDirectory() as d:
            api = _Api([1])
            rc, _, err, _ = _run(d, api, execute=True, auto_post=False)
        self.assertEqual(rc, 1)
        self.assertEqual(api.posted, [])
        self.assertIn("auto_post: false", err)


if __name__ == "__main__":
    unittest.main()
