"""過去の「明細→取引」から、freee の自動登録ルール（user_matchers、act=1）の候補を作る。

副作用なし（API・ファイルは freee_cli.py が持つ）。
"""
import json
import os
from collections import defaultdict

from freee_monitor import normalize_description
from freee_reconcile import SETTLED_STATUS

IGNORED_STATUS = 3  # wallet_txns の status：1 消込待ち・2 消込済み・3 無視・4 消込中
MIN_COUNT = 2  # 直近の連続でこの件数以上同じ処理なら候補にする
LARGE_AMOUNT = 100000  # 最大額がこれ以上で金額が毎回違うものは外す（資産計上の判断が要る）
_EDGE_CHARS = " 　\t0123456789０１２３４５６７８９/-.:"

R_UNSTABLE = "科目がぶれている"
R_MULTI = "複数行"
R_RISKY = "税務リスクのある科目"
R_LARGE = "10万円以上で金額が毎回違う"
R_BROAD = "条件が広すぎる"
R_COVERED = "既にルールがある"
R_GUESS_DIFFERS = "推測ルールと実績が違う"
R_IGNORED = "無視"
R_UNLINKED = "取引が特定できない（振替など）"
R_FEW = "件数が足りない"
R_RECONCILED = "消込で処理している"


def _payment_key(date, walletable_id, amount):
    return (str(date or "")[:10], walletable_id, amount)


def link_txns_to_deals(txns, deals):
    """処理済みの明細ごとに、決済（日付・口座・金額）が一致する取引を結びつける。

    freee の明細には処理した取引のIDが無いため、決済で結ぶ（freee_reconcile.build_payee_map と同じ考え方）。
    戻り値: [{"txn", "deal"（一致する取引がちょうど1件のときだけ。他は None）, "single"}]
    single は、取引の明細行が1つで、その取引の決済もこの1件だけのとき True（明細1件＝取引1行）。"""
    by_key = defaultdict(list)
    for d in deals:
        for p in d.get("payments") or []:
            by_key[_payment_key(p.get("date"), p.get("from_walletable_id"), p.get("amount"))].append(d)

    linked = []
    for t in txns:
        if t.get("status") != SETTLED_STATUS:
            continue
        found = by_key.get(_payment_key(t.get("date"), t.get("walletable_id"), t.get("amount"))) or []
        unique = {d["id"]: d for d in found}
        d = next(iter(unique.values())) if len(unique) == 1 else None
        # 発生日が決済日より前の取引＝既存の売掛金・未払金の消込。
        # 新規の登録ではないので学習に使わない（ルールにすると、消込の前に売上・費用が二重に立つ）
        reconciled = bool(d) and str(d.get("issue_date") or "")[:10] != str(t.get("date") or "")[:10]
        if reconciled:
            d = None
        single = bool(d) and len(d.get("details") or []) == 1 and len(d.get("payments") or []) == 1
        linked.append({"txn": t, "deal": d, "single": single, "reconciled": reconciled})
    return linked


# 仕訳ガードの設定ファイルが無い環境（汎用版）で使う、税務判断・残高管理が要る科目の既定。
# freee_auto_post.RISKY_KEYWORDS（科目名に含まれる語）で拾えるものは除き、拾えない科目名だけを置く。
DEFAULT_RISKY_ACCOUNTS = frozenset({
    "自己株式", "構築物", "機械装置", "一括償却資産", "土地", "商品", "棚卸資産", "貯蔵品",
    "役員貸付金", "役員借入金", "資本金", "資本準備金", "利益剰余金", "建物", "建物附属設備", "車両運搬具",
    "工具器具備品", "ソフトウェア", "前払費用", "長期前払費用", "短期借入金", "長期借入金", "仮払金", "預託金",
    "敷金", "保証金", "交際費", "接待交際費", "役員報酬", "法人税等", "法人税、住民税及び事業税", "未払法人税等",
})


def load_risky_accounts(rules_path):
    """止める科目名の集合を返す。組み込みの既定（DEFAULT_RISKY_ACCOUNTS）は設定ファイルの有無にかかわらず
    常に含め、仕訳ガードの設定（journal-risk-rules.json）の A段階・B段階の科目名をその上に足す。
    ファイルがあるのに読めない・必須キーが無い・値の型が違うときは、空や一部で続けると危険な科目まで
    自動登録してしまうので ValueError で止める。"""
    names = set(DEFAULT_RISKY_ACCOUNTS)
    try:
        with open(rules_path, "r", encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return names
    except OSError as e:
        raise ValueError(f"仕訳ガードの設定ファイルを読めません（{rules_path}）: {e}") from e
    try:
        rules = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"仕訳ガードの設定ファイルがJSONとして読めません（{rules_path}）: {e}") from e
    if not isinstance(rules, dict):
        raise ValueError(f"仕訳ガードの設定ファイルの形が想定と違います（{rules_path}）")
    for section in ("always_deny_accounts", "confirm_accounts"):
        value = rules.get(section)
        if not isinstance(value, dict):
            raise ValueError(f"仕訳ガードの設定ファイルに {section}（オブジェクト）がありません（{rules_path}）")
        for category, accounts in value.items():
            if category.startswith("_"):
                continue
            if not isinstance(accounts, list) or not all(isinstance(a, str) for a in accounts):
                raise ValueError(f"仕訳ガードの設定ファイルの {section}.{category} が科目名の一覧ではありません"
                                 f"（{rules_path}）")
            names.update(accounts)
    return names


def _meaningful(text):
    return len(normalize_description(text)) >= 2


def _longest_common_substring(texts):
    base = min(texts, key=len)
    for size in range(len(base), 0, -1):
        for start in range(0, len(base) - size + 1):
            part = base[start:start + size]
            if all(part in t for t in texts):
                return part
    return ""


def decide_condition(descriptions):
    """摘要の並びから、ルールの一致の仕方と文字列を決める。(condition, text) か None。
    全件同じ→完全一致(3)、先頭が共通→前方一致(1)、それ以外→最長の共通部分で部分一致(0)。
    端の空白・数字・日付の記号は落とす。残りが数字・空白を除いて2文字未満なら None。"""
    texts = [(d or "").strip(" 　\t") for d in descriptions]
    if not texts or not all(texts):
        return None
    if len(set(texts)) == 1:
        return (3, texts[0]) if _meaningful(texts[0]) else None
    prefix = os.path.commonprefix(texts).rstrip(_EDGE_CHARS)
    if _meaningful(prefix):
        return (1, prefix)
    part = _longest_common_substring(texts).strip(_EDGE_CHARS)
    return (0, part) if _meaningful(part) else None


def matches(condition, text, description):
    """自動登録ルールの一致の仕方（0 部分・1 前方・2 後方・3 完全・4 指定なし）で摘要に当たるか。"""
    description = (description or "").strip(" 　\t")
    text = text or ""
    if condition == 4:
        return True
    if condition == 1:
        return description.startswith(text)
    if condition == 2:
        return description.endswith(text)
    if condition == 3:
        return description == text
    return text in description


def _group_key(t):
    norm = normalize_description(t.get("description"))
    if not norm:
        return None
    return f"{norm}|{t.get('entry_side')}|{t.get('walletable_id')}"


def _signature(deal):
    d = (deal.get("details") or [{}])[0]
    partner = deal.get("partner_id") or d.get("partner_id") or None
    return (d.get("account_item_id"), d.get("tax_code"), partner, d.get("item_id"), d.get("section_id"))


def _rule_hits(rule, walletable_name, side, descriptions):
    return (rule.get("walletable") == walletable_name and rule.get("entry_side_str") == side
            and any(matches(rule.get("condition"), rule.get("description"), d) for d in descriptions))


def _judge(run, group, all_txns, risky, names, sig):
    """候補にできない理由を返す。できるなら None。"""
    if any(not e["single"] for e in run):
        return R_MULTI
    if len(run) < MIN_COUNT:
        return R_FEW
    if not names["accounts"].get(sig[0]) or not names["taxes"].get(sig[1]):
        return R_UNSTABLE
    if names["accounts"].get(sig[0]) in risky:
        return R_RISKY
    amounts = [e["txn"].get("amount") or 0 for e in run]
    if max(amounts) >= LARGE_AMOUNT and len(set(amounts)) > 1:
        return R_LARGE
    decided = decide_condition([e["txn"].get("description") for e in run])
    if decided is None:
        return R_BROAD
    first = run[0]["txn"]
    for t in all_txns:
        if (t.get("entry_side") == first.get("entry_side") and t.get("walletable_id") == first.get("walletable_id")
                and _group_key(t) != group and matches(decided[0], decided[1], t.get("description"))):
            return R_BROAD
    return None


def build_candidates(linked, all_txns, rules, risky, names):
    """結びつけた明細から自動登録ルールの候補を作る。戻り値 {"candidates": [...], "rejected": {理由: グループ数}}。"""
    rejected = defaultdict(int)
    by_txn = {e["txn"].get("id"): e for e in linked}
    # グループ内の全明細（登録・消込・振替など・無視）を日付順に並べる。最新が登録でなければ候補にしない
    # （直近で無視・振替に変えたものを、古い登録から候補にしないため）
    timelines = defaultdict(list)
    for t in all_txns:
        group = _group_key(t)
        if not group:
            continue
        if t.get("status") == IGNORED_STATUS:
            timelines[group].append((t, "ignored"))
        elif t.get("id") in by_txn:
            e = by_txn[t["id"]]
            kind = "deal" if e["deal"] is not None else ("reconciled" if e.get("reconciled") else "unlinked")
            timelines[group].append((t, kind))
    groups = {}
    for group, events in timelines.items():
        events.sort(key=lambda x: (x[0].get("date") or "", x[0].get("id") or 0))
        latest = events[-1][1]
        if latest != "deal":
            rejected[{"ignored": R_IGNORED, "reconciled": R_RECONCILED, "unlinked": R_UNLINKED}[latest]] += 1
            continue
        items, earlier_other = [], 0
        for t, kind in events:
            if kind == "deal":
                items.append(by_txn[t["id"]])
            else:
                earlier_other += 1
        groups[group] = (items, earlier_other, events)

    candidates = []
    for group, (items, _, events) in groups.items():
        last_sig = _signature(items[-1]["deal"])
        run = []
        for t, kind in reversed(events):
            if kind != "deal" or _signature(by_txn[t["id"]]["deal"]) != last_sig:
                break
            run.insert(0, by_txn[t["id"]])
        earlier = [t for t, _ in events[:len(events) - len(run)]]
        reason = _judge(run, group, all_txns, risky, names, last_sig)
        if reason:
            rejected[reason] += 1
            continue
        first = run[0]["txn"]
        side, wallet_id = first.get("entry_side"), first.get("walletable_id")
        walletable_name = names["walletables"].get(wallet_id)
        descriptions = [e["txn"].get("description") for e in run]
        condition, text = decide_condition(descriptions)
        account_id, tax_code, partner_id, item_id, section_id = last_sig
        cand = {
            "key": group, "kind": "new", "rule_id": None, "entry_side": side, "walletable_name": walletable_name,
            "condition": condition, "text": text,
            "account_item_name": names["accounts"].get(account_id), "tax_name": names["taxes"].get(tax_code),
            "partner_name": names["partners"].get(partner_id) if partner_id else None,
            "item_name": names["items"].get(item_id) if item_id else None,
            "section_name": names["sections"].get(section_id) if section_id else None,
            "count": len(run), "last_date": run[-1]["txn"].get("date"),
            "earlier_other": len(earlier),
            "earlier_last_month": (earlier[-1].get("date") or "")[:7] if earlier else None,
        }
        covering = [r for r in rules if _rule_hits(r, walletable_name, side, descriptions)]
        if covering:
            guesses = [r for r in covering if r.get("act") == 0]
            if len(guesses) != len(covering):
                rejected[R_COVERED] += 1
                continue
            same = [r for r in guesses if r.get("account_item_name") == cand["account_item_name"]
                    and r.get("tax_name") == cand["tax_name"]]
            if len(same) != len(guesses):
                rejected[R_GUESS_DIFFERS] += 1
                continue
            cand["kind"], cand["rule_id"] = "promote", same[0]["id"]
        candidates.append(cand)
    candidates.sort(key=lambda c: (c["walletable_name"] or "", c["entry_side"] or "", c["text"]))
    return {"candidates": candidates, "rejected": {k: v for k, v in rejected.items() if v}}


CONDITION_LABELS = {0: "部分一致", 1: "前方一致", 2: "後方一致", 3: "完全一致", 4: "指定なし"}
RESHOW_DAYS = 28  # 返事の無い候補を、この日数のあとに一度だけもう一度出す


def format_candidates(company, date, candidates, rejected):
    """候補を番号付きの表にする（チャット・Slack共通）。No. は candidates の順で1から。"""
    lines = [f"freee 自動登録ルールの候補（{company}、{date} の一覧）", "",
             "| No. | 収支 | ソース | 摘要（一致の仕方） | 登録する内容 | 過去の件数・最終日 | 種類 |",
             "|---|---|---|---|---|---|---|"]
    for no, c in enumerate(candidates, 1):
        desc = f"{c['text']}（{CONDITION_LABELS.get(c['condition'], c['condition'])}）"
        if c.get("earlier_other"):
            desc += f"・過去に別の処理 {c['earlier_other']}件（最終 {c['earlier_last_month']}）"
        content = "／".join(x for x in (c["account_item_name"], c["tax_name"], c.get("partner_name"),
                                         c.get("item_name"), c.get("section_name")) if x)
        side = "入金" if c["entry_side"] == "income" else "出金"
        kind = "推測→登録" if c["kind"] == "promote" else "新規"
        lines.append(f"| {no} | {side} | {c['walletable_name']} | {desc} | {content} "
                     f"| {c['count']}件・最終 {c['last_date']} | {kind} |")
    total = sum(rejected.values())
    if total:
        detail = "・".join(f"{k} {v}件" for k, v in rejected.items())
        lines += ["", f"ルールにできないもの {total}件（{detail}）"]
    return "\n".join(lines)


def _days_between(a, b):
    from datetime import date as _date
    return (_date.fromisoformat(b) - _date.fromisoformat(a)).days


def select_weekly(candidates, state, today):
    """毎週の投稿に出す候補：まだ出していないもの＋出して28日以上返事の無いもの（1回だけ）。"""
    seen = state.get("rule_candidates") or {}
    out = []
    for c in candidates:
        rec = seen.get(c["key"])
        if rec is None:
            out.append(c)
        elif (rec.get("status") == "shown" and not rec.get("reshown")
              and _days_between(rec.get("shown"), today) >= RESHOW_DAYS):
            out.append(c)
    return out


def mark_shown(state, candidates, today):
    """出した候補を状態に書く。2回目に出したものは reshown=True。"""
    seen = state.setdefault("rule_candidates", {})
    for c in candidates:
        rec = seen.get(c["key"])
        seen[c["key"]] = {"shown": today, "status": "shown", "reshown": rec is not None}


def mark_status(state, keys, status):
    """rule-create のあと、作った候補を created、外した候補を excluded にする。"""
    seen = state.setdefault("rule_candidates", {})
    for k in keys:
        rec = seen.get(k) or {"shown": None, "reshown": False}
        rec["status"] = status
        seen[k] = rec
