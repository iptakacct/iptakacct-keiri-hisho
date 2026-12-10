"""証憑の添付（freee_receipts・freee_cli の attach-receipt／監視の自動添付）のテスト。freee API と claude -p は偽物。"""
import argparse
import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import freee_cli  # noqa: E402
import freee_receipts as fr  # noqa: E402

COMPANY_ID = 5


def _deal(deal_id, issue_date, amount, receipts=None, **kw):
    return {"id": deal_id, "company_id": COMPANY_ID, "issue_date": issue_date, "type": "expense",
            "amount": amount, "partner_id": 77, "due_date": None, "ref_number": "",
            "details": [{"id": deal_id * 10, "account_item_id": 501, "tax_code": 136, "amount": amount,
                         "vat": amount // 11, "description": "", "item_id": None, "section_id": None,
                         "tag_ids": [], "entry_side": "debit", "account_item_code": "x"}],
            "payments": [{"id": deal_id * 100, "amount": amount, "date": issue_date,
                          "from_walletable_type": "credit_card", "from_walletable_id": 2285938}],
            "receipts": [{"id": i} for i in (receipts or [])], **kw}


def _receipt(rid, date=None, amount=None, origin="public_api"):
    meta = {}
    if date:
        meta = {"issue_date": date, "amount": amount, "partner_name": ""}
    return {"id": rid, "status": "confirmed", "origin": origin, "mime_type": "image/jpeg",
            "receipt_metadatum": meta}


class TestBuildAttachBody(unittest.TestCase):
    def test_既存の証憑を残して足し_明細行はidのまま送る(self):
        body = fr.build_attach_body(_deal(1, "2026-08-08", 1350, receipts=[9]), COMPANY_ID, 8000)
        self.assertEqual(body["receipt_ids"], [9, 8000])
        self.assertEqual(body["details"][0]["id"], 10)
        self.assertEqual(body["details"][0]["tax_code"], 136)
        self.assertEqual(body["details"][0]["vat"], 122)
        self.assertNotIn("entry_side", body["details"][0])  # PUT の定義に無い項目は送らない
        self.assertNotIn("payments", body)
        self.assertEqual((body["issue_date"], body["type"], body["partner_id"]), ("2026-08-08", "expense", 77))
        self.assertNotIn("due_date", body)  # 空の項目は送らない
        self.assertEqual(body["company_id"], COMPANY_ID)

    def test_同じ証憑は二重に入れない(self):
        body = fr.build_attach_body(_deal(1, "2026-08-08", 1350, receipts=[5]), COMPANY_ID, 5)
        self.assertEqual(body["receipt_ids"], [5])

    def test_更新のある取引には付けない(self):
        with self.assertRaises(fr.AttachError):
            fr.build_attach_body(_deal(1, "2026-08-08", 1350, renews=[{"id": 3}]), COMPANY_ID, 5)

    def test_明細行にidが無ければ止める(self):
        d = _deal(1, "2026-08-08", 1350)
        del d["details"][0]["id"]
        with self.assertRaises(fr.AttachError):
            fr.build_attach_body(d, COMPANY_ID, 5)


class TestCheckAfterAttach(unittest.TestCase):
    def test_付いて他が同じなら問題なし(self):
        before = _deal(1, "2026-08-08", 1350, receipts=[9])
        after = _deal(1, "2026-08-08", 1350, receipts=[9, 5])
        self.assertEqual(fr.check_after_attach(before, after, 5), [])

    def test_前の証憑が外れた_税区分が変わった_決済が変わったを拾う(self):
        before = _deal(1, "2026-08-08", 1350, receipts=[9])
        after = _deal(1, "2026-08-08", 1350, receipts=[5])
        after["details"][0]["tax_code"] = 189
        after["payments"] = []
        problems = fr.check_after_attach(before, after, 5)
        self.assertEqual(len(problems), 3)


class TestPlanAutoAttach(unittest.TestCase):
    def test_同じ日付金額の取引が1件だけなら付ける(self):
        plans = fr.plan_auto_attach([_receipt(1, "2026-08-08", 1350)], [_deal(100, "2026-08-08", 1350),
                                                                       _deal(101, "2026-08-09", 1350)])
        self.assertEqual([(p["receipt"]["id"], p["deal"]["id"]) for p in plans], [(1, 100)])

    def test_複数あれば付けない(self):
        deals = [_deal(100, "2026-08-08", 1350), _deal(101, "2026-08-08", 1350)]
        self.assertEqual(fr.plan_auto_attach([_receipt(1, "2026-08-08", 1350)], deals), [])

    def test_片方に証憑が付いていても複数なら付けない(self):
        deals = [_deal(100, "2026-08-08", 1350), _deal(101, "2026-08-08", 1350, receipts=[7])]
        self.assertEqual(fr.plan_auto_attach([_receipt(1, "2026-08-08", 1350)], deals), [])

    def test_0件なら付けない(self):
        self.assertEqual(fr.plan_auto_attach([_receipt(1, "2026-08-08", 1350)],
                                             [_deal(100, "2026-08-07", 1350)]), [])

    def test_既に証憑のある取引には付けない(self):
        self.assertEqual(fr.plan_auto_attach([_receipt(1, "2026-08-08", 1350)],
                                             [_deal(100, "2026-08-08", 1350, receipts=[7])]), [])

    def test_日付金額が空なら付けない(self):
        self.assertEqual(fr.plan_auto_attach([_receipt(1)], [_deal(100, "2026-08-08", 1350)]), [])

    def test_2枚が同じ取引に当たればどちらも付けない(self):
        receipts = [_receipt(1, "2026-08-08", 1350), _receipt(2, "2026-08-08", 1350)]
        self.assertEqual(fr.plan_auto_attach(receipts, [_deal(100, "2026-08-08", 1350)]), [])

    def test_画像から読んだ値で照合する(self):
        reads = {"1": {"date": "2026-08-08", "amount": 1350, "shop": "恵那峡SA"}, "2": {"unreadable": True}}
        enriched = fr.enrich_with_reads([_receipt(1), _receipt(2)], reads)
        self.assertEqual(enriched[0]["meta_source"], "image")
        plans = fr.plan_auto_attach(enriched, [_deal(100, "2026-08-08", 1350)])
        self.assertEqual([p["receipt"]["id"] for p in plans], [1])


class TestParseReadResult(unittest.TestCase):
    def test_読めた(self):
        self.assertEqual(fr.parse_read_result('{"readable": true, "date": "2026-08-07", "amount": 7467, "shop": "S"}'),
                         {"date": "2026-08-07", "amount": 7467, "shop": "S"})

    def test_読めない_形が違うものはNone(self):
        for text in ('{"readable": false}', "読めません", '{"readable": true, "date": "8/7", "amount": 7467}',
                     '{"readable": true, "date": "2026-08-07", "amount": "7,467"}',
                     '{"readable": true, "date": "2026-08-07", "amount": 0}',
                     '{"date": "2026-08-07", "amount": 7467}'):
            self.assertIsNone(fr.parse_read_result(text), text)


class _Runner:
    def __init__(self, result_text=None, returncode=0, is_error=False):
        self.calls = []
        self.result_text, self.returncode, self.is_error = result_text, returncode, is_error

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        lines = [json.dumps({"type": "system"}),
                 json.dumps({"type": "result", "is_error": self.is_error, "result": self.result_text})]
        return mock.Mock(returncode=self.returncode, stdout="\n".join(lines), stderr="")


class TestReadReceiptImage(unittest.TestCase):
    def test_ツールなしで空の一時ディレクトリから起動し_読めた値を返す(self):
        runner = _Runner('{"readable": true, "date": "2026-08-16", "amount": 7342, "shop": "Enejet"}')
        got = fr.read_receipt_image(b"\xff\xd8jpeg", "image/jpeg", claude_bin="claude", runner=runner)
        self.assertEqual(got["amount"], 7342)
        cmd, kw = runner.calls[0]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        self.assertIn("freee-receipt-", kw["cwd"])
        msg = json.loads(kw["input"])
        self.assertEqual(msg["message"]["content"][0]["type"], "image")

    def test_読めなければNone(self):
        self.assertIsNone(fr.read_receipt_image(b"x", "image/jpeg", claude_bin="c",
                                                runner=_Runner('{"readable": false}')))

    def test_claudeが失敗したらReadError(self):
        with self.assertRaises(fr.ReadError):
            fr.read_receipt_image(b"x", "image/jpeg", claude_bin="c", runner=_Runner(returncode=1))
        with self.assertRaises(fr.ReadError):
            fr.read_receipt_image(b"x", "image/jpeg", claude_bin="c", runner=_Runner("x", is_error=True))

    def test_対応しない形式は読まない(self):
        runner = _Runner("{}")
        self.assertIsNone(fr.read_receipt_image(b"x", "application/zip", claude_bin="c", runner=runner))
        self.assertEqual(runner.calls, [])

    def test_PDFはdocumentで渡す(self):
        self.assertEqual(fr.build_content_block(b"%PDF", "application/pdf")["type"], "document")


class _Api:
    """取引・証憑の GET と PUT の偽物。PUT した本文で取引を書き換え、読み直しに返す。"""

    def __init__(self, deals, receipts, wallet_txns=None, put_breaks=None):
        self.deals = {d["id"]: copy.deepcopy(d) for d in deals}
        self.receipts = {r["id"]: r for r in receipts}
        self.wallet_txns = wallet_txns or []
        self.puts = []
        self.put_breaks = put_breaks

    def __call__(self, token, company_id, method, path, json_body=None, company_query=True):
        base = path.split("?")[0]
        if method == "PUT":
            deal_id = int(base.rsplit("/", 1)[1])
            self.puts.append((deal_id, json_body))
            d = self.deals[deal_id]
            d["receipts"] = [{"id": i} for i in json_body["receipt_ids"]]
            if self.put_breaks:
                self.put_breaks(d)
            return {"deal": d}
        if base == "/api/1/deals":
            return {"deals": list(self.deals.values()) if "offset=0" in path else []}
        if base == "/api/1/receipts":
            return {"receipts": list(self.receipts.values()) if "offset=0" in path else []}
        if base == "/api/1/wallet_txns":
            return {"wallet_txns": self.wallet_txns if "offset=0" in path else []}
        if base == "/api/1/walletables":
            return {"walletables": []}
        if base.startswith("/api/1/deals/"):
            d = self.deals.get(int(base.rsplit("/", 1)[1]))
            return {"deal": copy.deepcopy(d)} if d else {}
        if base.startswith("/api/1/receipts/"):
            return {"receipt": self.receipts.get(int(base.rsplit("/", 1)[1]))}
        raise AssertionError(path)


class TestAttachReceipt(unittest.TestCase):
    def test_付けて読み直しで確かめる(self):
        api = _Api([_deal(100, "2026-08-08", 1350, receipts=[9])], [_receipt(5)])
        with mock.patch("freee_api.api_call", side_effect=api):
            r = freee_cli.attach_receipt("t", COMPANY_ID, 5, 100, execute=True)
        self.assertEqual(r["status"], "attached")
        self.assertEqual(api.puts[0][1]["receipt_ids"], [9, 5])

    def test_試し実行は書き込まない(self):
        api = _Api([_deal(100, "2026-08-08", 1350)], [_receipt(5)])
        with mock.patch("freee_api.api_call", side_effect=api):
            r = freee_cli.attach_receipt("t", COMPANY_ID, 5, 100, execute=False)
        self.assertEqual((r["status"], api.puts), ("planned", []))

    def test_自動では証憑のある取引に付けない(self):
        api = _Api([_deal(100, "2026-08-08", 1350, receipts=[9])], [_receipt(5)])
        with mock.patch("freee_api.api_call", side_effect=api):
            r = freee_cli.attach_receipt("t", COMPANY_ID, 5, 100, execute=True, require_no_receipts=True)
        self.assertEqual((r["status"], api.puts), ("excluded", []))

    def test_照合のあとに日付金額が変わった取引には付けない(self):
        api = _Api([_deal(100, "2026-08-09", 1350)], [_receipt(5)])
        with mock.patch("freee_api.api_call", side_effect=api):
            r = freee_cli.attach_receipt("t", COMPANY_ID, 5, 100, execute=True, require_no_receipts=True,
                                         expect=("2026-08-08", 1350))
        self.assertEqual((r["status"], api.puts), ("excluded", []))

    def test_照合のあとに証憑の日付金額が直されたら付けない(self):
        api = _Api([_deal(100, "2026-08-08", 1350)], [_receipt(5, "2026-08-08", 1500)])
        with mock.patch("freee_api.api_call", side_effect=api):
            r = freee_cli.attach_receipt("t", COMPANY_ID, 5, 100, execute=True, require_no_receipts=True,
                                         expect=("2026-08-08", 1350))
        self.assertEqual((r["status"], api.puts), ("excluded", []))

    def test_読み直しで食い違えば止める(self):
        def breaks(d):
            d["details"][0]["tax_code"] = 189
        api = _Api([_deal(100, "2026-08-08", 1350)], [_receipt(5)], put_breaks=breaks)
        with mock.patch("freee_api.api_call", side_effect=api), self.assertRaises(fr.AttachError):
            freee_cli.attach_receipt("t", COMPANY_ID, 5, 100, execute=True)

    def test_CLIはauto_postがfalseの会社を断る(self):
        with tempfile.TemporaryDirectory() as root:
            cj = _companies(root, auto_post=False)
            args = argparse.Namespace(companies_json=cj, repo_root=root, company_key="テスト合同会社",
                                      receipt_id=5, deal_id=100, execute=True)
            with mock.patch("freee_api.api_call") as call, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(freee_cli.cmd_attach_receipt(args), 1)
            call.assert_not_called()


def _companies(root, auto_post=None, monitor=None):
    entry = {"name": "テスト合同会社", "company_id": COMPANY_ID, "instance": "test", "credentials_path": "c.json"}
    if auto_post is not None:
        entry["auto_post"] = auto_post
    if monitor is not None:
        entry["monitor"] = monitor
    path = os.path.join(root, "companies.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"companies": [entry]}, f, ensure_ascii=False)
    return path


# 実際の事業所の調査で確実とした4組と、決まらなかったもの
SAMPLE_DEALS = [_deal(9001, "2026-08-08", 1350), _deal(9002, "2026-08-07", 7467),
                _deal(9003, "2026-08-16", 7342), _deal(9004, "2026-10-11", 7170),
                _deal(9005, "2026-08-04", 972, receipts=[1])]
SAMPLE_READS = {8000: ("2026-08-08", 1350), 8006: ("2026-08-07", 7467),
                8007: ("2026-08-16", 7342), 8008: ("2026-10-11", 7170),
                8009: ("2026-08-08", 1435), 8010: ("2026-08-04", 972),
                8011: None}  # 期間の駐車料金は読めない扱い
EXPECTED = {(8000, 9001), (8006, 9002), (8007, 9003), (8008, 9004)}


class TestMonitorAutoAttach(unittest.TestCase):
    def _run(self, dry_run=False, monitor=None, reader_error=False):
        api = _Api(SAMPLE_DEALS, [_receipt(rid) for rid in SAMPLE_READS])
        read_calls = []

        def download(token, company_id, path):
            return str(int(path.split("/")[4])).encode(), "image/jpeg"

        def reader(data, mime):
            read_calls.append(int(data))
            if reader_error:
                raise fr.ReadError("落ちた")
            got = SAMPLE_READS[int(data)]
            return {"date": got[0], "amount": got[1], "shop": ""} if got else None

        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as root:
            args = argparse.Namespace(companies_json=_companies(root, monitor={"auto_attach": True} if monitor is None else monitor), repo_root=root,
                                      dry_run=dry_run, days=90, min_days=3, stall_days=30, deal_days=365,
                                      read_limit=10)
            with mock.patch("freee_api.ensure_access_token", return_value="t"), \
                    mock.patch("freee_api.api_call", side_effect=api), \
                    mock.patch("freee_api.api_download", side_effect=download), \
                    mock.patch("freee_receipts.read_receipt_image", side_effect=reader), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = freee_cli.cmd_monitor(args)
            state_path = os.path.join(root, "test", "work", "freee-monitor-state.json")
            state = None
            if os.path.exists(state_path):
                with open(state_path, encoding="utf-8") as f:
                    state = json.load(f)
        line = json.loads(out.getvalue().strip().splitlines()[-1])
        return rc, api, line, err.getvalue(), state, read_calls

    def test_確実な4組だけ自動で添付し_報告から外す(self):
        rc, api, line, _, state, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual({(body["receipt_ids"][-1], did) for did, body in api.puts}, EXPECTED)
        self.assertEqual(line["auto_attached"], 4)
        self.assertIn("未添付", line["text"])  # 付けなかった証憑は、通常どおり報告に残る
        self.assertTrue(state["receipt_reads"]["8011"]["unreadable"])

    def test_試し実行は書き込まず同じ4組を予定に出す(self):
        rc, api, line, err, state, _ = self._run(dry_run=True)
        self.assertEqual((api.puts, line["auto_attached"], state), ([], 0, None))
        for rid, did in EXPECTED:
            self.assertIn(f"証憑{rid}", err)
            self.assertIn(f"取引{did}", err)

    def test_画像が読めないときは何もしない(self):
        rc, api, line, err, state, _ = self._run(reader_error=True)
        self.assertEqual((rc, api.puts, line["auto_attached"]), (0, [], 0))
        self.assertEqual(state["receipt_reads"], {})  # 覚えず、次の回にやり直す

    def test_一度読んだ証憑は読み直さない(self):
        api = _Api(SAMPLE_DEALS, [_receipt(rid) for rid in SAMPLE_READS])
        with tempfile.TemporaryDirectory() as root:
            state_dir = os.path.join(root, "test", "work")
            os.makedirs(state_dir)
            reads = {str(k): ({"date": v[0], "amount": v[1]} if v else {"unreadable": True})
                     for k, v in SAMPLE_READS.items()}
            with open(os.path.join(state_dir, "freee-monitor-state.json"), "w", encoding="utf-8") as f:
                json.dump({"receipt_reads": reads}, f)
            args = argparse.Namespace(companies_json=_companies(root, monitor={"auto_attach": True}), repo_root=root, dry_run=False, days=90,
                                      min_days=3, stall_days=30, deal_days=365, read_limit=10)
            with mock.patch("freee_api.ensure_access_token", return_value="t"), \
                    mock.patch("freee_api.api_call", side_effect=api), \
                    mock.patch("freee_api.api_download") as dl, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                freee_cli.cmd_monitor(args)
        dl.assert_not_called()
        self.assertEqual(len(api.puts), 4)

    def test_auto_attachをfalseにした会社では付けない(self):
        rc, api, line, _, _, read_calls = self._run(monitor={"auto_attach": False})
        self.assertEqual((api.puts, read_calls, line["auto_attached"]), ([], [], 0))

    def test_auto_attachを指定しない会社では付けない(self):
        rc, api, line, _, _, read_calls = self._run(monitor={})
        self.assertEqual((api.puts, read_calls, line["auto_attached"]), ([], [], 0))


if __name__ == "__main__":
    unittest.main()
