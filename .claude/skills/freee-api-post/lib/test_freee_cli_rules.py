"""freee_cli.py の rule-candidates・rule-create（自動登録ルールの学習）のテスト。freee API はモックする。"""
import argparse
import contextlib
import glob
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from freee_cli import cmd_rule_candidates  # noqa: E402

WALLET = 9


def _write_companies(d, auto_post=None):
    entry = {"name": "テスト合同会社", "company_id": 5, "instance": "test", "credentials_path": "creds.json"}
    if auto_post is not None:
        entry["auto_post"] = auto_post
    path = os.path.join(d, "companies.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"companies": [entry]}, f, ensure_ascii=False)
    hooks = os.path.join(d, ".claude", "hooks")
    os.makedirs(hooks, exist_ok=True)
    with open(os.path.join(hooks, "journal-risk-rules.json"), "w", encoding="utf-8") as f:
        json.dump({"always_deny_accounts": {}, "confirm_accounts": {"税務直結": ["接待交際費"]}}, f, ensure_ascii=False)
    return path


def _txn(tid, date, amount, desc, status=2):
    return {"id": tid, "date": date, "amount": amount, "description": desc, "entry_side": "expense",
            "walletable_id": WALLET, "status": status}


def _deal(did, date, amount, account=100):
    return {"id": did, "issue_date": date, "partner_id": None,
            "details": [{"account_item_id": account, "tax_code": 136, "item_id": None, "section_id": None}],
            "payments": [{"date": date, "from_walletable_id": WALLET, "amount": amount}]}


class Api:
    """GET を経路ごとに返し、書き込みを記録する。"""

    def __init__(self, txns, deals, rules=(), partners=()):
        self.txns, self.deals, self.rules = list(txns), list(deals), list(rules)
        self.partners = list(partners) or [{"id": 7, "name": "株式会社テスト"}]
        self.writes = []
        self.calls = 0

    def __call__(self, token, company_id, method, path, body=None, company_query=True):
        self.calls += 1
        if method != "GET":
            self.writes.append((method, path, body))
            if method == "POST":
                new = dict(body, id=900 + len(self.writes))
                self.rules.append(new)
                return {"user_matcher": new}
            rid = int(path.rsplit("/", 1)[1])
            for r in self.rules:
                if r["id"] == rid:
                    r.update(body)
            return {}
        first_page = "offset=0" in path or "offset=" not in path
        if path.startswith("/api/1/wallet_txns"):
            return {"wallet_txns": self.txns if first_page else []}
        if path.startswith("/api/1/deals"):
            return {"deals": self.deals if first_page else []}
        if path.startswith("/api/1/user_matchers"):
            import re
            m = re.search(r"offset=(\d+)", path)
            off = int(m.group(1)) if m else 0
            return {"data": [dict(r) for r in self.rules[off:off + 100]]}
        if path.startswith("/api/1/account_items"):
            return {"account_items": [{"id": 100, "name": "通信費"}, {"id": 101, "name": "雑費"}]}
        if path.startswith("/api/1/taxes/codes"):
            return {"taxes": [{"code": 136, "name_ja": "課対仕入10%"}]}
        if path.startswith("/api/1/partners"):
            return {"partners": self.partners if first_page else []}
        if path.startswith("/api/1/items"):
            return {"items": []}
        if path.startswith("/api/1/sections"):
            return {"sections": []}
        if path.startswith("/api/1/walletables"):
            return {"walletables": [{"id": WALLET, "name": "みずほ銀行"}]}
        raise AssertionError(path)


def default_api():
    return Api([_txn(1, "2026-09-01", 1100, "お名前．ｃｏｍ"), _txn(2, "2026-10-01", 1100, "お名前．ｃｏｍ"),
                _txn(3, "2026-10-02", 700, "ヤマダ電機 1"), _txn(4, "2026-10-09", 700, "ヤマダ電機 2")],
               [_deal(10, "2026-09-01", 1100), _deal(20, "2026-10-01", 1100),
                _deal(30, "2026-10-02", 700, 101), _deal(40, "2026-10-09", 700, 101)])


def run_candidates(d, api, weekly=False, dry_run=False, auto_post=None, today="2026-11-02"):
    args = argparse.Namespace(companies_json=_write_companies(d, auto_post), repo_root=d, company_key="テスト合同会社",
                              days=365, weekly=weekly, dry_run=dry_run, today=today)
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("freee_api.api_call", side_effect=api), \
            mock.patch("freee_api.ensure_access_token", return_value="t"), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cmd_rule_candidates(args)
    return rc, out.getvalue(), err.getvalue()


def saved(d):
    return sorted(glob.glob(os.path.join(d, "test", "work", "freee-rule-candidates-*.json")))


def state(d):
    path = os.path.join(d, "test", "work", "freee-monitor-state.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class RuleCandidatesTest(unittest.TestCase):
    def test_rule_candidates_writes_json_and_table(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run_candidates(d, default_api())
            self.assertEqual(rc, 0)
            self.assertIn("2026-11-02 の一覧", out)
            self.assertIn("| 1 | 出金 | みずほ銀行 | お名前．ｃｏｍ（完全一致） | 通信費／課対仕入10%", out)
            self.assertIn("| 2 | 出金 | みずほ銀行 | ヤマダ電機（前方一致） | 雑費／課対仕入10%", out)
            files = saved(d)
            self.assertEqual([os.path.basename(f) for f in files], ["freee-rule-candidates-2026-11-02.json"])
            with open(files[0], encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual([c["text"] for c in data["candidates"]], ["お名前．ｃｏｍ", "ヤマダ電機"])
            self.assertEqual(state(d), {})  # 週次でなければ状態は触らない

    def test_rule_candidates_refuses_auto_post_false(self):
        with tempfile.TemporaryDirectory() as d:
            api = default_api()
            rc, _, err = run_candidates(d, api, auto_post=False)
            self.assertEqual(rc, 1)
            self.assertEqual(api.calls, 0)
            self.assertIn("auto_post: false", err)

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run_candidates(d, default_api(), dry_run=True, weekly=True)
            self.assertEqual(rc, 0)
            self.assertIn("お名前", out)
            self.assertEqual((saved(d), state(d)), ([], {}))

    def test_weekly_records_and_skips_next_time(self):
        with tempfile.TemporaryDirectory() as d:
            run_candidates(d, default_api(), weekly=True)
            self.assertEqual(set(state(d)["rule_candidates"]), {"お名前．ｃｏｍ|expense|9", "ヤマダ電機|expense|9"})
            rc, out, _ = run_candidates(d, default_api(), weekly=True, today="2026-11-09")
            self.assertEqual((rc, out), (0, ""))

    def test_weekly_no_mark_leaves_candidates_unnotified_until_marked(self):
        from freee_cli import cmd_rule_candidates_mark
        with tempfile.TemporaryDirectory() as d:
            args = argparse.Namespace(companies_json=_write_companies(d), repo_root=d, company_key="テスト合同会社",
                                      days=365, weekly=True, dry_run=False, today="2026-11-02", no_mark=True)
            with mock.patch("freee_api.api_call", side_effect=default_api()),                     mock.patch("freee_api.ensure_access_token", return_value="t"), contextlib.redirect_stdout(io.StringIO()):
                cmd_rule_candidates(args)
            self.assertEqual(state(d), {})  # 書けたと分かるまでは覚えない
            margs = argparse.Namespace(companies_json=args.companies_json, repo_root=d, company_key="テスト合同会社",
                                       candidates_json=saved(d)[0])
            self.assertEqual(cmd_rule_candidates_mark(margs), 0)
            self.assertEqual(set(state(d)["rule_candidates"]), {"お名前．ｃｏｍ|expense|9", "ヤマダ電機|expense|9"})

    def test_weekly_zero_prints_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run_candidates(d, Api([], []), weekly=True)
            self.assertEqual((rc, out, saved(d)), (0, "", []))


def make_candidates_file(d, extra=()):
    """2件（お名前・ヤマダ電機）＋ extra の候補ファイルを作ってパスを返す。"""
    run_candidates(d, default_api())
    path = saved(d)[0]
    if extra:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        data["candidates"].extend(extra)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    return path


def run_create(d, api, path, only=None, exclude=None, all_=False, execute=False, auto_post=None):
    from freee_cli import cmd_rule_create
    args = argparse.Namespace(companies_json=_write_companies(d, auto_post), repo_root=d, company_key="テスト合同会社",
                              candidates_json=path, only=only, exclude=exclude, all=all_, execute=execute, days=90)
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("freee_api.api_call", side_effect=api), \
            mock.patch("freee_api.ensure_access_token", return_value="t"), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cmd_rule_create(args)
    return rc, out.getvalue(), err.getvalue()


def rules_md(d):
    path = os.path.join(d, "test", "context", "company", "accounting-rules.md")
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()


class RuleCreateTest(unittest.TestCase):
    def test_create_dry_run_no_post(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            api = default_api()
            rc, out, _ = run_create(d, api, path, all_=True)
            self.assertEqual(rc, 0)
            self.assertEqual(api.writes, [])
            self.assertIn("1. 新規 出金 みずほ銀行 「お名前．ｃｏｍ」（完全一致） → 通信費／課対仕入10%", out)
            self.assertIn("--execute", out)
            self.assertEqual(rules_md(d), "")

    def test_create_posts_selected_only(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            api = default_api()
            rc, _, _ = run_create(d, api, path, exclude="2", execute=True)
            self.assertEqual(rc, 0)
            self.assertEqual(len(api.writes), 1)
            method, url, body = api.writes[0]
            self.assertEqual((method, url), ("POST", "/api/1/user_matchers"))
            self.assertEqual(body, {"act": 1, "active": True, "condition": 3, "description": "お名前．ｃｏｍ",
                                    "entry_side_str": "expense", "priority": 0, "walletable": "みずほ銀行",
                                    "account_item_name": "通信費", "tax_name": "課対仕入10%",
                                    "qualified_invoice_setting": "qualified"})

    def test_create_promote_uses_put(self):
        with tempfile.TemporaryDirectory() as d:
            guess = {"id": 55, "description": "ヤマダ", "act": 0, "condition": 0, "account_item_name": "雑費",
                     "tax_name": "課対仕入10%", "entry_side_str": "expense", "walletable": "みずほ銀行",
                     "active": True, "priority": 0, "user_name": "高橋", "partner_name": None}
            api = default_api()
            api.rules.append(guess)
            run_candidates(d, api)
            path = saved(d)[0]
            rc, _, _ = run_create(d, api, path, only="2", execute=True)
            self.assertEqual(rc, 0)
            method, url, body = api.writes[0]
            self.assertEqual((method, url, body["act"], body["description"]), ("PUT", "/api/1/user_matchers/55", 1, "ヤマダ"))
            self.assertNotIn("user_name", body)

    def test_create_skips_rule_added_since_candidates(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            api = default_api()
            api.rules.append({"id": 77, "description": "お名前", "act": 1, "condition": 0, "entry_side_str": "expense",
                              "walletable": "みずほ銀行", "account_item_name": "通信費", "tax_name": "課対仕入10%"})
            rc, out, _ = run_create(d, api, path, only="1", execute=True)
            self.assertEqual(api.writes, [])
            self.assertIn("既にルールがあるので作りません", out)

    def test_create_skips_unknown_partner(self):
        with tempfile.TemporaryDirectory() as d:
            extra = {"key": "x|expense|9", "kind": "new", "rule_id": None, "entry_side": "expense",
                     "walletable_name": "みずほ銀行", "condition": 3, "text": "ナゾ商事", "account_item_name": "通信費",
                     "tax_name": "課対仕入10%", "partner_name": "存在しない株式会社", "item_name": None,
                     "section_name": None, "count": 2, "last_date": "2026-10-01", "earlier_other": 0,
                     "earlier_last_month": None}
            path = make_candidates_file(d, [extra])
            api = default_api()
            rc, out, _ = run_create(d, api, path, only="3", execute=True)
            self.assertEqual(api.writes, [])
            self.assertIn("取引先「存在しない株式会社」が freee に無いので作りません", out)

    def test_create_appends_accounting_rules(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            rc, _, _ = run_create(d, default_api(), path, only="1", execute=True)
            md = rules_md(d)
            self.assertIn("## freee 自動登録ルール（過去データから学習して作成）", md)
            self.assertIn("| お名前．ｃｏｍ（完全一致） | みずほ銀行 | 通信費 | 課対仕入10% |  | ", md)

    def test_create_marks_state_created_and_excluded(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            run_create(d, default_api(), path, exclude="2", execute=True)
            rc = state(d)["rule_candidates"]
            self.assertEqual(rc["お名前．ｃｏｍ|expense|9"]["status"], "created")
            self.assertEqual(rc["ヤマダ電機|expense|9"]["status"], "excluded")

    def test_create_refuses_auto_post_false(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            api = default_api()
            rc, _, err = run_create(d, api, path, all_=True, execute=True, auto_post=False)
            self.assertEqual((rc, api.calls), (1, 0))

    def test_create_requires_one_selection(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            rc, _, err = run_create(d, default_api(), path)
            self.assertEqual(rc, 2)


class ReviewFixCliTest(unittest.TestCase):
    """2026-11-01 の最終レビュー（I2・I3・I4・M1）の再現。"""

    def test_weekly_file_separate_from_manual(self):
        with tempfile.TemporaryDirectory() as d:
            rc, out, _ = run_candidates(d, default_api(), weekly=True)
            self.assertIn("freee-rule-candidates-2026-11-02-weekly.json", out)
            run_candidates(d, default_api())
            names = [os.path.basename(f) for f in saved(d)]
            self.assertEqual(names, ["freee-rule-candidates-2026-11-02-weekly.json",
                                     "freee-rule-candidates-2026-11-02.json"])

    def test_create_records_progress_on_api_error(self):
        import freee_api
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            api = default_api()
            original = api.__call__

            def flaky(token, company_id, method, path_, body=None, company_query=True):
                if method == "POST" and api.writes:
                    raise freee_api.FreeeApiError("HTTP 500 boom")
                return original(token, company_id, method, path_, body, company_query)
            rc, out, _ = run_create(d, flaky, path, all_=True, execute=True)
            self.assertEqual(rc, 1)
            self.assertIn("お名前．ｃｏｍ（完全一致）", rules_md(d))
            st = state(d)["rule_candidates"]
            self.assertEqual(st["お名前．ｃｏｍ|expense|9"]["status"], "created")
            self.assertNotEqual(st.get("ヤマダ電機|expense|9", {}).get("status"), "created")
            self.assertIn("HTTP 500", out)

    def test_rules_paginated(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            api = default_api()
            api.rules = [{"id": i, "description": f"ダミー{i}", "act": 1, "condition": 3, "entry_side_str": "expense",
                          "walletable": "みずほ銀行"} for i in range(1, 121)]
            api.rules.append({"id": 500, "description": "お名前", "act": 1, "condition": 0,
                              "entry_side_str": "expense", "walletable": "みずほ銀行"})
            rc, out, _ = run_create(d, api, path, only="1", execute=True)
            self.assertEqual(api.writes, [])
            self.assertIn("既にルールがあるので作りません", out)

    def test_create_rejects_unknown_number(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            api = default_api()
            rc, _, err = run_create(d, api, path, only="9", execute=True)
            self.assertEqual((rc, api.writes), (2, []))
            self.assertIn("9", err)

    def test_create_rejects_unknown_except_number(self):
        with tempfile.TemporaryDirectory() as d:
            path = make_candidates_file(d)
            api = default_api()
            rc, _, err = run_create(d, api, path, exclude="7", execute=True)
            self.assertEqual((rc, api.writes), (2, []))


if __name__ == "__main__":
    unittest.main()
