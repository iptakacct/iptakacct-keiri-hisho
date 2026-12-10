"""未処理の明細を確立パターンで自動登録する判定。副作用なし（API・ファイルは freee_cli.py が持つ）。

3種類：①create_deal＝過去の実績が揃った明細を取引として登録 ②create_transfer＝自社口座間の資金移動を口座振替として登録
③ignore＝0円の明細を無視。どれも「迷えば登録しない」側に倒す。
"""
from datetime import date, datetime, timedelta

import freee_rule_learning as frl
from freee_reconcile import UNTREATED_STATUS, SETTLED_STATUS, plan_reconciles, build_payee_map

DEFAULT_LIMIT = 20
MIN_HISTORY = 3  # 同じ組み合わせの過去の取引がこの件数以上
RECENT_DAYS = 180  # 直近の実績がこの日数以内
AMOUNT_FACTOR = 2  # 過去最大額のこの倍まで
MIN_TRANSFER_HISTORY = 2  # 口座の組の過去の口座振替がこの回数以上
TRANSFER_DAYS = 2  # 口座振替の相手の明細との日付の差（日）
DEFAULT_TRANSFER_LIMIT = 10

# 科目名に含まれていたら対象外にする語（仕訳ガードの科目一覧に加えて名前でも止める）
RISKY_KEYWORDS = ("役員", "固定資産", "前払", "借入", "仮払", "仮受", "預託", "敷金", "保証金", "差入", "法人税", "住民税",
                  "事業税", "租税公課", "交際", "給与", "給料", "賞与", "法定福利", "資本金", "資本準備", "利益剰余金",
                  "減価償却", "棚卸", "未払法人", "預り金", "貸付", "立替", "建物", "車両", "工具", "器具", "ソフトウェア")

R_NO_KEY = "摘要が空"
R_RULE = "自動登録ルールが当たる"
R_RECONCILE = "消込候補がある"
R_MULTI = "過去に複数行・複数決済の取引がある"
R_FEW = "過去の実績が3件未満"
R_OLD = "直近の実績が180日より前"
R_UNSTABLE = "過去の科目・税区分がぶれている"
R_LATEST = "直近の処理が取引の登録でない"
R_RISKY = "税務・残高管理系の科目"
R_AMOUNT = "金額が過去最大の2倍を超える"
R_NAMES = "科目・税区分が名前に引けない"
R_ZERO = "0円"


def account_is_risky(name, risky):
    if not name:
        return True
    return name in risky or any(k in name for k in RISKY_KEYWORDS)


def _parse(value):
    """日付を読む。空・不正な値は None（その明細は対象外にする）。"""
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date() if value else None
    except ValueError:
        return None


def _valid_amount(t):
    a = t.get("amount")
    return isinstance(a, int) and not isinstance(a, bool)


def _rule_covers(txn, rules, names):
    """act=1（自動登録）のルールが、この明細に当たるか。当たるものは apply-rules に任せる。"""
    wallet = names["walletables"].get(txn.get("walletable_id"))
    side = txn.get("entry_side")
    return any(r.get("act") == 1 and r.get("active", True) is not False
               and frl._rule_hits(r, wallet, side, [txn.get("description")]) for r in rules)


def plan_create_deals(txns, deals, rules, unsettled, risky, names, today, *, days=90, limit=DEFAULT_LIMIT,
                      payee_map=None):
    """登録する明細を決める。戻り値 {"plans": [...], "excluded": {理由: 件数}}。

    txns は履歴を含む全明細（365日分）、deals は決済済みの取引。plan は {"txn", "body", "basis"}。"""
    excluded = {}

    def skip(reason):
        excluded[reason] = excluded.get(reason, 0) + 1

    start = today - timedelta(days=days)
    linked = frl.link_txns_to_deals(txns, deals)
    by_txn = {e["txn"].get("id"): e for e in linked}
    timelines = {}
    for t in txns:
        key = frl._group_key(t)
        if not key or t.get("status") == UNTREATED_STATUS:
            continue
        if t.get("status") == frl.IGNORED_STATUS:
            kind = "ignored"
        elif t.get("id") in by_txn:
            e = by_txn[t["id"]]
            kind = "deal" if e["deal"] is not None else "other"
        else:
            kind = "other"
        timelines.setdefault(key, []).append((t, kind))
    for events in timelines.values():
        events.sort(key=lambda x: (x[0].get("date") or "", x[0].get("id") or 0))

    untreated = sorted((t for t in txns if t.get("status") == UNTREATED_STATUS and _valid_amount(t)
                        and t["amount"] > 0 and (_parse(t.get("date")) or date.min) >= start),
                       key=lambda t: (t.get("date") or "", t.get("id") or 0))
    # 消込できる明細は消込を優先する（同じ金額の未決済の取引があるものも対象外）
    # 自動消込と同じ振込名義の対応表で判定する（消込の候補になる明細を新規登録しない）
    pmap = build_payee_map(txns, deals)
    pmap.update(payee_map or {})
    reconcile_ids = {p["txn"]["id"] for p in plan_reconciles(untreated, unsettled, pmap, limit=10 ** 6)}
    plans = []
    for t in untreated:
        key = frl._group_key(t)
        if not key:
            skip(R_NO_KEY)
            continue
        if t.get("rule_matched") or _rule_covers(t, rules, names):
            skip(R_RULE)
            continue
        if t["id"] in reconcile_ids or any(
                (d.get("due_amount") or 0) == t.get("amount")
                and (t.get("entry_side") == "income") == (d.get("type") == "income") for d in unsettled):
            skip(R_RECONCILE)
            continue
        # この明細より前の実績だけで判定する（あとから用途が変わった実績で遡って登録しない）
        events = [e for e in (timelines.get(key) or []) if (e[0].get("date") or "")[:10] <= t["date"][:10]]
        deal_events = [(h, by_txn[h["id"]]) for h, kind in events if kind == "deal"]
        if any(not e["single"] for _, e in deal_events):
            skip(R_MULTI)  # 複数行・複数決済の履歴がある組み合わせは候補止まり（登録しない）
            continue
        if len(deal_events) < MIN_HISTORY:
            skip(R_FEW)
            continue
        if events[-1][1] != "deal":
            skip(R_LATEST)
            continue
        sigs = {(frl._signature(e["deal"])[0], frl._signature(e["deal"])[1]) for _, e in deal_events}
        if len(sigs) != 1:
            skip(R_UNSTABLE)
            continue
        account_id, tax_code = next(iter(sigs))
        account_name, tax_name = names["accounts"].get(account_id), names["taxes"].get(tax_code)
        if not account_name or not tax_name:
            skip(R_NAMES)
            continue
        if account_is_risky(account_name, risky):
            skip(R_RISKY)
            continue
        last_date = _parse(deal_events[-1][0].get("date"))
        if not last_date or (today - last_date).days > RECENT_DAYS:
            skip(R_OLD)
            continue
        biggest = max((h.get("amount") or 0) for h, _ in deal_events)
        if t["amount"] > biggest * AMOUNT_FACTOR:
            skip(R_AMOUNT)
            continue
        if len(plans) >= limit:
            continue
        sigs_full = [frl._signature(e["deal"]) for _, e in deal_events]
        partner, item, section = (_common(sigs_full, i) for i in (2, 3, 4))
        line = {"amount": t["amount"], "account_item_id": account_id, "tax_code": tax_code}
        if item:
            line["item_id"] = item
        if section:
            line["section_id"] = section
        body = {"deal_lines": [line]}
        if partner:
            body["partner_id"] = partner
        plans.append({"txn": t, "body": body,
                      "basis": {"count": len(deal_events), "account": account_name, "tax": tax_name,
                                "last_date": str(last_date), "max_amount": biggest}})
    return {"plans": plans, "excluded": excluded}


def _common(sigs, index):
    values = {s[index] for s in sigs}
    return next(iter(values)) if len(values) == 1 and None not in values else None


def transfer_history(transfers):
    """過去の口座振替から「(振替元の口座ID, 振替先の口座ID)」ごとの回数を作る。"""
    pairs = {}
    for tr in transfers:
        src = tr.get("from_walletable_id")
        tos = [w.get("walletable_id") or w.get("id") for w in (tr.get("to_walletables") or [])]
        if tr.get("to_walletable_id"):
            tos.append(tr["to_walletable_id"])
        for dst in tos:
            if src and dst:
                pairs[(src, dst)] = pairs.get((src, dst), 0) + 1
    return pairs


def plan_create_transfers(txns, history_pairs, today, *, days=90, limit=DEFAULT_TRANSFER_LIMIT):
    """自社口座間の資金移動を決める。出金側の明細Aと入金側の明細Bが、同額・日付±2日で、互いにただ1組のときだけ。"""
    start = today - timedelta(days=days)
    untreated = [t for t in txns if t.get("status") == UNTREATED_STATUS and _valid_amount(t) and t["amount"] > 0
                 and (_parse(t.get("date")) or date.min) >= start]
    outs = [t for t in untreated if t.get("entry_side") == "expense"]
    ins = [t for t in untreated if t.get("entry_side") == "income"]

    def near(a, b):
        return (a.get("walletable_id") != b.get("walletable_id") and a.get("amount") == b.get("amount")
                and abs((_parse(a.get("date")) - _parse(b.get("date"))).days) <= TRANSFER_DAYS)

    plans, excluded = [], {"相手が一意でない": 0, "過去の振替の実績が無い組": 0, "口座の種別が読めない": 0}
    for a in sorted(outs, key=lambda t: (t.get("date") or "", t.get("id") or 0)):
        partners = [b for b in ins if near(a, b)]
        if not partners:
            continue
        b = partners[0]
        if len(partners) != 1 or len([x for x in outs if near(x, b)]) != 1:
            excluded["相手が一意でない"] += 1
            continue
        if history_pairs.get((a.get("walletable_id"), b.get("walletable_id")), 0) < MIN_TRANSFER_HISTORY:
            excluded["過去の振替の実績が無い組"] += 1
            continue
        if not a.get("walletable_type") or not b.get("walletable_type"):
            excluded["口座の種別が読めない"] += 1
            continue
        if len(plans) >= limit:
            continue
        body = {"transfer_from_line": {"walletable_id": a["walletable_id"],
                                       "walletable_type": a.get("walletable_type")},
                "transfer_to_lines": [{"walletable_id": b["walletable_id"], "walletable_type": b.get("walletable_type"),
                                       "amount": a["amount"]}]}
        plans.append({"txn": a, "pair": b, "body": body})
    return {"plans": plans, "excluded": {k: v for k, v in excluded.items() if v}}


def plan_ignore_zero(txns, today, *, days=90):
    start = today - timedelta(days=days)
    return [t for t in txns if t.get("status") == UNTREATED_STATUS and _valid_amount(t) and t["amount"] == 0
            and (_parse(t.get("date")) or date.min) >= start]


def is_transient(error) -> bool:
    """通信断・タイムアウト・429・5xx は一時的な失敗とみなし、その回は通知しない（output-format.md）。"""
    text = str(error)
    if text.startswith("HTTP 5") or text.startswith("HTTP 429"):
        return True
    return isinstance(error, (OSError, TimeoutError)) or "getaddrinfo" in text or "timed out" in text
