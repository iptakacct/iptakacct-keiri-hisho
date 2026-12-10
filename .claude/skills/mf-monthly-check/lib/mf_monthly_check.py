"""マネーフォワード月次経理チェックの分析ロジック・レポート生成。
分析関数（check_*）は mf_cli read の出力（形はMCPと同じ）のdict/listを
受け取る純粋関数で、API呼び出しから独立してユニットテストできる。
データ取得（mf_cli read）はこのファイルの責務ではない——
呼び出し側（Claude）が組み立てたJSONを読むだけ。"""

import re


def flatten_journal_branches(journals):
    """read "/journals"（旧MCPのgetJournalsと同じ形）の'journals'配列を、branch単位のフラットなリストに
    変換する。1つのjournalに複数branchがある場合、それぞれ独立した1件として扱う。
    重複・定例チェックの照合キーは(transaction_date, value, debitor_account_name,
    creditor_account_name)——マネーフォワードの生データはtrade_partner_nameが
    空のことが多いため、取引先IDではなく借方・貸方の科目名の組み合わせで代用する。
    2026-08-25、株式会社サンプルDの実データ検証で判明：branchの'debitor'・
    'creditor'キーは、存在していても値がnullのケースが多数存在する（実データでは
    全2,676branch中1,081件＝約40%）。これは「複合」仕訳——借方複数行×貸方1行の
    ように左右の行数が違う仕訳——を、マネーフォワードが借方リストと貸方リストの
    位置対応（zip）で返し、行数の少ない側をnullで埋める仕様によるもの。例：

        branches[0] = {debitor: 長期借入金 190,000, creditor: 普通預金 213,917}
        branches[1] = {debitor: 支払利息    23,917, creditor: null}

    この2branchは同一の普通預金213,917円の出金（元金返済＋利息）であり、
    branches[1]の貸方は暗黙的にbranches[0]と同じ普通預金を指す。そのため、
    片側がnullのbranchは除外せず、**同一仕訳内で最初に見つかった非nullの
    同じ側の科目名を引き継ぐ**。金額は、そのbranch自身が持っている側
    （借方がnullなら貸方）の値を使う。
    これは重複・定例チェックのためのベストエフォートな科目名の推定であり、
    厳密な複式簿記の復元ではない。同一仕訳内のどのbranchにもその側の値が
    存在しない場合（引き継ぎ元が無い場合）と、両側ともnullのbranchのみ、
    科目名が確定しないため対象から除外する。"""
    lines = []
    for journal in journals:
        # 期首残高の仕訳（entered_by=JOURNAL_TYPE_OPENING）は1仕訳に数百行が入り、
        # 同額・同科目の行が多数あるため重複・定例チェックの対象にしない（ある会社で期首仕訳の自己重複24件を誤検知した）
        if journal.get("entered_by") == "JOURNAL_TYPE_OPENING":
            continue
        branches = journal.get("branches", []) or []
        # 同一仕訳内の「暗黙的に共有される科目」＝最初の非nullな借方・貸方
        fallback_debitor = next(
            (b.get("debitor") for b in branches if b.get("debitor")), None)
        fallback_creditor = next(
            (b.get("creditor") for b in branches if b.get("creditor")), None)
        for branch in branches:
            own_debitor = branch.get("debitor")
            own_creditor = branch.get("creditor")
            if not own_debitor and not own_creditor:
                # 両側ともnull——推定の手がかりが無いので除外（通常は発生しない）
                continue
            debitor = own_debitor or fallback_debitor
            creditor = own_creditor or fallback_creditor
            if not debitor or not creditor:
                # 仕訳全体を通してその側の値が一度も無い＝引き継ぎ元が無い
                continue
            lines.append({
                "journal_id": journal.get("id"),
                "transaction_date": journal.get("transaction_date"),
                "value": (own_debitor or own_creditor).get("value"),
                "debitor_account_name": debitor.get("account_name"),
                "creditor_account_name": creditor.get("account_name"),
                "remark": branch.get("remark", ""),
            })
    return lines


def check_duplicates(lines, known_safe_pairs=frozenset()):
    """(transaction_date, value, debitor_account_name, creditor_account_name)が
    完全一致する仕訳行をグループ化する。2026-08-25、株式会社サンプルD・
    株式会社サンプルGの実データ検証で判明：この4項目だけで判定すると、定額課金型
    ビジネス（例：多数の異なる個人が同額の受講料を同日に振り込む）や、たまたま
    同額になった無関係な別取引で、大量の誤検知が発生する（サンプルGでは実データで
    A区分77件が全て別人からの入金という誤検知だった）。
    そこで、同じキーのグループをさらに摘要（remark）で分ける：
    - 摘要が完全一致する行が2件以上 → 本物の二重登録の可能性が高いためA
      （表記ゆれのある二重登録は見逃すが、定額課金型の大量誤検知を防ぐことを
      優先する。2026-08-25、オーナーと合意した設計変更）
    - 摘要が食い違う行が2件以上 → 別々の実在取引がたまたま同額になった
      可能性が高いためC（参考情報として残すが、要確認とはしない）
    摘要が1件しかない行（グループ内で他に同じ摘要が無い）は、単独では
    findingを生成しない。
    known_safe_pairs: {(debitor_account_name, creditor_account_name), ...}。
    ここに含まれる科目の組み合わせは、オーナーが実務上「重複の可能性は
    無い」と判断済みのものとして、A/Cいずれのfindingも一切生成しない
    （例：株式会社サンプルDの支払手数料／普通預金＝多数の異なる振込に
    対する定額の銀行手数料であり、2026-08-25にオーナーから確認済み）。"""
    groups = {}
    for line in lines:
        key = (
            line["transaction_date"], line["value"],
            line["debitor_account_name"], line["creditor_account_name"],
        )
        groups.setdefault(key, []).append(line)

    findings = []
    for (transaction_date, value, debitor_name, creditor_name), group in groups.items():
        if len(group) < 2:
            continue
        if (debitor_name, creditor_name) in known_safe_pairs:
            continue

        by_remark = {}
        for line in group:
            by_remark.setdefault(line["remark"], []).append(line)

        def make_finding(subgroup, severity):
            return {
                "check": "duplicate",
                "severity": severity,
                "transaction_date": transaction_date,
                "value": value,
                "debitor_account_name": debitor_name,
                "creditor_account_name": creditor_name,
                "journal_ids": [line["journal_id"] for line in subgroup],
                "remarks": [line["remark"] for line in subgroup if line["remark"]],
            }

        loners = []
        for remark_group in by_remark.values():
            # 同じ仕訳IDだけのグループ（1仕訳内の同額の複数行）は自分自身との組なので重複としない
            if len({l["journal_id"] for l in remark_group}) >= 2:
                findings.append(make_finding(remark_group, "A"))
            else:
                loners.append(remark_group[0])

        if len({l["journal_id"] for l in loners}) >= 2:
            findings.append(make_finding(loners, "C"))

    # valueがNoneの行が混ざってもソートで落ちないようにする（TypeErrorになると
    # run_monthly_check側のtry/exceptで重複・定例漏れチェックが両方失われる）
    findings.sort(key=lambda f: (f["transaction_date"], -(f["value"] or 0)))
    return findings


def check_recurring_missing(lines, target_month, recurring_min_months=6):
    """(debitor_account_name, creditor_account_name)の組み合わせごとに、対象月より
    前のrecurring_min_months分の月全てで仕訳が発生しており、かつ対象月に1件も
    無いものを「定例取引の計上漏れ候補」として返す。
    lines: 対象月を含む直近(recurring_min_months+1)ヶ月分のflatten済み仕訳行
      （flatten_journal_branchesの戻り値）。
    target_month: "YYYY-MM"形式。"""
    months_seen = {}
    for line in lines:
        month = line["transaction_date"][:7]
        key = (line["debitor_account_name"], line["creditor_account_name"])
        months_seen.setdefault(key, set()).add(month)

    year, month_num = (int(x) for x in target_month.split("-"))
    prior_months = []
    y, m = year, month_num
    for _ in range(recurring_min_months):
        m -= 1
        if m == 0:
            m = 12
            y -= 1
        prior_months.append(f"{y:04d}-{m:02d}")

    findings = []
    for (debitor_name, creditor_name), months in months_seen.items():
        if target_month in months:
            continue
        if all(pm in months for pm in prior_months):
            findings.append({
                "check": "recurring_missing",
                "severity": "A",
                "debitor_account_name": debitor_name,
                "creditor_account_name": creditor_name,
                "prior_months_present": sorted(prior_months),
            })
    findings.sort(key=lambda f: (f["debitor_account_name"], f["creditor_account_name"]))
    return findings


def extract_account_leaves(rows):
    """read "/reports/trial_balance_pl|bs"（旧MCPのgetReportsTrialBalance*と同じ形）の'rows'配列
    （ネストしたツリー構造）を再帰的にたどり、type=='account'のリーフノードだけを
    {科目名: values配列}の辞書として返す。values配列の構成は
    [opening_balance, debit_amount, credit_amount, closing_balance, ratio]で固定。
    マネーフォワードの勘定科目名は一意という前提（科目IDが存在しないため）。"""
    leaves = {}
    for row in rows or []:
        if row.get("type") == "account":
            leaves[row["name"]] = row["values"]
        else:
            leaves.update(extract_account_leaves(row.get("rows")))
    return leaves


def check_variance(pl_leaves_by_month, target_month, variance_threshold=0.30,
                    variance_history_months=6, variance_materiality_floor=10000,
                    variance_exempt_accounts=frozenset()):
    """勘定科目ごとに、対象月の期間発生額(values[1]-values[2])と、対象月以外の月
    （最大variance_history_months分）の平均との乖離率をチェックする。
    abs(乖離率) >= variance_thresholdかつ金額がvariance_materiality_floor以上
    なら検出する。過去平均が0で当月に金額がある場合は「新規発生」として個別に
    検出する（ゼロ除算回避）。過去に一度も発生実績が無く当月に初めて発生した
    勘定科目も、過去平均0として同じ「新規発生」で検出する（2026-08-25修正。
    従来は過去実績のある科目しかループ対象にしておらず、退職金のような
    完全新規の科目が一切検出されなかった）。
    pl_leaves_by_month: {"YYYY-MM": extract_account_leavesの戻り値}。
    variance_history_monthsは対象月を除く直近何ヶ月を過去平均の母数にするかの
    上限（実際に渡された月数がそれより少なければ渡された分だけを使う）。

    variance_exempt_accounts: 検出対象から除外する勘定科目名の集合。発生が
      不定期（特定の条件が揃った月にしか発生しない）と分かっている科目を
      会社ごとに指定する。完全一致のみ判定する（部分一致はしない）。除外
      するのは当月がゼロ発生（＝「-100%」の誤検知パターン）の場合のみで、
      当月に実際の金額が発生している場合は通常どおり増減チェックの対象に
      なる（急な高額発生を見逃さないため。2026-09-16、freee-monthly-check
      の同種実装のレビューで固めた仕様）。"""
    target_leaves = pl_leaves_by_month.get(target_month, {})

    history_months = sorted(m for m in pl_leaves_by_month if m != target_month)
    # variance_history_months=0は「過去実績を使わない」の意味。負のスライスは
    # -0 == 0 で全件を返してしまうため、正の値のときだけスライスする
    history_months = history_months[-variance_history_months:] if variance_history_months > 0 else []

    history_by_account = {}
    for month in history_months:
        for name, values in pl_leaves_by_month[month].items():
            period_amount = values[1] - values[2]
            history_by_account.setdefault(name, []).append(period_amount)

    findings = []
    # 過去に実績のある科目と、当月に登場する科目の和集合を対象にする
    # （当月が初回発生の科目を取りこぼさないため）
    # （setのまま回すとレポートの並びが実行ごとに変わるためsortedで固定する）
    for name in sorted(set(history_by_account) | set(target_leaves)):
        history_amounts = history_by_account.get(name, [])
        current_values = target_leaves.get(name)
        current_amount = (current_values[1] - current_values[2]) if current_values else 0
        historical_avg = sum(history_amounts) / len(history_amounts) if history_amounts else 0

        if max(abs(current_amount), abs(historical_avg)) < variance_materiality_floor:
            continue

        if current_amount == 0 and name in variance_exempt_accounts:
            continue

        if historical_avg == 0:
            if current_amount != 0:
                findings.append({
                    "check": "variance_new",
                    "severity": "B",
                    "account_name": name,
                    "current_amount": current_amount,
                    "historical_avg": 0,
                })
            continue

        variance_pct = (current_amount - historical_avg) / abs(historical_avg)
        if abs(variance_pct) >= variance_threshold:
            findings.append({
                "check": "variance",
                "severity": "B",
                "account_name": name,
                "current_amount": current_amount,
                "historical_avg": historical_avg,
                "variance_pct": variance_pct,
            })

    # 乖離率(%)ではなく金額インパクト(円)の絶対値で並べる。2026-08-25、
    # 株式会社サンプルEの実データで判明：%ソートだと「売上高が前月比+99%
    # （実額は数億円規模の急減）」が、「役員報酬が-100%（実額は数十万円）」より
    # 下に並んでしまい、最も重要な異常が見落とされた。会計チェックで重要なのは
    # 乖離率ではなく実額のインパクトなので、金額の絶対値を優先する。
    findings.sort(key=lambda f: -abs(f["current_amount"] - f["historical_avg"]))
    return findings


def extract_pl_totals(rows):
    """試算表PLの最上位の行（売上高合計・営業利益／営業損失 等）を
    {行名: その期間の発生額（closing-opening）} にする。損失の行は負の値で入る。"""
    return {r["name"]: r["values"][3] - r["values"][0] for r in rows or [] if r.get("values")}


def _operating_profit(totals):
    for name, value in (totals or {}).items():
        if name.startswith("営業利益") or name.startswith("営業損失"):
            return value
    return None


def check_profit_trend(totals_by_month, pl_leaves_by_month, target_month,
                       drop_ratio=0.5, materiality_floor=100000, top_n=5):
    """月ごとの営業利益を前月と比べる（赤字や利益が大きく減ったところは、
    言わなくても月次チェックで見る）。
    当月が営業赤字ならA、前月黒字から drop_ratio 以上減ったらB。
    利益への影響が大きい科目を top_n 件添える（影響＝貸方−借方の前月差）。"""
    months = sorted(m for m in totals_by_month if m <= target_month)
    if target_month not in totals_by_month or len(months) < 2:
        return []
    prev_month = months[-2]
    cur = _operating_profit(totals_by_month[target_month])
    prev = _operating_profit(totals_by_month[prev_month])
    if cur is None or prev is None:
        return []
    if cur < 0:
        severity = "A"
    elif prev > 0 and prev - cur >= materiality_floor and cur <= prev * (1 - drop_ratio):
        severity = "B"
    else:
        return []
    cur_leaves = pl_leaves_by_month.get(target_month, {})
    prev_leaves = pl_leaves_by_month.get(prev_month, {})
    impacts = []
    for name in set(cur_leaves) | set(prev_leaves):
        c, p = cur_leaves.get(name), prev_leaves.get(name)
        c_amt = (c[2] - c[1]) if c else 0
        p_amt = (p[2] - p[1]) if p else 0
        if c_amt != p_amt:
            impacts.append((name, p_amt, c_amt, c_amt - p_amt))
    impacts.sort(key=lambda x: (-abs(x[3]), x[0]))
    return [{
        "check": "profit_trend",
        "severity": severity,
        "current": cur,
        "previous": prev,
        "previous_month": prev_month,
        "history": [(m, _operating_profit(totals_by_month[m])) for m in months[-3:]],
        "impacts": impacts[:top_n],
    }]


OFFICER_LOAN_ACCOUNTS = ("役員貸付金", "役員借入金", "役員短期借入金", "役員長期借入金")


def build_officer_loan_section(journals, bs_leaves, target_month,
                               account_patterns=OFFICER_LOAN_ACCOUNTS):
    """「役員との貸借」の節。

    役員との貸借は残高の動きを毎月ここで見る。補助科目（役員）ごとに当月の借方・貸方の合計と、
    科目ごとの月末残高（期首からの試算表BSの closing）を並べる。動きも残高も無ければ出さない。
    開始仕訳・未実現の仕訳は当月の動きに数えない。"""
    def hit(name):
        return any(p in (name or "") for p in account_patterns)

    moves = {}
    for j in journals or []:
        if j.get("entered_by") == "JOURNAL_TYPE_OPENING" or j.get("is_realized") is False:
            continue
        if str(j.get("transaction_date") or "")[:7] != target_month:
            continue
        for b in j.get("branches") or []:
            for side, key in (("debit", "debitor"), ("credit", "creditor")):
                p = b.get(key) or {}
                if not hit(p.get("account_name")):
                    continue
                k = (p["account_name"], p.get("sub_account_name") or "補助科目なし")
                m = moves.setdefault(k, {"debit": 0, "credit": 0})
                m[side] += int(p.get("value") or 0)
    balances = {n: v[3] for n, v in (bs_leaves or {}).items() if hit(n) and v and v[3]}
    if not moves and not balances:
        return ""
    lines = ["## 役員との貸借", "",
             "同じ形の登録は確認なしで通しているので、残高の動きをここで毎月確かめてください。", "",
             "| 科目 | 補助科目 | 当月 借方 | 当月 貸方 |", "|---|---|---|---|"]
    for (acc, sub), m in sorted(moves.items()):
        lines.append(f"| {acc} | {sub} | {m['debit']:,}円 | {m['credit']:,}円 |")
    if not moves:
        lines.append("| （当月の動きなし） | | | |")
    lines += ["", "| 科目 | 月末残高 |", "|---|---|"]
    for acc in sorted(set(balances) | {a for a, _ in moves}):
        lines.append(f"| {acc} | {balances.get(acc, 0):,}円 |")
    return "\n".join(lines)


def build_profit_trend_section(totals_by_month, target_month, months=3):
    """「損益の推移」の節（毎回出す）。直近 months か月の売上と営業利益を並べる。"""
    ms = sorted(m for m in totals_by_month if m <= target_month)[-months:]
    if not ms:
        return ""
    lines = ["## 損益の推移", "", "| 月 | 売上高 | 営業利益 |", "|---|---|---|"]
    for m in ms:
        t = totals_by_month[m]
        op = _operating_profit(t)
        op_text = "" if op is None else f"{op:,}円"
        lines.append(f"| {m} | {t.get('売上高合計', 0):,}円 | {op_text} |")
    return "\n".join(lines)


TARGET_BS_ACCOUNTS = {
    "売掛金", "買掛金", "未払金", "未払費用", "仮払金", "仮受金",
    "立替金", "預り金", "前払費用", "未収入金", "前受金",
}


# 繰越のずれを拾う下限（これ未満の差は端数として見ない）
CARRYOVER_MATERIALITY_FLOOR = 1


def check_carryover(prior_bs_leaves, current_bs_leaves,
                    materiality_floor=CARRYOVER_MATERIALITY_FLOOR):
    """前期末の残高が当期首に反映されているかを、科目ごとに突き合わせる。

    ⚠️ **マネーフォワードは、会計期間を締めても繰越処理をしないと翌期の期首残高が入らない**。
    繰越を忘れると、翌期のBSが前期末とずれたまま
    1年分の記帳が進み、決算で初めて気づくことになる。

    判定は単純に「前期末の closing_balance（values[3]）＝当期首の opening_balance（values[0]）」。
    ずれる原因は2つあり、どちらも要確認：
      1. 繰越をしていない（期首残高がゼロ、または古い繰越のまま）
      2. 繰越した後に前期へ遡って仕訳を入れた（＝繰越をやり直す必要がある）

    どちらかを機械的に見分けることはできないので、両方の可能性を添えて出す。
    前期末がゼロで当期首もゼロの科目は差が無いので出ない。

    prior_bs_leaves / current_bs_leaves は extract_account_leaves の戻り値
    （{科目名: [opening, debit, credit, closing, ratio]}）。
    """
    findings = []
    names = set(prior_bs_leaves or {}) | set(current_bs_leaves or {})
    for name in sorted(names):
        prior = (prior_bs_leaves or {}).get(name) or []
        current = (current_bs_leaves or {}).get(name) or []
        prior_closing = prior[3] if len(prior) > 3 else 0
        current_opening = current[0] if len(current) > 0 else 0
        diff = (current_opening or 0) - (prior_closing or 0)
        if abs(diff) < materiality_floor:
            continue
        findings.append({
            "check": "carryover",
            "severity": "A",
            "account_name": name,
            "prior_closing": prior_closing or 0,
            "current_opening": current_opening or 0,
            "diff": diff,
        })
    return findings


def check_negative_balance(bs_leaves, target_account_names=TARGET_BS_ACCOUNTS):
    """対象科目(売掛金・買掛金等)のうち、closing_balance(values[3])が負のものを
    異常候補として抽出する。資産科目・負債科目とも、負の残高は貸借の向きが
    逆転している異常な状態として扱う（2026-08-24、株式会社サンプルDの
    実データで資産・負債それぞれの符号を確認済み）。
    bs_leaves: extract_account_leavesの戻り値（{科目名: values配列}）。
    対象科目がその月ゼロ残高でレスポンスに存在しない場合は単に無視する
    （マネーフォワードは全項目ゼロの科目をレスポンスに含めない仕様）。"""
    findings = []
    for name, values in bs_leaves.items():
        if name not in target_account_names:
            continue
        closing_balance = values[3]
        if closing_balance < 0:
            findings.append({
                "check": "negative_balance",
                "severity": "A",
                "account_name": name,
                "closing_balance": closing_balance,
            })
    findings.sort(key=lambda f: f["closing_balance"])
    return findings


def check_stale_subaccounts(journals, target_month, target_account_names=TARGET_BS_ACCOUNTS,
                             lookback_months=3):
    """monthly-closing-checklist.mdの項目9（未払金・売掛金等が通常の支払/入金サイトを
    2ヶ月以上超えて滞留していないか）を補助科目単位で機械的にチェックする。
    2026-08-26、オーナーの指示で追加（毎回口頭で依頼するのが手間なので標準化）。

    BSの残高スナップショット（trial_bs）は科目合計のみで補助科目別の内訳を
    持たないため、これだけでは「対象科目の残高が大きい」ことしか分からず、
    どの取引先分が滞留しているかは判定できない。そこで、既に取得済みの
    journals（対象月＋直近数ヶ月分）から補助科目（sub_account_name。
    無ければtrade_partner_name、それも無ければ科目名自体）単位の出現月を集計し、
    「直近lookback_months分（対象月含む）に渡って借方・貸方どちらか片側でしか
    出現していない＝一度も相殺（消込）されていない」ものを滞留候補として検出する。
    通常の消込サイクルが機能していれば、同じ補助科目が借方・貸方の両方に
    現れる（計上→入金/支払で消込）はずなので、片側だけが続くのは異常の兆候。
    厳密な残高計算（金額の相殺）ではなく出現サイドの偏りによる簡易判定であり、
    ベストエフォートのヒューリスティックである点に注意（正確な残高滞留の
    最終確認は人が行う）。

    `is_realized`がFalseの仕訳（未実現）は対象から除外する。2026-08-26、
    株式会社サンプルGの実データで判明：マネーフォワードクラウド請求書で発行した
    売上側の請求書には、確定操作をしない限り`is_realized: false`のまま残る
    仕訳案が自動生成される。サンプルAグループグループの各社は請求書
    ベースの売上計上ルート自体を使っていないことが多く、この未実現仕訳案は
    実際の残高（試算表）にも影響せず、単なる制度上の副産物として恒常的に
    発生しうる。放置してよいものとして、オーナーの指示で除外対象とした。"""
    def sub_key(branch_side, journal):
        return (
            branch_side.get("sub_account_name")
            or branch_side.get("trade_partner_name")
            or branch_side.get("account_name")
        )

    year, month_num = (int(x) for x in target_month.split("-"))
    window_months = []
    y, m = year, month_num
    for _ in range(lookback_months):
        window_months.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    window_months = set(window_months)

    # (account_name, sub_key) -> {"debit_months": set, "credit_months": set}
    seen = {}
    for journal in journals:
        if journal.get("is_realized") is False:
            continue
        transaction_date = journal.get("transaction_date") or ""
        month = transaction_date[:7]
        if month not in window_months:
            continue
        for branch in journal.get("branches", []) or []:
            debitor = branch.get("debitor")
            creditor = branch.get("creditor")
            if debitor and debitor.get("account_name") in target_account_names:
                key = (debitor["account_name"], sub_key(debitor, journal))
                seen.setdefault(key, {"debit_months": set(), "credit_months": set()})
                seen[key]["debit_months"].add(month)
            if creditor and creditor.get("account_name") in target_account_names:
                key = (creditor["account_name"], sub_key(creditor, journal))
                seen.setdefault(key, {"debit_months": set(), "credit_months": set()})
                seen[key]["credit_months"].add(month)

    findings = []
    for (account_name, sub_name), months in seen.items():
        # 対象月にそもそも出現していない（＝残高が動いていない）ものは対象外
        debit_months = months["debit_months"]
        credit_months = months["credit_months"]
        if target_month not in debit_months and target_month not in credit_months:
            continue
        # lookback_months分すべてに渡って出現し続けているが、片側にしか現れない
        # ＝一度も相殺されていない、を検出する
        appeared_months = debit_months | credit_months
        if len(appeared_months) < lookback_months:
            continue
        if debit_months and credit_months:
            continue
        side = "借方" if debit_months else "貸方"
        findings.append({
            "check": "stale_subaccount",
            "severity": "B",
            "account_name": account_name,
            "sub_account_name": sub_name or "(補助科目なし)",
            "side": side,
            "months_seen": len(appeared_months),
            "lookback_months": lookback_months,
        })
    findings.sort(key=lambda f: (f["account_name"], f["sub_account_name"]))
    return findings


_INVOX_IR_RE = re.compile(r"invox:(IR\d+)")


def annotate_stale_with_invox(findings, journals, target_month, invox_ir, lookback_months=3):
    """滞留候補（check_stale_subaccounts）のうち未払金の貸方側だけに残っているものを、仕訳メモの invox 請求ID（IR）で
    invox の支払状況と突き合わせる（仕訳メモ欄の invox 申請IDをたどる）。

    invox_ir：{IR: {"state": paid/approved_past/future/unpaid/unknown, "plan_date", "status", ...}}（呼び出し側が invox の請求書から用意する。invox を使わない会社では渡さない）。
    その補助科目の窓内の貸方（計上）の行のうち、全てが IR 付きで「paid」（status completed・支払予定日が過去）なら、
    invox 上は支払済み＝計上日と支払日のずれの可能性として重要度を C に下げ、注記を付ける（指摘から外しはしない。
    MF の消込が済んでいるかは未払金の補助科目残高で確かめる）。IR が無い行・読めなかった行・未払いのものが1つでもあれば
    重要度は従来どおりで、確かめられなかった旨だけ添える。invox を使わない会社（invox_ir が空）では何もしない。"""
    if not invox_ir:
        return findings
    year, month_num = (int(x) for x in target_month.split("-"))
    window, y, m = set(), year, month_num
    for _ in range(lookback_months):
        window.add(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            m, y = 12, y - 1
    credits = {}  # (科目, 補助科目の表示名) -> [IR or None, ...]（貸方＝計上の行）
    for j in journals or []:
        if j.get("is_realized") is False or (j.get("transaction_date") or "")[:7] not in window:
            continue
        hit = _INVOX_IR_RE.search(str(j.get("memo") or "")) or next(
            (r for r in (_INVOX_IR_RE.search(str(b.get("remark") or "")) for b in j.get("branches") or []) if r), None)
        ir = hit.group(1) if hit else None
        for b in j.get("branches") or []:
            c = b.get("creditor")
            if c and c.get("account_name") == "未払金":
                sub = c.get("sub_account_name") or c.get("trade_partner_name") or c.get("account_name")
                credits.setdefault((c["account_name"], sub), []).append(ir)
    for f in findings:
        if f.get("check") != "stale_subaccount" or f.get("side") != "貸方" or f.get("account_name") != "未払金":
            continue
        sub = f.get("sub_account_name")
        irs = credits.get((f["account_name"], f["account_name"] if sub == "(補助科目なし)" else sub))
        if not irs or any(i is None for i in irs):
            continue
        states = {i: (invox_ir.get(i) or {}).get("state") or "unknown" for i in irs}
        if all(st == "paid" for st in states.values()):
            plans = sorted({(invox_ir[i] or {}).get("plan_date") or "" for i in irs})
            f["severity"] = "C"
            f["invox_note"] = (f"invox上は支払済みです（メモの請求ID {len(states)}件、支払予定日 {plans[0]}"
                               + (f"〜{plans[-1]}" if plans[-1] != plans[0] else "") + "、出力済み。invoxの状態からの判定で、出金そのものは未確認）。"
                               "計上日と支払日のずれの可能性があります。MFの消込が済んでいるかは補助科目の残高で確かめてください")
        else:
            bad = sorted(f"{i}：{st}" for i, st in states.items() if st != "paid")
            f["invox_note"] = "invoxで支払済みと確かめられないものがあります（" + "・".join(bad[:3]) + "）"
    return findings


def _normalize_remark(text):
    """摘要の照合用に、空白・数字（「5月分」「2026/07」等の月替わりで変わる部分）を
    取り除いた文字列を返す。全角数字・全角空白も対象。"""
    if not text:
        return ""
    text = text.translate(str.maketrans("０１２３４５６７８９　", "0123456789 "))
    return re.sub(r"[\s0-9/\-\.:]", "", text)


def _prior_months(target_month, count):
    year, month_num = (int(x) for x in target_month.split("-"))
    months = []
    y, m = year, month_num
    for _ in range(count):
        m -= 1
        if m == 0:
            m = 12
            y -= 1
        months.append(f"{y:04d}-{m:02d}")
    return sorted(months)


def check_missing_subaccount(journals, target_month, lookback_months=2):
    """monthly-closing-checklist.mdの項目8の注記（2026-08-31、オーナーの指示）：
    定例取引の計上漏れ照合と同じ取引履歴を使って、「補助科目の付け忘れ」を拾う。

    照合キーは（科目名, 摘要を正規化したもの。摘要が無ければ取引先名）。対象月の
    行で補助科目が空のものについて、直近lookback_months分の同じキーの行が
    **1ヶ月以上存在し、かつ全て補助科目付き**（一貫して専用補助科目を使っていた）
    なら、入力漏れ候補（重要度B）として返す。過去に補助科目なしの計上が混在して
    いるキーは、運用が揺れているだけの可能性が高いので対象にしない。
    摘要も取引先名も無い行は照合のしようが無いので除外。`is_realized: false`の
    仕訳は`check_stale_subaccounts`と同じ理由で除外する。
    厳密な判定ではなく、月次チェックで人が確認する候補を出すためのヒューリスティック。"""
    prior_months = _prior_months(target_month, lookback_months)
    window = set(prior_months) | {target_month}

    # (account_name, key) -> {month: [sub_account_name or None, ...]}, and label/journal ids
    seen = {}
    labels = {}
    target_journal_ids = {}
    for journal in journals:
        if journal.get("is_realized") is False:
            continue
        month = (journal.get("transaction_date") or "")[:7]
        if month not in window:
            continue
        for branch in journal.get("branches", []) or []:
            remark = branch.get("remark") or ""
            for side in (branch.get("debitor"), branch.get("creditor")):
                if not side or not side.get("account_name"):
                    continue
                partner = side.get("trade_partner_name") or ""
                label = remark.strip() or partner.strip()
                key_text = _normalize_remark(remark) or partner.strip()
                if not key_text:
                    continue
                key = (side["account_name"], key_text)
                sub = side.get("sub_account_name") or None
                seen.setdefault(key, {}).setdefault(month, []).append(sub)
                labels.setdefault(key, label)
                if month == target_month and sub is None:
                    target_journal_ids.setdefault(key, [])
                    if journal.get("id") not in target_journal_ids[key]:
                        target_journal_ids[key].append(journal.get("id"))

    findings = []
    for key, by_month in seen.items():
        target_subs = by_month.get(target_month)
        if not target_subs or all(target_subs):
            continue  # 対象月に出現しない、または全て補助科目付き
        prior_present = [m for m in prior_months if m in by_month]
        if not prior_present:
            continue
        prior_subs = [sub for m in prior_present for sub in by_month[m]]
        if not all(prior_subs):
            continue  # 過去にも補助科目なしが混在＝運用が揺れているだけ
        account_name, _ = key
        findings.append({
            "check": "missing_subaccount",
            "severity": "B",
            "account_name": account_name,
            "key_label": labels[key],
            "journal_ids": target_journal_ids.get(key, []),
            "prior_sub_account_names": sorted(set(prior_subs)),
            "prior_months_present": prior_present,
        })
    findings.sort(key=lambda f: (f["account_name"], f["key_label"]))
    return findings


def check_upsider_billing_duplicate(journals, target_month):
    """UPSIDERの未払金は、カード利用明細のAPI連携により日々`postTransactionJournalize`
    （entered_by: JOURNAL_TYPE_NORMALまたはJOURNAL_TYPE_EXTERNAL）で計上されていく
    設計。これとは別に、UPSIDER宛の請求書（月次利用明細等）が「請求書取り込み」
    （invox等、entered_by: JOURNAL_TYPE_BILLING）経由でも計上されると、
    同じ支払いが二重に計上されてしまう。2026-08-27、株式会社サンプルFで実例が
    見つかったことを受けて追加（仕訳#2238、invox:IR2136686009、
    ツール費2,190,719円／未払金2,190,719円——UPSIDERの日々のカード利用明細で
    既に個別計上済みの金額が、invox経由でもう一度まとめて計上されていた）。
    サンプルAグループグループ全般で起こりうるため、全社共通の標準チェックとして追加。

    対象月のjournalsのうち、entered_byがJOURNAL_TYPE_BILLINGで、branchの
    debitor/creditorいずれかのtrade_partner_nameに"UPSIDER"を含むものを検出する。"""
    findings = []
    for journal in journals:
        transaction_date = journal.get("transaction_date") or ""
        if transaction_date[:7] != target_month:
            continue
        if journal.get("entered_by") != "JOURNAL_TYPE_BILLING":
            continue
        matched_entry = None
        for branch in journal.get("branches", []) or []:
            for side in ("debitor", "creditor"):
                entry = branch.get(side)
                if entry and entry.get("trade_partner_name") and "UPSIDER" in entry["trade_partner_name"]:
                    matched_entry = entry
                    break
            if matched_entry:
                break
        if matched_entry:
            findings.append({
                "check": "upsider_billing_duplicate",
                "severity": "A",
                "journal_id": journal.get("id"),
                "transaction_date": transaction_date,
                "account_name": matched_entry.get("account_name"),
                "value": matched_entry.get("value"),
                "memo": journal.get("memo", ""),
            })
    findings.sort(key=lambda f: f["transaction_date"])
    return findings


CROSS_ROUTE_ACCOUNTS = ("買掛金", "未払金", "未払費用")


def _route(journal):
    """仕訳の入力の経路。明細から登録したもの（transaction_id あり）は手入力と分ける。"""
    by = (journal.get("entered_by") or "").replace("JOURNAL_TYPE_", "")
    return by + ("+明細" if journal.get("transaction_id") else "")


def _who_key(s):
    import re
    import unicodedata
    s = (s or "").replace("㈱", "株式会社").replace("(株)", "株式会社").replace("（株）", "株式会社")
    s = unicodedata.normalize("NFKC", s)
    return re.sub(r"[\s・.,、。()（）]", "", s)


def check_cross_route_duplicate(journals, target_month, window_days=31,
                                accounts=CROSS_ROUTE_ACCOUNTS, same_month_only=False):
    """同じ相手・同じ金額の負債の計上（買掛金・未払金等の貸方）が、入力の経路の違う仕訳で2回入っていないか。
    手入力とCSV取り込み、手入力と請求書連携のように、別々の経路で同じ請求書を計上した二重計上を拾う。
    実例：買掛金で、手入力2件とCSV取り込み1件が同じ請求書を計上していた。
    相手は補助科目か取引先、金額は行ごとの税込、借方の科目も同じもの。片方が対象月に入り、日付の差が window_days 以内の組を挙げる。
    （借方の科目が違えば別の取引とみなす：同じ立替者の同額の立替〈ホテル代とヘアメイク代〉を拾わないため）
    誤検知を減らすため次のように絞っている（ある会社で、8月と9月の同額の組ばかり57件が誤検知になった）：
    - 両方に明細ID（transaction_id）があり互いに違うものは、別々の銀行・カード明細から立った別取引なので拾わない
    - same_month_only=True にすると、取引日の月が違う組は拾わない（毎月同額の定例請求を二重と見ないため）
    - 月またぎの組でも、同じ相手・金額が3か月以上に現れるものは毎月の定例請求として拾わない（1回きりの月またぎは拾う）
    - 1明細行は1組にしか使わない（日付順に最初の相手と組み、使った行は再び組まない。同じ仕訳の別の行は別に組める）
    - 期首残高の仕訳（JOURNAL_TYPE_OPENING）は対象にしない"""
    import datetime as _dt
    rows = []
    seen = set()
    for j in journals:
        jid = j.get("id")
        if jid in seen or j.get("is_realized") is False or j.get("entered_by") == "JOURNAL_TYPE_OPENING":
            continue
        seen.add(jid)
        date = (j.get("transaction_date") or "")[:10]
        if not date:
            continue
        for bi, b in enumerate(j.get("branches") or []):
            c = b.get("creditor") or {}
            if c.get("account_name") not in accounts:
                continue
            who = c.get("sub_account_name") or c.get("trade_partner_name")
            amount = int(c.get("value") or 0) + int(c.get("tax_value") or 0)
            if not who or amount <= 0:
                continue
            debit = (b.get("debitor") or {}).get("account_name")
            rows.append({"key": (c["account_name"], _who_key(who), amount, debit), "who": who, "date": date,
                         "journal_id": jid, "line": (jid, bi), "transaction_id": j.get("transaction_id") or "", "number": j.get("number"), "route": _route(j),
                         "account_name": c["account_name"], "value": amount})
    groups = {}
    for r in rows:
        groups.setdefault(r["key"], []).append(r)
    findings, reported = [], set()
    used = set()
    # 同じ（科目・相手・金額・借方）が3か月以上に現れるものは毎月の定例請求とみなす
    months_by_key = {}
    for r in rows:
        months_by_key.setdefault(r["key"], set()).add(r["date"][:7])
    for key, items in groups.items():
        items.sort(key=lambda r: r["date"])
        for i, a in enumerate(items):
            for b in items[i + 1:]:
                if a["route"] == b["route"] or a["journal_id"] == b["journal_id"]:
                    continue
                if a["line"] in used or b["line"] in used:
                    continue
                if a["transaction_id"] and b["transaction_id"] and a["transaction_id"] != b["transaction_id"]:
                    continue
                if same_month_only and a["date"][:7] != b["date"][:7]:
                    continue
                # 月またぎの組は、同じ相手・金額が他の月にも計上されている（3か月以上）なら定例請求として拾わない
                if a["date"][:7] != b["date"][:7] and len(months_by_key[key]) >= 3:
                    continue
                if a["date"][:7] != target_month and b["date"][:7] != target_month:
                    continue
                gap = (_dt.date.fromisoformat(b["date"]) - _dt.date.fromisoformat(a["date"])).days
                if gap > window_days:
                    continue
                pair = (key, a["journal_id"], b["journal_id"])
                if pair in reported:
                    continue
                reported.add(pair)
                used.update((a["line"], b["line"]))
                findings.append({
                    "check": "cross_route_duplicate", "severity": "A",
                    "transaction_date": b["date"], "account_name": a["account_name"],
                    "who": a["who"], "value": a["value"], "entries": [a, b],
                })
    findings.sort(key=lambda f: (f["transaction_date"], -f["value"]))
    return findings


def check_prepaid_expense_amortization_missing(journals, target_month):
    """前払費用の当月償却（貸方への振替）が漏れていないかを検出する。

    `monthly-closing-checklist.md`項目5「前払費用が振り替えられているか、または
    今後振り替える仕訳が入っているか」の機械チェック版。2026-08-27、オーナーの
    指示で全社共通の標準チェックに追加。

    厳密な残高追跡（sub_account単位での個々の契約の残存期間管理）はせず、
    渡されたjournals（対象月＋過去分）の範囲内で、対象月より前の月における
    「前払費用」勘定の借方合計（新規計上）から貸方合計（償却済み）を差し引いた
    簡易的な期首残高を求め、これが正（＝まだ償却されていない残高がある）にも
    関わらず、対象月に「前払費用」の貸方（償却）エントリが一件も無い場合に
    B判定で報告する。

    簡易判定のため、`journals`に含まれない、より過去の期間（取得ウィンドウ外）
    の残高は見えない点に注意。また前払費用に補助科目が付いていない運用の会社が
    多いため、勘定科目全体（「前払費用」という科目名）を対象にしており、
    個別の契約ごとの過不足までは判定しない。"""
    debit_before = 0
    credit_before = 0
    debit_target = 0
    credit_target = 0
    for journal in journals:
        transaction_date = journal.get("transaction_date") or ""
        month = transaction_date[:7]
        if month > target_month:
            continue
        for branch in journal.get("branches", []) or []:
            for side in ("debitor", "creditor"):
                entry = branch.get(side)
                if not entry or entry.get("account_name") != "前払費用":
                    continue
                value = entry.get("value") or 0
                if month < target_month:
                    if side == "debitor":
                        debit_before += value
                    else:
                        credit_before += value
                elif month == target_month:
                    if side == "debitor":
                        debit_target += value
                    else:
                        credit_target += value

    opening_balance = debit_before - credit_before
    findings = []
    if opening_balance > 0 and credit_target == 0:
        findings.append({
            "check": "prepaid_expense_amortization_missing",
            "severity": "B",
            "target_month": target_month,
            "opening_balance": opening_balance,
            "debit_this_month": debit_target,
            "credit_this_month": credit_target,
        })
    return findings


_SEVERITY_LABELS = {"A": "要確認", "B": "確認推奨", "C": "参考"}


# 法人格の表記（長いものから消す。「医療法人社団」を「医療法人」より先に）
_PARTNER_FORMS = sorted(["株式会社", "有限会社", "合同会社", "合名会社", "合資会社", "一般社団法人", "一般財団法人",
                         "公益社団法人", "公益財団法人", "特定非営利活動法人", "NPO法人", "医療法人社団", "医療法人財団",
                         "医療法人", "社会福祉法人", "学校法人", "宗教法人", "税理士法人", "弁護士法人", "司法書士法人",
                         "行政書士法人", "社会保険労務士法人", "監査法人", "有限責任事業組合",
                         "(株)", "(有)", "(同)", "(名)", "(資)", "(医)", "(一社)", "(一財)", "(公社)", "(公財)", "(特非)"],
                        key=len, reverse=True)


class _PartnerNorm:
    """取引先の名寄せの正規化（NFKCの後、法人格と空白を除く）。登録時の名寄せ判定と同じ考え方。"""

    @staticmethod
    def normalize(name):
        import re
        import unicodedata
        s = unicodedata.normalize("NFKC", name or "")
        for w in _PARTNER_FORMS:
            s = s.replace(w, "")
        return re.sub(r"\s+", "", s)

    @staticmethod
    def normalize_invoice(number):
        import re
        import unicodedata
        return re.sub(r"[\s-]", "", unicodedata.normalize("NFKC", number or "")).upper()


def _partner_norm():
    return _PartnerNorm


def _partner_pair_reason(a, b, P):
    from difflib import SequenceMatcher
    na, nb = P.normalize(a.get("name")), P.normalize(b.get("name"))
    ia, ib = P.normalize_invoice(a.get("invoice_registration_number")), P.normalize_invoice(b.get("invoice_registration_number"))
    if ia and ia == ib:
        return "登録番号が同じ"
    if ia and ib:  # 両方に違う登録番号があれば別の事業者
        return None
    if na and na == nb:
        return "法人格と空白を除くと同じ名前"
    short, long_ = sorted((na, nb), key=len)
    if len(short) >= 4 and short in long_:  # 3字だと「リンク」が「ナレッジ・リンクス」に当たる（実測）
        return "片方の名前がもう片方に含まれる"
    if min(len(na), len(nb)) >= 4 and SequenceMatcher(None, na, nb).ratio() >= 0.85:
        return "名前がよく似ている"
    ka, kb = P.normalize(a.get("search_key")), P.normalize(b.get("search_key"))
    if len(ka) >= 4 and ka == kb:
        return "検索キー（読み）が同じ"
    return None


def check_similar_partners(partners, journals, target_month, known_safe_pairs=frozenset()):
    """取引先マスタに、同じ相手の二重登録の疑いがある組がないか。
    登録番号があれば確認なしで取引先を作る運用（journal-entry-quality.md）の事後の安全網。
    毎月同じ組が出続けないよう、どちらかが対象月の仕訳で使われている組だけを出す。
    同じ相手でないと確かめた組は config の partner_similar_known_safe（[取引先コード, 取引先コード] の並び）で外す。"""
    P = _partner_norm()
    used = set()
    for j in journals or []:
        if str(j.get("transaction_date") or "")[:7] != target_month:
            continue
        for b in j.get("branches") or []:
            for side in ("debitor", "creditor"):
                n = (b.get(side) or {}).get("trade_partner_name")
                if n:
                    used.add(n)
    live = [p for p in partners or [] if p.get("available", True) and p.get("name")]
    out = []
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            if a["name"] not in used and b["name"] not in used:
                continue
            if frozenset((a.get("code") or a["name"], b.get("code") or b["name"])) in known_safe_pairs:
                continue
            why = _partner_pair_reason(a, b, P)
            if why:
                out.append({"check": "similar_partners", "severity": "B", "names": [a["name"], b["name"]],
                            "codes": [a.get("code") or "", b.get("code") or ""], "reason": why})
    return out


def describe_finding(finding):
    """findingの種類に応じた簡潔な日本語説明を返す。"""
    check = finding["check"]
    if check == "duplicate":
        return "仕訳の重複候補"
    if check == "recurring_missing":
        return "定例仕訳の計上漏れ候補"
    if check in ("variance", "variance_new"):
        return f"勘定科目「{finding['account_name']}」の増減"
    if check == "negative_balance":
        return f"「{finding['account_name']}」のマイナス残高"
    if check == "carryover":
        return f"「{finding['account_name']}」の繰越のずれ（繰越もれの疑い）"
    if check == "stale_subaccount":
        return f"「{finding['account_name']}（{finding['sub_account_name']}）」の滞留候補"
    if check == "upsider_billing_duplicate":
        return "UPSIDER請求書取り込みによる二重計上候補"
    if check == "prepaid_expense_amortization_missing":
        return "前払費用の当月償却漏れ候補"
    if check == "cross_route_duplicate":
        return f"「{finding['account_name']}（{finding['who']}）」の経路違いの二重計上候補"
    if check == "missing_subaccount":
        return f"「{finding['account_name']}」の補助科目の付け忘れ候補"
    if check == "similar_partners":
        return f"取引先の二重登録の疑い（{finding['names'][0]}／{finding['names'][1]}）"
    if check == "profit_trend":
        return "営業赤字" if finding["current"] < 0 else "営業利益の大幅な減少"
    return check


def format_finding_detail(finding):
    """findingの詳細情報を、見出し下の説明文として整形する。"""
    check = finding["check"]
    if check == "duplicate":
        remarks = "、".join(finding["remarks"]) if finding["remarks"] else "(摘要なし)"
        journal_ids = ", ".join(str(i) for i in finding["journal_ids"])
        return (
            f"取引日：{finding['transaction_date']}\n"
            f"金額：{finding['value']}円\n"
            f"借方科目：{finding['debitor_account_name']}／貸方科目：{finding['creditor_account_name']}\n"
            f"仕訳ID：{journal_ids}\n"
            f"摘要：{remarks}\n\n"
            "理由：\n"
            "同一日付・同一金額・同一科目の組み合わせの仕訳が複数件登録されています。\n\n"
            "確認事項：\n"
            "二重登録になっていないか確認してください。"
        )
    if check == "recurring_missing":
        prior = "、".join(finding["prior_months_present"])
        return (
            f"借方科目：{finding['debitor_account_name']}\n"
            f"貸方科目：{finding['creditor_account_name']}\n"
            f"過去に発生していた月：{prior}\n\n"
            "理由：\n"
            "過去連続して発生していますが、対象月は該当する仕訳がありません。\n\n"
            "確認事項：\n"
            "計上漏れがないか確認してください。"
        )
    if check == "variance_new":
        return (
            f"当月：{finding['current_amount']}円\n"
            "過去平均：0円（過去実績なし）\n\n"
            "理由：\n"
            "過去に発生実績のない勘定科目に、当月新たに金額が発生しています。\n\n"
            "確認事項：\n"
            "計上区分・金額に誤りがないか確認してください。"
        )
    if check == "variance":
        pct = finding["variance_pct"] * 100
        return (
            f"当月：{finding['current_amount']}円\n"
            f"過去平均：{finding['historical_avg']:.0f}円\n"
            f"増減率：{pct:+.0f}%\n\n"
            "理由：\n"
            "過去平均から大きく乖離しています。\n\n"
            "確認事項：\n"
            "計上内容・金額に誤りがないか確認してください。"
        )
    if check == "negative_balance":
        return (
            f"科目：{finding['account_name']}\n"
            f"残高：{finding['closing_balance']}円\n\n"
            "理由：\n"
            "通常マイナスにならない科目がマイナス残高になっています。\n\n"
            "確認事項：\n"
            "消込先の誤りや二重計上・計上漏れがないか確認してください。"
        )
    if check == "carryover":
        return (
            f"科目：{finding['account_name']}\n"
            f"前期末の残高：{finding['prior_closing']:,}円\n"
            f"当期首の残高：{finding['current_opening']:,}円"
            f"（差 {finding['diff']:+,}円）\n\n"
            "理由：\n"
            "前期末の残高が当期首に反映されていません。"
            "マネーフォワードは会計期間を締めても、繰越処理をしないと"
            "翌期の期首残高が入りません。\n\n"
            "確認事項：\n"
            "①繰越をまだ行っていないか、②繰越の後に前期へ遡って仕訳を入れたか"
            "（この場合は繰越をやり直す）のどちらかです。"
            "前期の締めが終わっているなら、MFの画面で繰越を実行してください。"
        )
    if check == "stale_subaccount":
        return (
            f"科目：{finding['account_name']}（補助科目：{finding['sub_account_name']}）\n"
            f"直近{finding['lookback_months']}ヶ月、{finding['side']}側にしか出現していません\n\n"
            "理由：\n"
            "通常は計上（借方または貸方への発生）と消込（反対側での解消）が交互に発生するはずですが、"
            "この補助科目は片側にしか現れておらず、一度も消込されていない可能性があります。\n\n"
            "確認事項：\n"
            "通常の支払・入金サイトを超えて滞留していないか確認してください（簡易判定のため、"
            "サイトがまだ到来していないだけの正常なケースも含まれます）。"
            + (f"\n\ninvox照合：{finding['invox_note']}" if finding.get("invox_note") else "")
        )
    if check == "upsider_billing_duplicate":
        return (
            f"仕訳ID：{finding['journal_id']}\n"
            f"取引日：{finding['transaction_date']}\n"
            f"科目：{finding['account_name']}\n"
            f"金額：{finding['value']}円\n"
            f"仕訳メモ：{finding['memo'] or '(なし)'}\n\n"
            "理由：\n"
            "UPSIDERの未払金は、カード利用明細のAPI連携により日々個別に計上されていく設計です。"
            "この仕訳は「請求書取り込み」（invox等）経由でUPSIDER宛にまとめて計上されており、"
            "日々の個別計上と二重計上になっている可能性があります。\n\n"
            "確認事項：\n"
            "同じ支払いが日々のカード利用明細で既に個別計上されていないか確認し、"
            "二重計上であればこの仕訳を削除してください（マネフォAPIには削除機能が無いため、画面から削除）。"
        )
    if check == "prepaid_expense_amortization_missing":
        return (
            f"対象月時点の未償却残高（簡易集計）：{finding['opening_balance']}円\n"
            f"対象月の前払費用・借方（新規計上）：{finding['debit_this_month']}円\n"
            f"対象月の前払費用・貸方（償却）：{finding['credit_this_month']}円\n\n"
            "理由：\n"
            "前払費用に未償却残高があると見られますが、対象月に償却（貸方への振替）"
            "仕訳が見当たりません。\n\n"
            "確認事項：\n"
            "当月分の前払費用の振替仕訳が漏れていないか確認してください（簡易判定のため、"
            "取得ウィンドウ外の期間の残高は見えていない可能性がある点に注意）。"
        )
    if check == "cross_route_duplicate":
        entries = "\n".join(
            f"- No.{e['number']}（{e['date']}、{e['route']}）仕訳ID：{e['journal_id']}"
            for e in finding["entries"])
        return (
            f"相手：{finding['who']}\n"
            f"金額：{finding['value']:,}円（税込）\n"
            f"{entries}\n\n"
            "理由：\n"
            "同じ相手・同じ金額の計上が、入力の経路の違う仕訳（手入力とCSV取り込み等）で2回入っています。\n\n"
            "確認事項：\n"
            "元の請求書が1枚なら二重計上です。片方を画面から削除してもらう（取消仕訳で回避しない）。"
            "毎月同額の定額取引なら、別の月の分でないか日付と請求書番号を確かめてください。"
        )
    if check == "missing_subaccount":
        prior = "、".join(finding["prior_months_present"])
        subs = "、".join(finding["prior_sub_account_names"])
        journal_ids = ", ".join(str(i) for i in finding["journal_ids"])
        return (
            f"科目：{finding['account_name']}\n"
            f"摘要／取引先：{finding['key_label']}\n"
            f"対象月の仕訳ID（補助科目なし）：{journal_ids}\n"
            f"過去に使われていた補助科目：{subs}（{prior}）\n\n"
            "理由：\n"
            "同じ科目・摘要の仕訳が直近では一貫して補助科目付きで計上されていましたが、"
            "対象月は補助科目なしで計上されています。\n\n"
            "確認事項：\n"
            "補助科目の付け忘れでないか確認し、必要なら補助科目を付けてください。"
        )
    if check == "similar_partners":
        (a, b), (ca, cb) = finding["names"], finding["codes"]
        return (
            f"取引先：{a}（{ca}）／{b}（{cb}）\n"
            f"理由：{finding['reason']}\n\n"
            "確認事項：\n"
            "同じ相手なら、片方に寄せてもう片方を使わない設定にしてください（過去の仕訳は付け替えない）。"
            "別の相手なら、会社の設定 partner_similar_known_safe に取引先コードの組を足すと次から出ません。"
        )
    if check == "profit_trend":
        hist = "、".join(f"{m}：{v:,}円" for m, v in finding["history"])
        imp = "\n".join(f"- {n}：{p:,}円 → {c:,}円（利益への影響 {d:+,}円）"
                        for n, p, c, d in finding["impacts"])
        return (
            f"営業利益：{finding['previous_month']} {finding['previous']:,}円 → 当月 {finding['current']:,}円\n"
            f"直近の推移：{hist}\n\n"
            f"前月から利益への影響が大きい科目：\n{imp}\n\n"
            "確認事項：\n"
            "計上漏れ・見積り（精算書待ちの売上等）・期ズレでないかを確認し、"
            "事業の実態なら理由を一言添えて報告してください。"
        )
    return ""


def build_report(target_month, company_name, findings, errors=None):
    """findingsを重要度(A/B/C)ごとにグループ化し、Markdownレポート文字列を組み立てる。
    errorsは、個別のチェックがデータ取得等で失敗した際のエラーメッセージのリスト
    （run_monthly_checkが収集する）。指定があれば「実行時エラー」節を追加する。"""
    grouped = {"A": [], "B": [], "C": []}
    for finding in findings:
        grouped[finding["severity"]].append(finding)

    lines = [
        "# 月次経理チェック結果",
        "",
        f"対象会社：{company_name}",
        f"対象年月：{target_month}",
        "",
        "## サマリー",
        "",
        f"A：{len(grouped['A'])}件",
        f"B：{len(grouped['B'])}件",
        f"C：{len(grouped['C'])}件",
        "",
    ]

    if errors:
        lines.append("## 実行時エラー")
        lines.append("")
        lines.append("以下のチェックは実行できませんでした（エラー内容は各項目を参照）：")
        lines.append("")
        for error in errors:
            lines.append(f"- {error}")
        lines.append("")

    for severity in ("A", "B", "C"):
        items = grouped[severity]
        lines.append("---")
        lines.append("")
        lines.append(f"## {severity}：{_SEVERITY_LABELS[severity]}")
        lines.append("")
        for i, finding in enumerate(items, start=1):
            lines.append(f"### {i}. {describe_finding(finding)}")
            lines.append("")
            lines.append(format_finding_detail(finding))
            lines.append("")

    return "\n".join(lines)


def run_monthly_check(input_data, config=None):
    """組み立て済みの入力JSON（dict）を受け取り、4つのチェックを実行して
    Markdownレポート文字列を返す。データ種別ごとにtry/exceptで区切り、
    あるチェックの失敗が他のチェックを止めないようにする。
    fetch_errorsに記録済みのエラー（Claude側のデータ取得失敗）も、対応する
    チェックをスキップした上でレポートのエラー節に転記する。"""
    config = config or {}
    variance_threshold = config.get("variance_threshold", 0.30)
    recurring_min_months = config.get("recurring_min_months", 6)
    variance_history_months = config.get("variance_history_months", 6)
    variance_materiality_floor = config.get("variance_materiality_floor", 10000)
    variance_exempt_accounts = set(config.get("variance_exempt_accounts", []))
    duplicate_known_safe_pairs = {
        tuple(pair) for pair in config.get("duplicate_known_safe_pairs", [])
    }

    target_month = input_data["target_month"]
    company_name = input_data["company_name"]
    fetch_errors = input_data.get("fetch_errors") or {}

    findings = []
    errors = []

    stale_lookback_months = config.get("stale_lookback_months", 3)
    subaccount_lookback_months = config.get("subaccount_lookback_months", 2)

    if fetch_errors.get("journals"):
        errors.append(f"重複取引チェック・定例取引漏れチェック: {fetch_errors['journals']}")
        errors.append(f"BS科目の滞留チェック: {fetch_errors['journals']}")
        errors.append(f"UPSIDER請求書取り込み二重計上チェック: {fetch_errors['journals']}")
        errors.append(f"前払費用の当月償却漏れチェック: {fetch_errors['journals']}")
        errors.append(f"補助科目の付け忘れチェック: {fetch_errors['journals']}")
    else:
        try:
            journals = input_data.get("journals") or []
            lines = flatten_journal_branches(journals)
            target_lines = [l for l in lines if l["transaction_date"][:7] == target_month]
            findings += check_duplicates(target_lines, duplicate_known_safe_pairs)
            findings += check_recurring_missing(lines, target_month, recurring_min_months)
        except Exception as e:
            errors.append(f"重複取引チェック・定例取引漏れチェック: {e}")

        try:
            journals = input_data.get("journals") or []
            findings += check_missing_subaccount(
                journals, target_month, lookback_months=subaccount_lookback_months)
        except Exception as e:
            errors.append(f"補助科目の付け忘れチェック: {e}")

        try:
            journals = input_data.get("journals") or []
            stale = check_stale_subaccounts(journals, target_month, lookback_months=stale_lookback_months)
            findings += annotate_stale_with_invox(stale, journals, target_month, input_data.get("invox_ir") or {},
                                                  lookback_months=stale_lookback_months)
        except Exception as e:
            errors.append(f"BS科目の滞留チェック: {e}")

        try:
            journals = input_data.get("journals") or []
            findings += check_upsider_billing_duplicate(journals, target_month)
        except Exception as e:
            errors.append(f"UPSIDER請求書取り込み二重計上チェック: {e}")

        try:
            journals = input_data.get("journals") or []
            findings += check_cross_route_duplicate(journals, target_month)
        except Exception as e:
            errors.append(f"経路違いの二重計上チェック: {e}")

        try:
            journals = input_data.get("journals") or []
            findings += check_prepaid_expense_amortization_missing(journals, target_month)
        except Exception as e:
            errors.append(f"前払費用の当月償却漏れチェック: {e}")

    if fetch_errors.get("trade_partners"):
        errors.append(f"取引先の二重登録チェック: {fetch_errors['trade_partners']}")
    elif input_data.get("trade_partners") is not None and not fetch_errors.get("journals"):
        try:
            safe = {frozenset(p) for p in config.get("partner_similar_known_safe", []) if len(p) == 2}
            findings += check_similar_partners(input_data["trade_partners"], input_data.get("journals") or [],
                                               target_month, safe)
        except Exception as e:
            errors.append(f"取引先の二重登録チェック: {e}")

    if fetch_errors.get("trial_pl"):
        errors.append(f"勘定科目の増減チェック: {fetch_errors['trial_pl']}")
    else:
        try:
            pl_leaves_by_month = input_data.get("trial_pl_by_month") or {}
            findings += check_variance(
                pl_leaves_by_month, target_month, variance_threshold,
                variance_history_months, variance_materiality_floor,
                variance_exempt_accounts,
            )
        except Exception as e:
            errors.append(f"勘定科目の増減チェック: {e}")
        try:
            findings += check_profit_trend(
                input_data.get("trial_pl_totals_by_month") or {},
                input_data.get("trial_pl_by_month") or {}, target_month,
                drop_ratio=config.get("profit_drop_ratio", 0.5),
                materiality_floor=config.get("profit_drop_floor", 100000))
        except Exception as e:
            errors.append(f"損益の推移チェック: {e}")

    if fetch_errors.get("trial_bs"):
        errors.append(f"BS異常残高チェック: {fetch_errors['trial_bs']}")
    else:
        try:
            bs_leaves = input_data.get("trial_bs") or {}
            findings += check_negative_balance(bs_leaves)
        except Exception as e:
            errors.append(f"BS異常残高チェック: {e}")

    # 繰越のずれ。
    # 前期末のBSと当期首のBSの両方が入力にあるときだけ行う。
    # 入力の作り方は SKILL.md「繰越のずれチェックの入力」を参照。
    if input_data.get("trial_bs_prior_closing") and input_data.get("trial_bs_current_opening"):
        try:
            findings += check_carryover(
                input_data["trial_bs_prior_closing"],
                input_data["trial_bs_current_opening"],
                materiality_floor=config.get(
                    "carryover_materiality_floor", CARRYOVER_MATERIALITY_FLOOR),
            )
        except Exception as e:
            errors.append(f"繰越のずれチェック: {e}")

    report = build_report(target_month, company_name, findings, errors=errors)
    trend = build_profit_trend_section(
        input_data.get("trial_pl_totals_by_month") or {}, target_month)
    if trend:
        report = report.rstrip("\n") + "\n\n" + trend
    if not fetch_errors.get("journals") and not fetch_errors.get("trial_bs"):
        try:
            officer = build_officer_loan_section(
                input_data.get("journals") or [], input_data.get("trial_bs") or {}, target_month)
        except Exception as e:  # この節が壊れても他の結果は出す
            officer = f"## 役員との貸借\n\n集計に失敗しました（{e}）。"
        if officer:
            report = report.rstrip("\n") + "\n\n" + officer
    return report.rstrip("\n") + "\n"

