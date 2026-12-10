"""invoxの請求書の二重取り込み（同じ請求書の再アップロード）を見つける。

判定は `.claude/rules/data-import.md`「重複と報告する前に見る項目」に合わせる。取引先・金額だけでは重複と言わない：
- 同じ仕入先・部門・金額の2件で、後の1件（取込日が遅い方）が「先の1件の支払予定日より後に取り込まれた」のに、
  支払予定日が先の1件と同じなら強い印（支払予定日が違うだけの遅れた月次請求は出さない）。取込日が支払予定日より前なら正規の複数枚の可能性が高く出さない
- 請求書番号が両方にあって違えば別の請求書。同じなら（請求日・金額・仕入先・部門も同じで）同じ請求書
- 過去3か月に、同じ仕入先・部門・金額で「取込日が支払予定日より前の複数枚」が正規にあれば、その会社の運用として出さない
- 同じ請求書番号で、片方だけ請求日が無い組（請求書とカード払いの領収書）が毎月来る相手は、前例があれば出さない

invoices は {invoice_id: {supplier_name, department_name, amt_invoice, invoice_date, payment_plan_date,
create_datetime または create_date, invoice_no, status, url}}（承認スキャンのキャッシュの形）。
このモジュールは判定と文面づくりだけを行う（通知・記録の仕組みは各インスタンスで組む）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
KIND = "invox-duplicate"
HISTORY_MONTHS = 3
DISMISSED_PATH = os.path.join(REPO_ROOT, ".claude", "skills", "invox-api", "work", "invox-dup-dismissed.json")
RECENT_DAYS = 60  # 後の1件がこれより前に取り込まれたものは出さない（済んだ過去の組を今さら出さない）


def _norm(s) -> str:
    return re.sub(r"[\s　]+", "", str(s or ""))


def _date(s):
    m = re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(s or ""))
    return dt.date(int(m[1]), int(m[2]), int(m[3])) if m else None


def _created(r):
    return _date(r.get("create_datetime") or r.get("create_date"))


def _month_index(d: dt.date) -> int:
    return d.year * 12 + d.month


def _group_key(r: dict) -> tuple:
    # プロジェクトが違えば、正規の複数枚請求として別に扱う
    return (_norm(r.get("supplier_name")), _norm(r.get("department_name")),
            _norm(r.get("project_code") or r.get("project_name")), r.get("amt_invoice"))


def _numbers_differ(a: dict, b: dict) -> bool:
    return bool(a.get("invoice_no") and b.get("invoice_no") and _norm(a["invoice_no"]) != _norm(b["invoice_no"]))


def _imported_before_due(early: dict, late: dict) -> bool:
    """後の1件が、先の1件の支払予定日までに取り込まれている（正規の複数枚の形）。"""
    due, c = _date(early.get("payment_plan_date")), _created(late)
    return bool(due and c and c <= due)


def _invoice_and_receipt(a: dict, b: dict) -> bool:
    """同じ請求書番号で、片方だけ請求日が無い組（請求書と、カード払いの領収書）。"""
    na, nb = _norm(a.get("invoice_no")), _norm(b.get("invoice_no"))
    return bool(na and na == nb and bool(_norm(a.get("invoice_date"))) != bool(_norm(b.get("invoice_date"))))


def _regular_history(group: list, month_idx: int, receipt_pair: bool = False) -> bool:
    """過去 HISTORY_MONTHS か月に、取込日が支払予定日より前の複数枚がある（その会社の正しい運用）。
    receipt_pair（今回の組が請求書と領収書の形）のときだけ、過去の請求書と領収書の組も前例に数える。"""
    for i, early in enumerate(group):
        due = _date(early.get("payment_plan_date"))
        if not due or not (month_idx - HISTORY_MONTHS <= _month_index(due) < month_idx):
            continue
        for late in group[i + 1:]:
            if _imported_before_due(early, late) or (receipt_pair and _invoice_and_receipt(early, late)):
                return True
    return False


def find_suspected_duplicates(invoices, today: dt.date | None = None, recent_days: int = RECENT_DAYS) -> list[dict]:
    """[{"later": 後の請求書, "earlier": 先の請求書, "reason": 判定理由}]。後の1件ごとに先の1件を1つだけ組にする。
    後の1件の取込日が today から recent_days より前のものは出さない（支払まで済んだ昔の組は今さら扱わない）。"""
    since = (today or dt.date.today()) - dt.timedelta(days=recent_days)
    recs = list((invoices or {}).values()) if isinstance(invoices, dict) else list(invoices or [])
    groups: dict = {}
    for r in recs:
        if r.get("invoice_id") and r.get("amt_invoice") and r.get("supplier_name") and _created(r):
            groups.setdefault(_group_key(r), []).append(r)
    out = []
    for group in groups.values():
        group.sort(key=lambda r: (str(r.get("create_datetime") or r.get("create_date") or ""), r["invoice_id"]))
        for i, late in enumerate(group):
            if _created(late) < since:
                continue
            for early in reversed(group[:i]):
                if _numbers_differ(early, late):
                    continue
                same_no = bool(early.get("invoice_no") and _norm(early["invoice_no"]) == _norm(late.get("invoice_no")))
                due_e, due_l, c_l = (_date(early.get("payment_plan_date")), _date(late.get("payment_plan_date")),
                                     _created(late))
                reason = None
                if same_no and early.get("invoice_date") == late.get("invoice_date"):
                    reason = "請求書番号・請求日・金額が一致"
                elif due_e and c_l and c_l > due_e and due_l and due_l == due_e:
                    reason = "先の1件の支払予定日より後に取り込まれたのに、支払予定日が先の1件と同じ"
                if not reason:
                    continue
                if _regular_history(group, _month_index(due_e) if due_e else _month_index(c_l),
                                    receipt_pair=_invoice_and_receipt(early, late)):
                    break
                out.append({"later": late, "earlier": early, "reason": reason})
                break
    return out


def _fmt_date(s) -> str:
    d = _date(s)
    return f"{d.month}/{d.day}" if d else "不明"


def _line(label: str, r: dict, mf_number) -> str:
    no = f"・請求書番号{r['invoice_no']}" if r.get("invoice_no") else ""
    mf = f"・仕訳番号 #{mf_number}" if mf_number else ""
    return (f"{label}：{r['invoice_id']}{no}（請求日{_fmt_date(r.get('invoice_date'))}"
            f"・取込{_fmt_date(r.get('create_datetime') or r.get('create_date'))}"
            f"・支払予定{_fmt_date(r.get('payment_plan_date'))}・{r.get('status') or ''}{mf}）{r.get('url') or ''}")


def build_items(pairs: list[dict], company: str, journal_numbers: dict | None = None) -> list[dict]:
    """疑いの組から、通知用の項目（key・company・title・body・close_how）を作る。
    journal_numbers：{invoice_id: 会計ソフトの仕訳番号}（登録済みのものがあれば本文に添える）。"""
    journal_numbers = journal_numbers or {}
    items = []
    for p in pairs:
        late, early = p["later"], p["earlier"]
        amt = f"{int(late['amt_invoice']):,}円"
        body = "\n".join([f"{late['supplier_name']} {amt}（{late.get('department_name') or '部門なし'}）が invox に2件あります。{p['reason']}。",
                          _line("先", early, journal_numbers.get(early["invoice_id"])),
                          _line("後", late, journal_numbers.get(late["invoice_id"]))])
        items.append({"key": late["invoice_id"], "company": company,
                      "title": f"invoxの二重取り込みの疑い：{late['supplier_name']} {amt}", "body": body,
                      "close_how": "同じ請求書なら invox で後の1件を削除（会計ソフトに計上済みならその仕訳も削除）してください。"
                                   "別の請求書なら見送りとして記録してください。"})
    return items


def load_dismissed(path: str) -> set:
    """見送り済みの key。ファイルが無いときだけ空。壊れている・読めないときは止める（見送り済みを出し直さないため）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return set()
    keys = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise ValueError(f"見送り済みの記録の形が違います：{path}")
    return set(keys)


def save_dismissed(path: str, keys: set) -> None:
    import tempfile  # noqa: PLC0415
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".invox-dup-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"keys": sorted(keys)}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def pending_items(invoices, company: str, *, journal_numbers: dict | None = None, today: dt.date | None = None,
                  dismissed_path: str = DISMISSED_PATH, key_prefix: str = "") -> list[dict]:
    """見送り済みを除いた、いま知らせるべき疑いの項目。通知（Slack等）はこの結果を使って各インスタンスで行う。"""
    items = build_items(find_suspected_duplicates(invoices, today=today), company, journal_numbers)
    for it in items:
        it["key"] = f"{key_prefix}{it['key']}"
    dismissed = load_dismissed(dismissed_path)
    return [it for it in items if it["key"] not in dismissed]
