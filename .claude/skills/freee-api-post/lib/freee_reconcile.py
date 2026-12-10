"""未処理の口座明細を、既にある未決済の取引へ当てる組み合わせを決める純粋関数。

ネットワーク・ファイルには触らない（APIレスポンスと同じ形のdict/listを受け取るだけ）。
API呼び出し・ログ・読み直しは freee_cli.py の reconcile サブコマンドが行う。
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Dict, List

UNTREATED_STATUS = 1
SETTLED_STATUS = 2
DEFAULT_LIMIT = 20
MIN_KEY_LENGTH = 3

# 先頭の定型語（振込の種別）
_PREFIX_RE = re.compile(r"^(?:振込|フリコミ|振替|フリカエ)")
# 法人格の略語（.claude/rules/company-name-abbreviations.md）。先頭に付く形「カ)」
_PREFIX_ABBR = ("カ|ユ|メ|シ|ド|イ|ザイ|シヤ|シユウ|ガク|ダイ|フク|ホゴ|ソ|トクヒ|ドク|チドク|"
                "ベン|ギヨ|シホウ|ゼイ|チユウ|ノウ|カンリ|ロウム")
_PREFIX_ABBR_RE = re.compile(rf"^(?:{_PREFIX_ABBR})\)")
# 中間・末尾に付く形「(カ)」「(カ」、営業所・出張所
_INNER_ABBR = "カ|ユ|メ|シ|ド|ソ|エイ|シユツ"
_INNER_ABBR_RE = re.compile(rf"\((?:{_INNER_ABBR})\)")
_TAIL_ABBR_RE = re.compile(rf"\((?:{_INNER_ABBR})$")
_TAIL_NUMBER_RE = re.compile(r"[0-9]+$")
# 取引先の名義にならない定型の摘要
_FIXED_WORDS = {"手数料", "振込手数料", "デビット", "利息", "リソク", "普通預金", "フツウヨキン",
                "普通預金利息", "フツウヨキンリソク"}


def payee_key(description: str) -> str:
    """明細の摘要から、振込名義を表すキーを作る。名義と言えないものは空文字。"""
    t = unicodedata.normalize("NFKC", str(description or ""))
    t = re.sub(r"\s+", "", t)
    t = _PREFIX_RE.sub("", t)
    t = _TAIL_NUMBER_RE.sub("", t)
    t = _PREFIX_ABBR_RE.sub("", t)
    t = _INNER_ABBR_RE.sub("", t)
    t = _TAIL_ABBR_RE.sub("", t)
    if t in _FIXED_WORDS or len(t) < MIN_KEY_LENGTH:
        return ""
    return t


def _direction_matches(txn: dict, deal: dict) -> bool:
    return (txn.get("entry_side") == "income") == (deal.get("type") == "income")


def build_payee_map(settled_txns: List[dict], settled_deals: List[dict]) -> Dict[str, int]:
    """過去の消込の実績から「振込名義のキー → 取引先ID」を作る。

    消込済みの明細ごとに、同じ日付・同じ口座の決済（deal.payments）を集め、
    金額が明細と等しい決済、または取引先ごとの決済の合計が明細と等しい取引先が1社だけなら、それに決める。同じキーに別の取引先が出たら、そのキーは使わない。
    """
    payments = defaultdict(list)  # (date, walletable_id) -> [(amount, partner_id)]
    for deal in settled_deals:
        for p in deal.get("payments") or []:
            payments[(p.get("date"), p.get("from_walletable_id"))].append(
                (p.get("amount"), deal.get("partner_id")))

    found: Dict[str, set] = defaultdict(set)
    for txn in settled_txns:
        if txn.get("status") != SETTLED_STATUS:
            continue
        key = payee_key(txn.get("description"))
        if not key:
            continue
        pays = payments.get((txn.get("date"), txn.get("walletable_id"))) or []
        # 同じ日・同じ口座に別の明細の決済も並ぶので、取引先ごとの合計で見る
        by_partner = defaultdict(int)
        for amount, pid in pays:
            by_partner[pid] += amount or 0
        exact = {pid for amount, pid in pays if amount == txn.get("amount")}
        summed = {pid for pid, total in by_partner.items() if total == txn.get("amount")}
        candidates = exact | summed
        if len(candidates) == 1 and None not in candidates:
            found[key].add(next(iter(candidates)))
    return {k: next(iter(v)) for k, v in found.items() if len(v) == 1}


def _sort_key_deal(deal: dict):
    return (deal.get("issue_date") or "", deal.get("id") or 0)


def plan_reconciles(untreated: List[dict], unsettled: List[dict], payee_map: Dict[str, int],
                    limit: int = DEFAULT_LIMIT) -> List[dict]:
    """当てる組み合わせを返す。要素は {"txn", "deals": [{"deal_id", "amount"}], "kind"}。

    明細は日付の古い順に処理し、当てた取引は以後の候補から外す。判定は
    single（会社全体で金額一致が1件）→ oldest_same_amount（取引先の金額一致の最古）
    → oldest_sum（取引先の未決済を古い順に足してぴったり）。どれにも当たらなければ当てない。
    """
    used = set()
    plans = []
    txns = sorted((t for t in untreated if t.get("status") == UNTREATED_STATUS),
                  key=lambda t: (t.get("date") or "", t.get("id") or 0))
    for txn in txns:
        if len(plans) >= limit:
            break
        amount = txn.get("amount")
        eligible = sorted((d for d in unsettled
                           if d.get("id") not in used
                           and (d.get("due_amount") or 0) > 0
                           and _direction_matches(txn, d)
                           and (d.get("issue_date") or "") <= (txn.get("date") or "")),
                          key=_sort_key_deal)
        same_amount = [d for d in eligible if d.get("due_amount") == amount]
        partner_id = payee_map.get(payee_key(txn.get("description")))
        chosen, kind = None, None
        payee_resolved = bool(partner_id)
        if len(same_amount) == 1:
            # 振込名義から別の取引先と分かっているなら、金額が合っても当てない
            if not (partner_id and same_amount[0].get("partner_id") and same_amount[0].get("partner_id") != partner_id):
                chosen, kind = [same_amount[0]], "single"
        else:
            if partner_id:
                mine = [d for d in eligible if d.get("partner_id") == partner_id]
                mine_same = [d for d in mine if d.get("due_amount") == amount]
                if mine_same:
                    chosen, kind = [mine_same[0]], "oldest_same_amount"
                else:
                    total, picked = 0, []
                    for d in mine:
                        total += d.get("due_amount") or 0
                        picked.append(d)
                        if total >= amount:
                            break
                    if total == amount and len(picked) >= 2:
                        chosen, kind = picked, "oldest_sum"
        if not chosen:
            continue
        used.update(d.get("id") for d in chosen)
        # 振込名義が取引先に結びついていない（金額・向き・日付だけで決めた）ものは、自動実行せず候補として出す
        plans.append({"txn": txn, "kind": kind, "payee_resolved": payee_resolved and bool(
                          chosen[0].get("partner_id") == partner_id),
                      "deals": [{"deal_id": d.get("id"), "amount": d.get("due_amount")} for d in chosen]})
    return plans
