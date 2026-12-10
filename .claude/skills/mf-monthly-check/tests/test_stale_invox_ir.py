import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import mf_monthly_check as C


def _j(num, date, memo, sub="総合振込", partner="FP"):
    return {"id": num, "transaction_date": date, "memo": memo, "branches": [{
        "debitor": {"account_name": "支払手数料", "value": 100},
        "creditor": {"account_name": "未払金", "sub_account_name": sub, "trade_partner_name": partner, "value": 100}}]}


def _stale(journals):
    return C.check_stale_subaccounts(journals, "2026-07", lookback_months=3)


def _three():
    return [_j(1, "2026-05-31", "invox:IR01"), _j(2, "2026-06-30", "invox:IR02"), _j(3, "2026-07-31", "invox:IR03")]


def test_paid_by_invox_is_downgraded_with_note():
    js = _three()
    inv = {i: {"state": "paid", "plan_date": "2026/05/29"} for i in ("IR01", "IR02", "IR03")}
    f = C.annotate_stale_with_invox(_stale(js), js, "2026-07", inv, lookback_months=3)
    assert f and f[0]["severity"] == "C" and "支払済み" in f[0]["invox_note"]


def test_unpaid_or_missing_ir_keeps_severity():
    js = _three()
    inv = {"IR01": {"state": "paid"}, "IR02": {"state": "unpaid"}, "IR03": {"state": "paid"}}
    f = C.annotate_stale_with_invox(_stale(js), js, "2026-07", inv, lookback_months=3)
    assert f[0]["severity"] == "B" and "確かめられない" in f[0]["invox_note"]
    js[1]["memo"] = ""
    f = C.annotate_stale_with_invox(_stale(js), js, "2026-07", inv, lookback_months=3)
    assert f[0]["severity"] == "B" and "invox_note" not in f[0]


def test_no_invox_data_is_noop():
    js = _three()
    f = C.annotate_stale_with_invox(_stale(js), js, "2026-07", {}, lookback_months=3)
    assert f[0]["severity"] == "B" and "invox_note" not in f[0]
