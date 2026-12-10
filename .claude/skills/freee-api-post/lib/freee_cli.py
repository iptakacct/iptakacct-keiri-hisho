"""freee-api-post CLIエントリポイント。
Bashラッパースクリプトから呼ばれる薄いグルー層。ここに書くのは
「companies.jsonの引き当て」「ファイルパスの解決」「ログ書き込み」など
CLI固有のつなぎ役だけで、freee APIそのものとのやりとりはfreee_api.pyに任せる。"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta

import freee_api

# Windowsのコンソールコードページによっては日本語出力が文字化けするため、
# 明示的にUTF-8へ切り替える（.claude/hooks/guard.pyと同じ対処）。
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


class ConfigError(Exception):
    """companies.json関連の設定エラー。"""


def load_company_config(companies_json_path: str, company_key: str) -> dict:
    with open(companies_json_path, "r", encoding="utf-8") as f:
        config = json.load(f)
    for company in config["companies"]:
        if company["name"] == company_key or str(company["company_id"]) == company_key:
            return company
    raise ConfigError(f"companies.jsonに見つからない会社キー: {company_key}")


def resolve_path(repo_root: str, relative_path: str) -> str:
    return os.path.join(repo_root, relative_path)


def append_log(repo_root: str, instance: str, message: str) -> None:
    log_dir = os.path.join(repo_root, instance, "work")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "freee-api-post.log")
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(f"[{timestamp}] {message}\n")


def cmd_authorize_start(args: argparse.Namespace) -> int:
    company = load_company_config(args.companies_json, args.company_key)
    credentials_path = resolve_path(args.repo_root, company["credentials_path"])
    creds = freee_api.load_credentials(credentials_path)
    url = freee_api.build_authorize_url(creds["client_id"])
    print(f"以下のURLをブラウザで開き、事業所選択で必ず「{company['name']}」を選んでください。")
    print(url)
    print("表示された認可コードを freee-authorize-finish.sh に渡してください。")
    return 0


def cmd_authorize_finish(args: argparse.Namespace) -> int:
    company = load_company_config(args.companies_json, args.company_key)
    credentials_path = resolve_path(args.repo_root, company["credentials_path"])
    creds = freee_api.load_credentials(credentials_path)

    token_response = freee_api.exchange_code_for_token(
        creds["client_id"], creds["client_secret"], args.code
    )
    creds = freee_api.merge_token_response(creds, token_response)
    freee_api.save_credentials_atomic(credentials_path, creds)

    result = freee_api.api_call(
        creds["access_token"], company["company_id"], "GET", "/api/1/companies"
    )
    freee_api.verify_single_company(result["companies"], company["company_id"],
                                            company.get("ignored_company_ids"))

    append_log(args.repo_root, company["instance"],
               f"authorize-finish 成功: {company['name']}（company_id: {company['company_id']}）")
    print(f"認可成功：{company['name']}（company_id: {company['company_id']}）のみで疎通確認できました。")
    return 0


def cmd_healthcheck(args: argparse.Namespace) -> int:
    with open(args.companies_json, "r", encoding="utf-8") as f:
        config = json.load(f)
    failures = []
    for company in config["companies"]:
        credentials_path = resolve_path(args.repo_root, company["credentials_path"])
        try:
            token = freee_api.ensure_access_token(credentials_path)
            result = freee_api.api_call(token, company["company_id"], "GET", "/api/1/companies")
            # トークンが有効なだけでなく、そのトークンで見える事業所が対象1社だけであることまで
            # 毎回確かめる（authorize-finishと同じ検証）。想定外の事業所が混ざっていれば
            # FreeeApiErrorが送出され、下のexceptでNGとして記録される。
            freee_api.verify_single_company(result["companies"], company["company_id"],
                                            company.get("ignored_company_ids"))
            append_log(args.repo_root, company["instance"],
                       f"healthcheck OK: {company['name']}（company_id: {company['company_id']}）")
            print(f"OK: {company['name']}")
        except Exception as e:
            append_log(args.repo_root, company["instance"],
                       f"healthcheck NG: {company['name']}（company_id: {company['company_id']}）: {e}")
            print(f"NG: {company['name']}: {e}", file=sys.stderr)
            failures.append(f"{company['name']}（company_id: {company['company_id']}）: {e}")
    if failures:
        print("\n".join(failures))
        return 1
    return 0


def _fetch_paginated(token: int, company_id: int, path_with_query: str, key: str, limit: int = 100) -> list:
    """offset/limit ページングで全件取得する（読み取り専用）。"""
    items = []
    offset = 0
    sep = "&" if "?" in path_with_query else "?"
    while True:
        result = freee_api.api_call(
            token, company_id, "GET", f"{path_with_query}{sep}offset={offset}&limit={limit}")
        batch = result.get(key, []) or []
        items.extend(batch)
        if len(batch) < limit:
            break
        offset += limit
    return items


def monitor_options(company: dict) -> dict:
    """companies.json の会社エントリから監視の有効/無効を読む（任意項目 monitor）。
    {"enabled": 会社全体を監視するか, "receipts": ファイルボックスの未添付証憑を見るか}。
    項目が無ければ全て有効。"""
    mon = company.get("monitor") or {}
    return {"enabled": mon.get("enabled", True) is not False,
            "receipts": mon.get("receipts", True) is not False}


def _state_path(repo_root: str, instance: str) -> str:
    return os.path.join(repo_root, instance, "work", "freee-monitor-state.json")


def _load_state(path: str) -> dict:
    if not os.path.exists(path):
        return {"reported_txn_ids": [], "reported_receipt_ids": [], "known_patterns": []}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    state = dict(state)
    state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def cmd_monitor(args: argparse.Namespace) -> int:
    """フェーズ3：未処理明細・未添付証憑・口座連携の監視。仕訳の登録はしない。書き込むのは、確実な候補の証憑の
    取引への添付だけ（run_auto_attach。monitor.auto_attach: true の会社だけ付ける。auto_post: false の会社では付けない）。
    標準出力に、報告すべき会社ごとの本文を JSON 行（{"company", "notify_webhook_env", "text", "auto_attached_text"}）で
    出す。報告するものが無い会社は出力しない。--dry-run では状態ファイルを更新しない。"""
    import freee_monitor

    with open(args.companies_json, "r", encoding="utf-8") as f:
        config = json.load(f)
    start_date, end_date = freee_monitor.default_window(days=args.days)
    failures = []
    for company in config["companies"]:
        name = company["name"]
        company_id = company["company_id"]
        options = monitor_options(company)
        if not options["enabled"]:
            print(f"monitor: {name} → 監視対象外（companies.json の monitor.enabled=false）", file=sys.stderr)
            continue
        try:
            credentials_path = resolve_path(args.repo_root, company["credentials_path"])
            token = freee_api.ensure_access_token(credentials_path)
            txns = _fetch_paginated(token, company_id,
                                    f"/api/1/wallet_txns?start_date={start_date}&end_date={end_date}",
                                    "wallet_txns")
            # 取引は証憑の照合にしか使わない。証憑のチェックを止めた会社では取らない
            deals, receipts = [], []
            if options["receipts"]:
                # 証憑は後から上がるので、取引は証憑より長く遡って取る（8月のレシートを11月に上げる等）
                deal_start, _ = freee_monitor.default_window(days=max(args.days, args.deal_days))
                deals = _fetch_paginated(token, company_id,
                                         f"/api/1/deals?start_issue_date={deal_start}&end_issue_date={end_date}",
                                         "deals")
                receipts = _fetch_paginated(token, company_id,
                                            f"/api/1/receipts?start_date={start_date}&end_date={end_date}",
                                            "receipts")
            walletables = (freee_api.api_call(token, company_id, "GET", "/api/1/walletables")
                           .get("walletables") or [])

            state_path = _state_path(args.repo_root, company["instance"])
            state = _load_state(state_path)
            untreated = [t for t in txns if t.get("status") == freee_monitor.UNTREATED_STATUS]
            stale = freee_monitor.find_stale_untreated(untreated, min_days=args.min_days)
            new_patterns = freee_monitor.find_new_patterns(untreated, set(state.get("known_patterns") or []))
            unattached = freee_monitor.find_unattached_receipts(receipts, deals)
            auto = None
            if options["receipts"] and unattached and auto_attach_options(company):
                # 確実な候補（同じ日付・同じ金額の取引が1件だけで、証憑がまだ無い）は自動で添付する。
                # 付けた分は未添付から外れるので、通知の件数も減る
                auto = run_auto_attach(token, company, unattached, deals, state, repo_root=args.repo_root,
                                       dry_run=args.dry_run, read_limit=args.read_limit)
                unattached, state = auto["unattached"], auto["state"]
                for line in auto["notes"]:
                    print(f"attach: {name} {line}", file=sys.stderr)
                for e in auto["planned"]:
                    print(f"attach 予定: {name} 証憑{e['receipt_id']}（{e['date']} {e['amount']}円 {e['shop'] or ''}"
                          f"・{e['source']}）→ 取引{e['deal_id']}", file=sys.stderr)
            candidates = freee_monitor.match_receipt_candidates(unattached, deals)
            sync_issues = (freee_monitor.check_walletables_sync(walletables)
                           + freee_monitor.find_stalled_walletables(walletables, txns, max_days=args.stall_days))
            result = freee_monitor.build_company_report(
                name, stale, new_patterns, unattached, candidates, sync_issues, state)

            summary = (f"monitor: {name} 未処理{len(untreated)}件（滞留{len(stale)}件）"
                       f" 新パターン{len(new_patterns)}件"
                       + (f" 未添付証憑{len(unattached)}件（候補あり{len(candidates)}件）"
                          if options["receipts"] else " 未添付証憑=対象外")
                       + (f" 自動添付{len(auto['attached'])}件" + (f"（予定{len(auto['planned'])}件）"
                                                                 if args.dry_run else "")
                          if auto else "")
                       + f" 連携異常{len(sync_issues)}件"
                       f" → {'報告あり' if result['text'] else '報告なし'}")
            if not args.dry_run:
                _save_state(state_path, result["state"])
                append_log(args.repo_root, company["instance"], summary)
            print(summary, file=sys.stderr)
            attached_n = len(auto["attached"]) if auto else 0
            if result["text"] or attached_n:
                print(json.dumps({"company": name,
                                  "notify_webhook_env": company.get("notify_webhook_env"),
                                  "text": result["text"],
                                  "auto_attached": attached_n}, ensure_ascii=False))
            if auto and auto["errors"]:
                failures.append(f"{name}（company_id: {company_id}）: 証憑の自動添付に失敗 "
                                + "／".join(auto["errors"]))
        except Exception as e:
            if not args.dry_run:
                append_log(args.repo_root, company["instance"], f"monitor NG: {name}（company_id: {company_id}）: {e}")
            print(f"NG: {name}: {e}", file=sys.stderr)
            failures.append(f"{name}（company_id: {company_id}）: {e}")
    if failures:
        print("FAILURES: " + " / ".join(failures), file=sys.stderr)
        return 1
    return 0


def _attach_log_path(repo_root: str, instance: str) -> str:
    return os.path.join(repo_root, instance, "work", "freee-attach-log.jsonl")


def _append_attach_log(repo_root: str, instance: str, entry: dict) -> None:
    path = _attach_log_path(repo_root, instance)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **entry}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def attach_receipt(token: str, company_id: int, receipt_id: int, deal_id: int, *, execute: bool,
                   require_no_receipts: bool = False, expect: tuple = None) -> dict:
    """取引に証憑を1枚添付する（PUT /api/1/deals/{id}、本文は freee_receipts.build_attach_body）。
    取引と証憑をその場で読み直してから組み立てる。戻り値の status：
      planned＝試し実行（body 付き）／already＝既に付いている／excluded＝自動添付の条件から外れた（reason 付き）／
      attached＝付けて、読み直しで確かめた。
    読み直しで食い違えば freee_receipts.AttachError。"""
    import freee_receipts

    receipt = (freee_api.api_call(token, company_id, "GET", f"/api/1/receipts/{receipt_id}")
               .get("receipt") or {})
    if not receipt or receipt.get("status") in freee_receipts.SKIP_RECEIPT_STATUSES:
        raise freee_receipts.AttachError(f"証憑{receipt_id}が見つからない、または削除・無視済みです")
    deal = freee_api.api_call(token, company_id, "GET", f"/api/1/deals/{deal_id}").get("deal") or {}
    if not deal:
        raise freee_receipts.AttachError(f"取引{deal_id}が見つかりません")
    if expect is not None and freee_receipts.has_metadata(receipt):
        meta = receipt["receipt_metadatum"]
        if (str(meta.get("issue_date"))[:10], meta.get("amount")) != tuple(expect):
            # 照合のあとに証憑の日付・金額が直された。新しい値で次の回に照合し直す
            return {"status": "excluded", "deal": deal,
                    "reason": f"証憑{receipt_id}の日付・金額が照合時と違います（{meta.get('issue_date')} {meta.get('amount')}円）"}
    if expect is not None and (str(deal.get("issue_date"))[:10], deal.get("amount")) != tuple(expect):
        # 照合のあとに取引の日付・金額が変わった（画像を読んでいる間に直された等）。自動では付けない
        return {"status": "excluded", "deal": deal,
                "reason": f"取引{deal_id}の日付・金額が照合時と違います（{deal.get('issue_date')} {deal.get('amount')}円）"}
    current = freee_receipts.receipt_ids_of(deal)
    if receipt_id in current:
        return {"status": "already", "deal": deal}
    if require_no_receipts and current:
        return {"status": "excluded", "reason": f"取引{deal_id}には既に証憑{current}が付いています", "deal": deal}
    body = freee_receipts.build_attach_body(deal, company_id, receipt_id)
    if not execute:
        return {"status": "planned", "body": body, "deal": deal}
    freee_api.api_call(token, company_id, "PUT", f"/api/1/deals/{deal_id}", body)
    after = freee_api.api_call(token, company_id, "GET", f"/api/1/deals/{deal_id}").get("deal") or {}
    problems = freee_receipts.check_after_attach(deal, after, receipt_id)
    if problems:
        raise freee_receipts.AttachError(f"取引{deal_id}への証憑{receipt_id}の添付後の読み直しで食い違い："
                                         + "／".join(problems))
    return {"status": "attached", "deal": after}


def cmd_attach_receipt(args: argparse.Namespace) -> int:
    """ファイルボックスの証憑を取引に添付する。既定は試し実行（送る本文を出すだけ）。--execute で添付する。
    既に付いている別の証憑は残す。付けたあと読み直して確かめる。"""
    import freee_receipts

    company = load_company_config(args.companies_json, args.company_key)
    name, company_id = company["name"], company["company_id"]
    if company.get("auto_post") is False:
        print(f"attach-receipt: {name} は対象外です（auto_post: false）", file=sys.stderr)
        return 1
    token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
    try:
        result = attach_receipt(token, company_id, args.receipt_id, args.deal_id, execute=args.execute)
    except freee_receipts.AttachError as e:
        print(f"attach-receipt: {name} {e}", file=sys.stderr)
        if args.execute:
            _append_attach_log(args.repo_root, company["instance"],
                               {"company": name, "receipt_id": args.receipt_id, "deal_id": args.deal_id,
                                "result": "error", "error": str(e), "by": "manual"})
        return 1
    deal = result["deal"]
    head = (f"{name} 証憑{args.receipt_id} → 取引{args.deal_id}"
            f"（{deal.get('issue_date')} {deal.get('amount')}円）")
    if result["status"] == "already":
        print(f"{head}：既に添付されています")
        return 0
    if result["status"] == "planned":
        print(f"{head}：試し実行です。添付するには --execute を付けてください")
        print(json.dumps(result["body"], ensure_ascii=False, indent=2))
        return 0
    _append_attach_log(args.repo_root, company["instance"],
                       {"company": name, "receipt_id": args.receipt_id, "deal_id": args.deal_id,
                        "result": "attached", "by": "manual"})
    append_log(args.repo_root, company["instance"], f"attach-receipt: {head} を添付")
    print(f"{head}：添付しました（読み直しで確認済み）")
    return 0


def auto_attach_options(company: dict) -> bool:
    """監視で確実な候補の証憑を自動で添付するか。auto_post: false の会社では付けない。
    monitor.auto_attach: true で有効になる（既定は無効。有効にする前に --dry-run で予定を確かめる）。"""
    mon = company.get("monitor") or {}
    return company.get("auto_post") is not False and mon.get("auto_attach", False) is True


def _read_missing_receipts(token, company_id, unattached, reads, limit, reader=None) -> list:
    """日付・金額が空の未添付証憑の画像を落として読み、reads（証憑ID→読んだ値）に足す。
    読めなかったものは {"unreadable": True} として覚え、毎回読み直さない。claude -p が動かなかったものは覚えない
    （次の回にやり直す）。戻り値は読めなかった理由の一覧（ログ用）。"""
    import freee_receipts

    reader = reader or freee_receipts.read_receipt_image
    notes = []
    targets = [r for r in unattached
               if not freee_receipts.has_metadata(r) and str(r.get("id")) not in reads][:limit]
    for r in targets:
        rid = r.get("id")
        try:
            data, content_type = freee_api.api_download(token, company_id, f"/api/1/receipts/{rid}/download")
            got = reader(data, r.get("mime_type") or content_type)
        except (freee_api.FreeeApiError, freee_receipts.ReadError) as e:
            notes.append(f"証憑{rid}：読み取りを次の回にやり直します（{e}）")
            continue
        today = datetime.now().strftime("%Y-%m-%d")
        reads[str(rid)] = {**got, "read_at": today} if got else {"unreadable": True, "read_at": today}
    return notes


def run_auto_attach(token, company, unattached, deals, state, *, repo_root, dry_run, read_limit,
                    reader=None) -> dict:
    """監視の中で、確実な候補の証憑を自動で添付する。
    条件は freee_receipts.plan_auto_attach（同じ日付・同じ金額の取引がちょうど1件で、証憑がまだ無い）。
    戻り値：{"unattached"（付けた分を除いた未添付）, "attached"（付けた組）, "planned", "errors", "notes", "state"}"""
    import freee_receipts

    company_id = company["company_id"]
    reads = dict(state.get("receipt_reads") or {})
    notes = _read_missing_receipts(token, company_id, unattached, reads, read_limit, reader=reader)
    enriched = freee_receipts.enrich_with_reads(unattached, reads)
    plans = freee_receipts.plan_auto_attach(enriched, deals)
    attached, planned, errors = [], [], []
    for p in plans:
        rid, did = p["receipt"].get("id"), p["deal"].get("id")
        meta = p["receipt"].get("receipt_metadatum") or {}
        entry = {"company": company["name"], "receipt_id": rid, "deal_id": did, "by": "monitor",
                 "date": meta.get("issue_date"), "amount": meta.get("amount"),
                 "shop": meta.get("partner_name"), "source": p["receipt"].get("meta_source") or "freee"}
        if dry_run:
            planned.append(entry)
            continue
        try:
            result = attach_receipt(token, company_id, rid, did, execute=True, require_no_receipts=True,
                                    expect=(str(meta.get("issue_date"))[:10], meta.get("amount")))
        except (freee_receipts.AttachError, freee_api.FreeeApiError) as e:
            errors.append(f"証憑{rid}→取引{did}：{e}")
            _append_attach_log(repo_root, company["instance"], {**entry, "result": "error", "error": str(e)})
            continue
        if result["status"] in ("attached", "already"):
            attached.append(entry)
            _append_attach_log(repo_root, company["instance"], {**entry, "result": result["status"]})
        else:
            notes.append(f"証憑{rid}→取引{did}：{result.get('reason')}")
    done = {e["receipt_id"] for e in attached}
    new_state = dict(state)
    new_state["receipt_reads"] = reads
    return {"unattached": [r for r in enriched if r.get("id") not in done], "attached": attached,
            "planned": planned, "errors": errors, "notes": notes, "state": new_state}


def cmd_interest(args: argparse.Namespace) -> int:
    """預金利息の源泉振替（借方 法人税系／貸方 受取利息）を起票する。

    純額入金型の口座の利息取引を探し、まだ源泉分が計上されていない
    ものだけ振替伝票を1本ずつ登録する。総額入金型（同日・同口座に「国税」等の出金明細が
    ある口座）と、既に総額で計上済みの取引は対象外。--dry-run では登録しない。

    標準出力に、報告すべき会社ごとの本文を JSON 行（{"company", "notify_webhook_env", "text"}）で
    出す（freee-monitor と同じ形。報告するものが無い会社は出力しない）。"""
    import interest_withholding as iw

    with open(args.companies_json, "r", encoding="utf-8") as f:
        config = json.load(f)
    end_date = datetime.now().date()
    start_date = end_date - timedelta(days=args.days)
    failures = []
    for company in config["companies"]:
        name = company["name"]
        company_id = company["company_id"]
        # companies.json で auto_post: false の会社には、こちらから仕訳を書き込まない
        # （会計を他の担当者が見ている会社。監視・読み取りは対象のまま）
        if company.get("auto_post") is False:
            print(f"interest: {name} 対象外（auto_post: false）", file=sys.stderr)
            continue
        try:
            credentials_path = resolve_path(args.repo_root, company["credentials_path"])
            token = freee_api.ensure_access_token(credentials_path)
            accounts = (freee_api.api_call(token, company_id, "GET", "/api/1/account_items")
                        .get("account_items") or [])
            interest_id, _ = iw.find_account_id(accounts, (iw.INTEREST_ACCOUNT_NAME,))
            tax_id, tax_name = iw.find_account_id(accounts, iw.TAX_ACCOUNT_NAMES)
            if not interest_id or not tax_id:
                raise RuntimeError(f"科目が見つかりません（受取利息={interest_id} 法人税系={tax_id}）")
            tax_codes = (freee_api.api_call(token, company_id, "GET", "/api/1/taxes/codes")
                         .get("taxes") or [])
            exempt_code = iw.find_tax_code(tax_codes, iw.EXEMPT_TAX_NAME)
            if exempt_code is None:
                raise RuntimeError(f"税区分「{iw.EXEMPT_TAX_NAME}」が見つかりません")

            # account_item_id で受取利息の取引だけに絞る（取引数の多い会社で必須の高速化）
            deals = _fetch_paginated(token, company_id,
                                     f"/api/1/deals?account_item_id={interest_id}"
                                     f"&start_issue_date={start_date}&end_issue_date={end_date}"
                                     "&accruals=with", "deals")
            journals = _fetch_paginated(token, company_id,
                                        f"/api/1/manual_journals?start_issue_date={start_date}"
                                        f"&end_issue_date={end_date}", "manual_journals")
            txns = _fetch_paginated(token, company_id,
                                    f"/api/1/wallet_txns?start_date={start_date}&end_date={end_date}",
                                    "wallet_txns")

            item_id = iw.infer_item_id_from_history(deals, {interest_id}, {tax_id})
            if item_id is None:
                items = (freee_api.api_call(token, company_id, "GET", "/api/1/items").get("items") or [])
                item_id, _ = iw.find_item_id(items, iw.WITHHOLDING_ITEM_NAMES)
            result = iw.find_targets(deals, journals, txns, {interest_id}, {tax_id})

            registered = []
            for target in result["targets"]:
                payload = iw.build_journal_payload(company_id, target, interest_id, tax_id,
                                                   exempt_code, item_id)
                if args.dry_run:
                    registered.append({**target, "journal_id": "(dry-run)"})
                    continue
                created = freee_api.api_call(token, company_id, "POST", "/api/1/manual_journals", payload)
                journal_id = (created.get("manual_journal") or {}).get("id")
                registered.append({**target, "journal_id": journal_id})
                append_log(args.repo_root, company["instance"],
                           f"interest 起票: {name} {target['issue_date']} 入金{target['net']}円 → "
                           f"総額{target['gross']}円／源泉{target['withholding']}円"
                           f"（伝票id {journal_id}、対象取引 {target['deal_id']}、科目 {tax_name}）")
            attention = [s for s in result["excluded"] if s["reason"] in iw.ATTENTION_REASONS]

            summary = (f"interest: {name} 対象{len(result['targets'])}件"
                       f"（起票{len([r for r in registered if not args.dry_run])}件）"
                       f" 対象外{len(result['excluded'])}件 要確認{len(attention)}件")
            print(summary, file=sys.stderr)
            if not args.dry_run and not registered and not attention:
                append_log(args.repo_root, company["instance"], summary)
            text = iw.build_report(name, registered, attention)
            if text:
                print(json.dumps({"company": name,
                                  "notify_webhook_env": company.get("notify_webhook_env"),
                                  "text": text}, ensure_ascii=False))
        except Exception as e:
            if not args.dry_run:
                append_log(args.repo_root, company["instance"],
                           f"interest NG: {name}（company_id: {company_id}）: {e}")
            print(f"NG: {name}: {e}", file=sys.stderr)
            failures.append(f"{name}（company_id: {company_id}）: {e}")
    if failures:
        print("FAILURES: " + " / ".join(failures), file=sys.stderr)
        return 1
    return 0


def _payee_map_option(company: dict) -> dict:
    """auto_reconcile.payee_map（振込名義のキー→取引先ID）を、取引先IDを整数にそろえて読む。
    消込と明細からの自動登録で共有する（消込の他の設定が壊れていても自動登録を止めないため）。"""
    return {k: int(v) for k, v in ((company.get("auto_reconcile") or {}).get("payee_map") or {}).items()}


def reconcile_options(company: dict) -> dict:
    """companies.json の任意項目 auto_reconcile を読む（既定は無効）。
    {"enabled", "execute"（false の間は当てる予定だけログに出す）, "payee_map"（振込名義のキー→取引先ID）, "limit"}。
    auto_post: false の会社は設定があっても無効（こちらから書き込まない会社）。"""
    import freee_reconcile

    opt = company.get("auto_reconcile") or {}
    return {"enabled": opt.get("enabled") is True and company.get("auto_post") is not False,
            "execute": opt.get("execute") is True,
            "payee_map": _payee_map_option(company),
            "limit": int(opt.get("limit", freee_reconcile.DEFAULT_LIMIT))}


def _reconcile_log_path(repo_root: str, instance: str) -> str:
    return os.path.join(repo_root, instance, "work", "freee-reconcile-log.jsonl")


def _append_reconcile_log(repo_root: str, instance: str, entry: dict) -> None:
    path = _reconcile_log_path(repo_root, instance)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **entry}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _payment_matches(payment: dict, txn: dict, amount) -> bool:
    """取引の決済1件が、明細（口座の種類・口座ID・日付）と予定した金額に合うか。
    値が欠けていれば合わないとみなす（欠けた値どうしを一致と取り違えないため）。"""
    wid, date_, pid, pdate = txn.get("walletable_id"), txn.get("date"), payment.get("from_walletable_id"), payment.get("date")
    if wid is None or not date_ or pid is None or not pdate or amount is None or payment.get("amount") is None:
        return False
    wtype, ptype = txn.get("walletable_type"), payment.get("from_walletable_type")
    if wtype and ptype and wtype != ptype:
        return False
    return str(pid) == str(wid) and pdate == date_ and int(payment["amount"]) == int(amount)


def _verify_reconciled(token: str, company_id: int, plan: dict, *, require_payment: bool = False) -> list:
    """消込のあとに明細と取引を読み直し、想定と違う点を返す（空なら問題なし）。

    require_payment=True（409 で自分の消込か分からないとき）は、予定した取引の決済に、
    その明細の口座・日付のものがあるかも確かめる。明細が別の取引に当たり、予定した取引も
    別の入金で完済されている形を「済み」と取り違えないため。"""
    import freee_reconcile

    problems = []
    txn = (freee_api.api_call(token, company_id, "GET", f"/api/1/wallet_txns/{plan['txn']['id']}")
           .get("wallet_txn") or {})
    if txn.get("status") != freee_reconcile.SETTLED_STATUS:
        problems.append(f"明細{plan['txn']['id']}が消込済みになっていない（status={txn.get('status')}）")
    for d in plan["deals"]:
        deal = (freee_api.api_call(token, company_id, "GET", f"/api/1/deals/{d['deal_id']}")
                .get("deal") or {})
        if deal.get("due_amount") != 0:
            problems.append(f"取引{d['deal_id']}の残額が0になっていない（{deal.get('due_amount')}）")
        elif require_payment and not any(_payment_matches(p, plan["txn"], d.get("amount"))
                                         for p in deal.get("payments") or []):
            problems.append(f"取引{d['deal_id']}の決済に明細{plan['txn']['id']}の口座・日付・金額のものが無い")
    return problems


def cmd_reconcile(args: argparse.Namespace) -> int:
    """未処理の明細を、既にある未決済の取引へ消し込む。
    auto_reconcile.enabled の会社だけ。execute=false または --dry-run では書き込まず、当てる予定だけ出す。
    結果は <インスタンス>/work/freee-reconcile-log.jsonl に1件1行。Slackへは報告しない（失敗だけ通知する）。"""
    import freee_reconcile

    with open(args.companies_json, "r", encoding="utf-8") as f:
        config = json.load(f)
    end_date = datetime.now().date()
    txn_start = end_date - timedelta(days=args.days)
    history_start = end_date - timedelta(days=args.history_days)
    failures = []
    for company in config["companies"]:
        name = company["name"]
        company_id = company["company_id"]
        options = reconcile_options(company)
        if not options["enabled"]:
            print(f"reconcile: {name} 対象外", file=sys.stderr)
            continue
        write = options["execute"] and not args.dry_run
        try:
            token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
            txns = _fetch_paginated(token, company_id,
                                    f"/api/1/wallet_txns?start_date={history_start}&end_date={end_date}",
                                    "wallet_txns")
            unsettled = _fetch_paginated(token, company_id,
                                         f"/api/1/deals?status=unsettled&start_issue_date={history_start}"
                                         f"&end_issue_date={end_date}", "deals")
            settled = _fetch_paginated(token, company_id,
                                       f"/api/1/deals?status=settled&start_issue_date={history_start}"
                                       f"&end_issue_date={end_date}", "deals")
            payee_map = freee_reconcile.build_payee_map(txns, settled)
            payee_map.update(options["payee_map"])
            untreated = [t for t in txns if t.get("status") == freee_reconcile.UNTREATED_STATUS
                         and (t.get("date") or "") >= str(txn_start)]
            plans = freee_reconcile.plan_reconciles(untreated, unsettled, payee_map, limit=options["limit"])

            done, excluded, problems = 0, 0, []
            for plan in plans:
                t = plan["txn"]
                entry = {"company": name, "txn_id": t["id"], "date": t.get("date"), "amount": t.get("amount"),
                         "description": t.get("description"), "kind": plan["kind"], "deals": plan["deals"]}
                label = (f"{t.get('date')} {t.get('description')} {t.get('amount')}円 → 取引"
                         + "・".join(str(d["deal_id"]) for d in plan["deals"]) + f"（{plan['kind']}）")
                if not write:
                    print(f"reconcile 予定: {name} {label}", file=sys.stderr)
                    if not args.dry_run:
                        _append_reconcile_log(args.repo_root, company["instance"], {**entry, "result": "planned"})
                    continue
                if not plan.get("payee_resolved"):
                    # 振込名義が取引先に結びついていない（金額・向き・日付だけの一致）。書き込まず候補として残す
                    print(f"reconcile 候補（名義が取引先に未解決のため実行しない）: {name} {label}", file=sys.stderr)
                    _append_reconcile_log(args.repo_root, company["instance"], {**entry, "result": "candidate"})
                    continue
                body = {"company_id": company_id, "deals": plan["deals"]}
                try:
                    response = freee_api.api_call(token, company_id, "POST",
                                                  f"/api/1/wallet_txns/{t['id']}/reconcile", body,
                                                  company_query=False)
                except freee_api.FreeeApiError as e:
                    # 409＝明細が既に別の取引で消込済み、または取引が既に決済済み。失敗にしない
                    if str(e).startswith("HTTP 409"):
                        # 409 でも明細を読み直し、処理済みと確認できたときだけ「既に済み」とする
                        # 明細の状態だけでなく、予定した取引の残額が0になっているかも確かめる（別の取引に当たっていれば食い違い）
                        status = _txn_status(token, company_id, t["id"])
                        found409 = _verify_reconciled(token, company_id, plan, require_payment=True)
                        if status == SETTLED_STATUS_CODE and not found409:
                            excluded += 1
                            _append_reconcile_log(args.repo_root, company["instance"],
                                                  {**entry, "result": "excluded", "error": str(e)})
                        else:
                            _append_reconcile_log(args.repo_root, company["instance"],
                                                  {**entry, "result": "mismatch", "error": str(e), "status": status})
                            problems.append(f"明細{t['id']}が409だが予定した消込を確認できない（status={status}"
                                            + (f"／{'／'.join(found409)}" if found409 else "") + "）")
                        continue
                    raise
                found = _verify_reconciled(token, company_id, plan)
                _append_reconcile_log(args.repo_root, company["instance"],
                                      {**entry, "result": "mismatch" if found else "done",
                                       "response": response, "problems": found})
                if found:
                    problems.extend(found)
                else:
                    done += 1
                    print(f"reconcile 消込: {name} {label}", file=sys.stderr)

            summary = (f"reconcile: {name} 未処理{len(untreated)}件 予定{len(plans)}件"
                       f" 消込{done}件 既に済み{excluded}件"
                       + ("" if write else "（書き込みなし）"))
            print(summary, file=sys.stderr)
            if not args.dry_run:
                append_log(args.repo_root, company["instance"], summary)
            if problems:
                raise RuntimeError("消込後の読み直しで食い違い：" + "／".join(problems))
        except Exception as e:
            if not args.dry_run:
                append_log(args.repo_root, company["instance"],
                           f"reconcile NG: {name}（company_id: {company_id}）: {e}")
            print(f"NG: {name}: {e}", file=sys.stderr)
            failures.append(f"{name}（company_id: {company_id}）: {e}")
    if failures:
        print("FAILURES: " + " / ".join(failures), file=sys.stderr)
        return 1
    return 0


def cmd_reconcile_undo(args: argparse.Namespace) -> int:
    """消し込んだ明細を未消込に戻す（取引の決済も外れる）。手で呼ぶ取り消し用。"""
    company = load_company_config(args.companies_json, args.company_key)
    company_id = company["company_id"]
    token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
    freee_api.api_call(token, company_id, "POST", f"/api/1/wallet_txns/{args.txn_id}/reset",
                       {"company_id": company_id}, company_query=False)
    _append_reconcile_log(args.repo_root, company["instance"],
                          {"company": company["name"], "txn_id": args.txn_id, "result": "undone"})
    append_log(args.repo_root, company["instance"], f"reconcile 取り消し: {company['name']} 明細{args.txn_id}")
    print(f"{company['name']} 明細{args.txn_id} を未消込に戻しました")
    return 0


APPLY_RULES_BATCH = 1000  # POST /api/1/user_matchers/apply の wallet_txn_ids の上限


def cmd_apply_rules(args: argparse.Namespace) -> int:
    """自動登録ルールを、既に取り込み済みの未処理明細へまとめて当て直す（POST /api/1/user_matchers/apply）。
    ルールは同期時にしか当たらないため、ルールを作った・直した直後に手で呼ぶ。
    既定は対象を出すだけ。--execute で適用する。適用は非同期なので、明細を読み直して
    処理済みに変わった件数を数えてから報告する（呼んだ＝反映済みとはみなさない）。
    当たるルールが無い明細は黙って飛ばされるので、未処理のまま残った件数も出す。"""
    import time

    import freee_reconcile

    company = load_company_config(args.companies_json, args.company_key)
    name = company["name"]
    company_id = company["company_id"]
    # auto_post: false の会社には、こちらから仕訳を書き込まない（ルールの適用も取引を作る）
    if company.get("auto_post") is False:
        print(f"apply-rules: {name} は対象外です（auto_post: false）", file=sys.stderr)
        return 1
    token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
    end_date = datetime.now().date()
    start_date = end_date - timedelta(days=args.days)
    path = f"/api/1/wallet_txns?start_date={start_date}&end_date={end_date}"

    if args.wait < 0 or args.interval <= 0:
        print("apply-rules: --wait は0以上、--interval は1以上を指定してください", file=sys.stderr)
        return 2

    def statuses() -> dict:
        txns = _fetch_paginated(token, company_id, path, "wallet_txns")
        return {t["id"]: t.get("status") for t in txns}

    targets = sorted(i for i, s in statuses().items() if s == freee_reconcile.UNTREATED_STATUS)
    print(f"apply-rules: {name} 未処理の明細 {len(targets)}件（{start_date}〜{end_date}）")
    if not targets or not args.execute:
        if targets:
            print("適用するには --execute を付けてください")
        return 0

    for i in range(0, len(targets), APPLY_RULES_BATCH):
        batch = targets[i:i + APPLY_RULES_BATCH]
        freee_api.api_call(token, company_id, "POST", "/api/1/user_matchers/apply",
                           {"company_id": company_id, "wallet_txn_ids": batch}, company_query=False)
        append_log(args.repo_root, company["instance"],
                   f"apply-rules 依頼: {name} 明細{len(batch)}件（{i + len(batch)}/{len(targets)}件目まで）"
                   "に自動登録ルールの適用を依頼")

    # 非同期の反映を待つ。処理済みと数えるのは、読み直しで未処理以外の状態が見えた明細だけ
    # （一覧から消えた明細は反映を確かめられないので、未処理側に残す）。
    # 一度でも減ったあと、次の読み直しで変化が無ければ反映が終わったとみなす
    remaining = set(targets)
    waited = 0
    while remaining and waited < args.wait:
        time.sleep(args.interval)
        waited += args.interval
        current = statuses()
        now = {i for i in remaining
               if current.get(i, freee_reconcile.UNTREATED_STATUS) == freee_reconcile.UNTREATED_STATUS}
        if now == remaining and len(now) < len(targets):
            break
        remaining = now
    applied = len(targets) - len(remaining)
    summary = (f"apply-rules: {name} 適用を依頼{len(targets)}件 → 処理済みに変わった{applied}件"
               f"・未処理のまま{len(remaining)}件（当たるルールが無い、または反映待ち。{waited}秒待って確認）")
    append_log(args.repo_root, company["instance"], summary)
    print(summary)
    return 0


def _fetch_names(token, company_id) -> dict:
    """自動登録ルールは科目・税区分・口座・取引先を名前で受け取るので、ID→名前の表を作る。"""
    def get(path, key):
        return freee_api.api_call(token, company_id, "GET", path).get(key) or []
    return {
        "accounts": {a["id"]: a.get("name") for a in get("/api/1/account_items", "account_items")},
        "taxes": {t["code"]: t.get("name_ja") for t in get("/api/1/taxes/codes", "taxes")},
        "partners": {p["id"]: p.get("name") for p in _fetch_paginated(token, company_id, "/api/1/partners", "partners")},
        "items": {i["id"]: i.get("name") for i in get("/api/1/items", "items")},
        "sections": {s["id"]: s.get("name") for s in get("/api/1/sections", "sections")},
        "walletables": {w["id"]: w.get("name") for w in get("/api/1/walletables", "walletables")},
    }


def _fetch_rules(token, company_id) -> list:
    """自動登録ルールを全件取る（1回100件まで）。"""
    rules, offset = [], 0
    while True:
        batch = freee_api.api_call(token, company_id, "GET",
                                   f"/api/1/user_matchers?limit=100&offset={offset}").get("data") or []
        rules.extend(batch)
        if len(batch) < 100:
            return rules
        offset += 100


def _rule_candidates_path(repo_root: str, instance: str, day: str, weekly: bool = False) -> str:
    """週次は別のファイルにする（同じ日の手動実行で上書きされ、Slack の番号とずれないように。最終レビュー I2）。"""
    suffix = "-weekly" if weekly else ""
    return os.path.join(repo_root, instance, "work", f"freee-rule-candidates-{day}{suffix}.json")


def cmd_rule_candidates_mark(args: argparse.Namespace) -> int:
    """週次の候補を「出した」と状態に覚える（rule-candidates --weekly --no-mark のあと、Slackに投稿できてから呼ぶ）。
    書けなかった候補は覚えないので、次の月曜にもう一度出る。"""
    import freee_rule_learning as frl

    company = load_company_config(args.companies_json, args.company_key)
    with open(args.candidates_json, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("company") != company["name"]:
        print(f"rule-candidates-mark: 候補ファイルの会社（{data.get('company')}）が {company['name']} と違います", file=sys.stderr)
        return 1
    state_path = _state_path(args.repo_root, company["instance"])
    state = _load_state(state_path)
    frl.mark_shown(state, data["candidates"], data.get("date") or datetime.now().date().isoformat())
    _save_state(state_path, state)
    return 0


def cmd_rule_candidates(args: argparse.Namespace) -> int:
    """過去の明細→取引から、自動登録ルールの候補を番号付きで出す（読み取りのみ）。
    候補は <インスタンス>/work/freee-rule-candidates-<日付>.json に保存し、rule-create がその番号で作る。
    --weekly は、まだ出していない候補（と28日返事の無い候補を1回）だけを出し、状態ファイルに覚える。0件なら何も出さない。"""
    import freee_rule_learning as frl

    company = load_company_config(args.companies_json, args.company_key)
    name = company["name"]
    if company.get("auto_post") is False:
        print(f"rule-candidates: {name} は対象外です（auto_post: false）", file=sys.stderr)
        return 1
    company_id = company["company_id"]
    today = getattr(args, "today", None) or datetime.now().date().isoformat()
    end_date = datetime.fromisoformat(today).date()
    start_date = end_date - timedelta(days=args.days)
    token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
    txns = _fetch_paginated(token, company_id, f"/api/1/wallet_txns?start_date={start_date}&end_date={end_date}",
                            "wallet_txns")
    deals = _fetch_paginated(token, company_id, f"/api/1/deals?status=settled&start_issue_date={start_date}"
                                                f"&end_issue_date={end_date}", "deals")
    names = _fetch_names(token, company_id)
    risky = frl.load_risky_accounts(os.path.join(args.repo_root, ".claude", "hooks", "journal-risk-rules.json"))
    result = frl.build_candidates(frl.link_txns_to_deals(txns, deals), txns, _fetch_rules(token, company_id),
                                  risky, names)
    candidates = result["candidates"]

    state_path = _state_path(args.repo_root, company["instance"])
    state = _load_state(state_path)
    if args.weekly:
        candidates = frl.select_weekly(candidates, state, today)
        if not candidates:
            return 0
    print(frl.format_candidates(name, today, candidates, result["rejected"]))
    if args.dry_run:
        return 0
    path = _rule_candidates_path(args.repo_root, company["instance"], today, weekly=args.weekly)
    print(f"候補ファイル：{os.path.relpath(path, args.repo_root)}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"company": name, "date": today, "candidates": candidates, "rejected": result["rejected"]},
                  f, ensure_ascii=False, indent=2)
    if args.weekly and not getattr(args, "no_mark", False):
        frl.mark_shown(state, candidates, today)
        _save_state(state_path, state)
    append_log(args.repo_root, company["instance"],
               f"rule-candidates: {name} 候補{len(candidates)}件{'（週次）' if args.weekly else ''} → {path}")
    return 0


RULE_BODY_FIELDS = ("act", "active", "condition", "description", "entry_side_str", "priority", "walletable",
                    "account_item_name", "tax_name", "partner_name", "item_name", "section_name",
                    "qualified_invoice_setting", "deal_description", "min_amount", "max_amount",
                    "transfer_walletable", "suggest_tax_from_walletable_invoice", "card_label",
                    "division_tag_1_name", "division_tag_2_name", "division_tag_3_name", "default_tag_names")
RULES_MD_HEADING = "## freee 自動登録ルール（過去データから学習して作成）"


def _parse_numbers(text: str) -> set:
    return {int(x) for x in str(text).replace("、", ",").split(",") if x.strip()}


def _qualified_setting(cand: dict) -> str:
    tax = cand.get("tax_name") or ""
    if tax.startswith("対象外") or tax.startswith("非課") or tax.startswith("不課"):
        return "non_qualified"
    return "depends_on_partner" if cand.get("partner_name") else "qualified"


def _new_rule_body(cand: dict) -> dict:
    """候補から POST /api/1/user_matchers の本文を作る。priority は既存のルールに合わせて 0
    （実際の事業所の既存ルールはすべて 0 だった）。"""
    body = {"act": 1, "active": True, "condition": cand["condition"], "description": cand["text"],
            "entry_side_str": cand["entry_side"], "priority": 0, "walletable": cand["walletable_name"],
            "account_item_name": cand["account_item_name"], "tax_name": cand["tax_name"],
            "qualified_invoice_setting": _qualified_setting(cand)}
    for field in ("partner_name", "item_name", "section_name"):
        if cand.get(field):
            body[field] = cand[field]
    return body


def _covering_rule(rules: list, cand: dict):
    import freee_rule_learning as frl
    for r in rules:
        if (r.get("walletable") == cand["walletable_name"] and r.get("entry_side_str") == cand["entry_side"]
                and (r.get("description") == cand["text"]
                     or frl.matches(r.get("condition"), r.get("description"), cand["text"]))):
            return r
    return None


def _append_rules_md(repo_root: str, instance: str, rows: list) -> None:
    import freee_rule_learning as frl
    path = os.path.join(repo_root, instance, "context", "company", "accounting-rules.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            text = f.read()
    add = []
    if RULES_MD_HEADING not in text:
        add += ["", RULES_MD_HEADING, "",
                "`freee_cli.py rule-create` で作ったもの（オーナーの承認済み）。",
                "", "| 摘要（一致の仕方） | 口座 | 科目 | 税区分 | 取引先 | ルールID | 作成日 |", "|---|---|---|---|---|---|---|"]
    today = datetime.now().date().isoformat()
    for cand, rule_id in rows:
        label = frl.CONDITION_LABELS.get(cand["condition"], cand["condition"])
        add.append(f"| {cand['text']}（{label}） | {cand['walletable_name']} | {cand['account_item_name']} "
                   f"| {cand['tax_name']} | {cand.get('partner_name') or ''} | {rule_id} | {today} |")
    with open(path, "a", encoding="utf-8") as f:
        f.write(("\n" if text and not text.endswith("\n") else "") + "\n".join(add) + "\n")


def _create_one(token, company_id, n, c, rules, partners, done, created_keys, resolved_keys=None) -> list:
    """候補1件を作り、一覧で照合できたら done・created_keys に足す。作らない理由は表示して戻る。
    戻り値は、次の候補の重なり判定に使うルールの一覧（作ったら取り直したもの）。
    resolved_keys には、片づいた候補（作った・既にルールがある・推測ルールが既に変わっている）の key を足す。
    取引先が無い・作ったルールが見つからない候補は足さない（次の週次の候補にもう一度出すため）。"""
    if resolved_keys is None:
        resolved_keys = []
    if c["kind"] == "promote":
        current = next((r for r in rules if r.get("id") == c["rule_id"]), None)
        if not current or current.get("act") != 0:
            print(f"{n}. 推測ルール（ID {c['rule_id']}）が見つからないか、既に変わっているので作りません")
            resolved_keys.append(c["key"])
            return rules
        body = {k: current[k] for k in RULE_BODY_FIELDS if k in current}
        body["act"] = 1
        freee_api.api_call(token, company_id, "PUT", f"/api/1/user_matchers/{c['rule_id']}", body)
    else:
        if _covering_rule(rules, c):
            print(f"{n}. 既にルールがあるので作りません（「{c['text']}」）")
            resolved_keys.append(c["key"])
            return rules
        if c.get("partner_name") and c["partner_name"] not in partners:
            print(f"{n}. 取引先「{c['partner_name']}」が freee に無いので作りません")
            return rules
        freee_api.api_call(token, company_id, "POST", "/api/1/user_matchers", _new_rule_body(c))
    after = _fetch_rules(token, company_id)
    hit = next((r for r in after if r.get("act") == 1 and r.get("description") == c["text"]
                and r.get("walletable") == c["walletable_name"] and r.get("entry_side_str") == c["entry_side"]),
               None)
    if hit is None:
        print(f"{n}. 作ったはずのルールが一覧に見つかりません（「{c['text']}」）。freee の画面で確かめてください")
        return after
    done.append((c, hit["id"]))
    created_keys.append(c["key"])
    resolved_keys.append(c["key"])
    print(f"{n}. 作成しました（ルールID {hit['id']}）")
    return after


def cmd_rule_create(args: argparse.Namespace) -> int:
    """rule-candidates の候補ファイルから、承認された番号だけ自動登録ルールを作る。
    --execute が無ければ作る内容を出すだけ。作る直前に一覧を取り直し、既にあるもの・取引先が無いものは作らない。
    作ったら一覧で照合し、accounting-rules.md に追記、状態に created／excluded を書く。適用は apply-rules で別に行う。"""
    import freee_rule_learning as frl

    picks = [x for x in (args.only, args.exclude, args.all) if x]
    if len(picks) != 1:
        print("rule-create: --only・--except・--all のどれか1つを指定してください", file=sys.stderr)
        return 2
    company = load_company_config(args.companies_json, args.company_key)
    name = company["name"]
    if company.get("auto_post") is False:
        print(f"rule-create: {name} は対象外です（auto_post: false）", file=sys.stderr)
        return 1
    with open(args.candidates_json, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("company") != name:
        print(f"rule-create: 候補ファイルの会社（{data.get('company')}）が {name} と違います", file=sys.stderr)
        return 1
    numbered = list(enumerate(data["candidates"], 1))
    if args.only:
        wanted = _parse_numbers(args.only)
    elif args.exclude:
        wanted = {n for n, _ in numbered} - _parse_numbers(args.exclude)
    else:
        wanted = {n for n, _ in numbered}
    requested = _parse_numbers(args.only or args.exclude) if (args.only or args.exclude) else set()
    unknown = sorted(requested - {n for n, _ in numbered})
    if unknown:
        print(f"rule-create: 候補に無い番号です：{','.join(map(str, unknown))}（候補は1〜{len(numbered)}）",
              file=sys.stderr)
        return 2
    selected = [(n, c) for n, c in numbered if n in wanted]
    excluded = [c for n, c in numbered if n not in wanted]
    print(f"候補ファイル：{args.candidates_json}（{data.get('date')} の一覧）")

    for n, c in selected:
        kind = "推測→登録" if c["kind"] == "promote" else "新規"
        side = "入金" if c["entry_side"] == "income" else "出金"
        label = frl.CONDITION_LABELS.get(c["condition"], c["condition"])
        content = "／".join(x for x in (c["account_item_name"], c["tax_name"], c.get("partner_name")) if x)
        print(f"{n}. {kind} {side} {c['walletable_name']} 「{c['text']}」（{label}） → {content}")
    if not args.execute:
        print("作るには --execute を付けてください")
        return 0

    company_id = company["company_id"]
    token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
    rules = _fetch_rules(token, company_id)
    partners = {p.get("name") for p in _fetch_paginated(token, company_id, "/api/1/partners", "partners")}
    done, created_keys, failures, resolved_keys = [], [], [], []
    try:
        for n, c in selected:
            try:
                rules = _create_one(token, company_id, n, c, rules, partners, done, created_keys, resolved_keys)
            except freee_api.FreeeApiError as e:
                failures.append(n)
                print(f"{n}. 作成に失敗しました：{e}")
    finally:
        if done:
            _append_rules_md(args.repo_root, company["instance"], done)
        state_path = _state_path(args.repo_root, company["instance"])
        state = _load_state(state_path)
        frl.mark_status(state, created_keys, "created")
        frl.mark_status(state, [c["key"] for c in excluded], "excluded")
        _save_state(state_path, state)
        append_log(args.repo_root, company["instance"],
                   f"rule-create: {name} 作成{len(done)}件・除外{len(excluded)}件（{args.candidates_json}）")
    if failures:
        print(f"失敗 {len(failures)}件（{','.join(map(str, failures))}）。freee の画面か、もう一度 rule-create で確かめてください")
        return 1
    end_date = datetime.now().date()
    txns = _fetch_paginated(token, company_id, f"/api/1/wallet_txns?start_date={end_date - timedelta(days=args.days)}"
                                               f"&end_date={end_date}", "wallet_txns")
    untreated = sum(1 for t in txns if t.get("status") == 1)
    unresolved = [n for n, c in selected if c["key"] not in resolved_keys]
    if unresolved:
        print(f"{','.join(map(str, unresolved))} は作れなかった（取引先が無い等）ので、次の週次の候補にもう一度出ます")
    print(f"作成 {len(done)}件。未処理の明細 {untreated}件に当て直すには apply-rules {name} --execute")
    return 0


AUTO_POST_KEYS = {"deal": "auto_create_deal", "transfer": "auto_create_transfer", "ignore": "auto_ignore_zero"}
AUTO_POST_LOGS = {"deal": "freee-create-deal-log.jsonl", "transfer": "freee-transfer-log.jsonl",
                  "ignore": "freee-ignore-log.jsonl"}
SETTLED_STATUS_CODE = 2
IGNORED_STATUS_CODE = 3


def auto_post_options(company: dict, kind: str) -> dict:
    """companies.json の auto_create_deal／auto_create_transfer／auto_ignore_zero を読む（既定は無効）。
    {"enabled", "execute"（true と明記したときだけ書き込む。省略・false の間は予定だけ出す）, "limit"}。auto_post: false の会社は設定があっても無効。"""
    import freee_auto_post as fap

    opt = company.get(AUTO_POST_KEYS[kind]) or {}
    default_limit = fap.DEFAULT_TRANSFER_LIMIT if kind == "transfer" else fap.DEFAULT_LIMIT
    return {"enabled": opt.get("enabled") is True and company.get("auto_post") is not False,
            "execute": opt.get("execute") is True,
            "limit": int(opt.get("limit", default_limit))}


def _append_auto_log(repo_root: str, instance: str, kind: str, entry: dict) -> None:
    path = os.path.join(repo_root, instance, "work", AUTO_POST_LOGS[kind])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    entry = {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), **entry}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _txn_status(token, company_id, txn_id):
    return ((freee_api.api_call(token, company_id, "GET", f"/api/1/wallet_txns/{txn_id}").get("wallet_txn") or {})
            .get("status"))


def frl_risky(repo_root: str):
    import freee_rule_learning as frl

    return frl.load_risky_accounts(os.path.join(repo_root, ".claude", "hooks", "journal-risk-rules.json"))


def _auto_post_plan_text(kind: str, plan: dict):
    t = plan["txn"]
    base = {"txn_id": t["id"], "date": t.get("date"), "amount": t.get("amount"), "description": t.get("description")}
    if kind == "deal":
        b = plan["basis"]
        base.update(account=b["account"], tax=b["tax"], evidence=b["count"], body=plan["body"])
        text = (f"{t.get('date')} {t.get('description')} {t.get('amount')}円 → {b['account']}／{b['tax']}"
                f"（実績{b['count']}件、最後{b['last_date']}）")
    elif kind == "transfer":
        base.update(pair_txn_id=plan["pair"]["id"], body=plan["body"])
        text = (f"{t.get('date')} 口座{t.get('walletable_id')}→口座{plan['pair']['walletable_id']} "
                f"{t.get('amount')}円（出金明細{t['id']}・入金明細{plan['pair']['id']}）")
    else:
        text = f"{t.get('date')} {t.get('description')} 0円"
    return base, text


def cmd_auto_post(args: argparse.Namespace, kind: str) -> int:
    """明細の自動登録（kind: deal＝create_deal、transfer＝create_transfer、ignore＝0円を無視）。
    既定は dry-run（予定を出すだけ）。--execute で、設定 execute が true の会社に書き込む。
    登録後は明細を読み直して status を確かめる。一時的な失敗（通信・5xx）は FAILURES に出さない。"""
    import freee_auto_post as fap

    with open(args.companies_json, "r", encoding="utf-8") as f:
        config = json.load(f)
    today = datetime.now().date()
    failures = []
    label = {"deal": "create-deals", "transfer": "create-transfers", "ignore": "ignore-zero"}[kind]
    for company in config["companies"]:
        if args.company_key and args.company_key not in (company["name"], company.get("instance")):
            continue
        name, company_id, instance = company["name"], company["company_id"], company["instance"]
        options = auto_post_options(company, kind)
        if not options["enabled"]:
            print(f"{label}: {name} 対象外", file=sys.stderr)
            continue
        write = args.execute and options["execute"]
        try:
            token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
            history_start = today - timedelta(days=args.history_days)
            txns = _fetch_paginated(token, company_id,
                                    f"/api/1/wallet_txns?start_date={history_start}&end_date={today}", "wallet_txns")
            excluded = {}
            if kind == "deal":
                base = f"start_issue_date={history_start}&end_issue_date={today}"
                deals = _fetch_paginated(token, company_id, f"/api/1/deals?status=settled&{base}", "deals")
                # 未決済の取引は発生日の下限なしで取る（古い売掛・買掛を新規登録で二重にしないため）
                unsettled = _fetch_paginated(token, company_id, "/api/1/deals?status=unsettled", "deals")
                result = fap.plan_create_deals(txns, deals, _fetch_rules(token, company_id), unsettled,
                                               frl_risky(args.repo_root), _fetch_names(token, company_id), today,
                                               days=args.days, limit=options["limit"],
                                               payee_map=_payee_map_option(company))  # 消込と同じく取引先IDを整数にそろえる
                items, excluded = result["plans"], result["excluded"]
            elif kind == "transfer":
                transfers = _fetch_paginated(token, company_id, f"/api/1/transfers?start_date={history_start}"
                                                                f"&end_date={today}", "transfers")
                result = fap.plan_create_transfers(txns, fap.transfer_history(transfers), today, days=args.days,
                                                   limit=options["limit"])
                items, excluded = result["plans"], result["excluded"]
            else:
                items = [{"txn": t} for t in fap.plan_ignore_zero(txns, today, days=args.days)][:options["limit"]]
            done, problems = 0, []
            for plan in items:
                t = plan["txn"]
                entry, text = _auto_post_plan_text(kind, plan)
                entry["company"] = name
                if not write:
                    print(f"{label} 予定: {name} {text}", file=sys.stderr)
                    continue
                # 並行実行・手動処理との競合を避けるため、送る直前に未処理のままか読み直す
                if _txn_status(token, company_id, t["id"]) != 1:
                    _append_auto_log(args.repo_root, instance, kind,
                                     {**entry, "result": "excluded", "error": "未処理でなくなっていた"})
                    continue
                body = {"company_id": company_id, **(plan.get("body") or {})}
                action = {"deal": "create_deal", "transfer": "create_transfer", "ignore": "ignore"}[kind]
                try:
                    response = freee_api.api_call(token, company_id, "POST",
                                                  f"/api/1/wallet_txns/{t['id']}/{action}", body, company_query=False)
                except freee_api.FreeeApiError as e:
                    if str(e).startswith("HTTP 409"):
                        # 409 でも明細を読み直し、処理済みと確認できたときだけ失敗にしない
                        st = _txn_status(token, company_id, t["id"])
                        done_ok = st == (IGNORED_STATUS_CODE if kind == "ignore" else SETTLED_STATUS_CODE)
                        if kind == "transfer":
                            # 口座振替は出金側・入金側の両方が処理済みのときだけ「既に済み」
                            pst = _txn_status(token, company_id, plan["pair"]["id"])
                            done_ok = st == SETTLED_STATUS_CODE and pst == SETTLED_STATUS_CODE
                            st = f"出金側{st}・入金側{pst}"
                        if done_ok:
                            _append_auto_log(args.repo_root, instance, kind,
                                             {**entry, "result": "excluded", "error": str(e)})
                        else:
                            _append_auto_log(args.repo_root, instance, kind,
                                             {**entry, "result": "mismatch", "error": str(e), "status": st})
                            problems.append(f"明細{t['id']}が409だが処理済みを確認できない（status={st}）")
                        continue
                    raise
                status = _txn_status(token, company_id, t["id"])
                want = IGNORED_STATUS_CODE if kind == "ignore" else SETTLED_STATUS_CODE
                extra = {}
                ok = status == want
                if kind == "transfer":
                    # 入金側の明細も読み直し、処理済みでなければ成功にしない
                    pair_status = _txn_status(token, company_id, plan["pair"]["id"])
                    extra = {"pair_status": pair_status}
                    if pair_status != SETTLED_STATUS_CODE:
                        ok = False
                        problems.append(f"明細{t['id']}の入金側（明細{plan['pair']['id']}）が処理済みになっていない"
                                        f"（status={pair_status}）")
                        _append_auto_log(args.repo_root, instance, kind,
                                         {**entry, "result": "mismatch", "status": status,
                                          "response": response, **extra})
                        continue
                _append_auto_log(args.repo_root, instance, kind,
                                 {**entry, "result": "done" if ok else "mismatch", "status": status,
                                  "response": response, **extra})
                if ok:
                    done += 1
                    print(f"{label} 登録: {name} {text}", file=sys.stderr)
                else:
                    problems.append(f"明細{t['id']}が想定の状態になっていない（status={status}）")
            summary = (f"{label}: {name} 予定{len(items)}件 登録{done}件" + ("" if write else "（書き込みなし）")
                       + (" 見送り:" + "・".join(f"{k}{v}" for k, v in excluded.items()) if excluded else ""))
            print(summary, file=sys.stderr)
            if write:
                append_log(args.repo_root, instance, summary)
            if problems:
                raise RuntimeError("登録後の読み直しで食い違い：" + "／".join(problems))
        except Exception as e:
            if fap.is_transient(e):
                print(f"一時的な失敗のため通知しません: {name}: {e}", file=sys.stderr)
                if args.execute:
                    append_log(args.repo_root, instance, f"{label} 一時的な失敗: {name}: {e}")
                continue
            if args.execute:
                append_log(args.repo_root, instance, f"{label} NG: {name}（company_id: {company_id}）: {e}")
            print(f"NG: {name}: {e}", file=sys.stderr)
            failures.append(f"{name}（company_id: {company_id}）: {e}")
    if failures:
        print("FAILURES: " + " / ".join(failures), file=sys.stderr)
        return 1
    return 0


def cmd_create_deals(args):
    return cmd_auto_post(args, "deal")


def cmd_create_transfers(args):
    return cmd_auto_post(args, "transfer")


def cmd_ignore_zero(args):
    return cmd_auto_post(args, "ignore")


def _logged_txn_for(repo_root: str, company: dict, kind: str, ids_key: str, target_id: int):
    """自動登録のログから、response の ids_key に target_id を持つ行の明細IDを返す（無ければ None）。"""
    path = os.path.join(repo_root, company["instance"], "work", AUTO_POST_LOGS[kind])
    found = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("result") in ("done", "mismatch") and target_id in ((e.get("response") or {}).get(ids_key) or []):
                    found = e.get("txn_id")
    return found


def cmd_create_deals_undo(args: argparse.Namespace) -> int:
    """create-deals で登録した取引を削除して明細を未処理に戻す（DELETE /api/1/deals/{id}）。
    削除後に明細が未処理に戻っていなければ reset も呼ぶ。"""
    company = load_company_config(args.companies_json, args.company_key)
    company_id = company["company_id"]
    if company.get("auto_post") is False:
        print(f"create-deals-undo: {company['name']} は対象外です（auto_post: false）", file=sys.stderr)
        return 1
    # 自動登録のログにある取引だけ削除する（手入力の取引は消さない）
    logged = _logged_txn_for(args.repo_root, company, "deal", "deal_ids", args.deal_id)
    if logged is None:
        print(f"create-deals-undo: 取引{args.deal_id} は自動登録のログに無いので削除しません", file=sys.stderr)
        return 1
    token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
    freee_api.api_call(token, company_id, "DELETE", f"/api/1/deals/{args.deal_id}")
    status = _txn_status(token, company_id, logged) if logged else None
    if logged and status != 1:
        freee_api.api_call(token, company_id, "POST", f"/api/1/wallet_txns/{logged}/reset",
                           {"company_id": company_id}, company_query=False)
        status = _txn_status(token, company_id, logged)
    _append_auto_log(args.repo_root, company["instance"], "deal",
                     {"company": company["name"], "deal_id": args.deal_id, "txn_id": logged, "result": "undone",
                      "status": status})
    append_log(args.repo_root, company["instance"], f"create-deals 取り消し: {company['name']} 取引{args.deal_id}")
    print(f"{company['name']} 取引{args.deal_id} を削除しました（明細{logged} の状態: {status}）")
    return 0


def cmd_create_transfers_undo(args: argparse.Namespace) -> int:
    """create-transfers で登録した口座振替を削除する（DELETE /api/1/transfers/{id}）。明細が戻らなければ reconcile-undo。"""
    company = load_company_config(args.companies_json, args.company_key)
    company_id = company["company_id"]
    if company.get("auto_post") is False:
        print(f"create-transfers-undo: {company['name']} は対象外です（auto_post: false）", file=sys.stderr)
        return 1
    if _logged_txn_for(args.repo_root, company, "transfer", "transfer_ids", args.transfer_id) is None:
        print(f"create-transfers-undo: 振替{args.transfer_id} は自動登録のログに無いので削除しません", file=sys.stderr)
        return 1
    token = freee_api.ensure_access_token(resolve_path(args.repo_root, company["credentials_path"]))
    freee_api.api_call(token, company_id, "DELETE", f"/api/1/transfers/{args.transfer_id}")
    _append_auto_log(args.repo_root, company["instance"], "transfer",
                     {"company": company["name"], "transfer_id": args.transfer_id, "result": "undone"})
    append_log(args.repo_root, company["instance"], f"create-transfers 取り消し: {company['name']} 振替{args.transfer_id}")
    print(f"{company['name']} 振替{args.transfer_id} を削除しました。明細が未処理に戻らなければ reconcile-undo <会社> <明細ID>")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="freee-api-post CLI")
    parser.add_argument("--companies-json", required=True)
    parser.add_argument("--repo-root", required=True)
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("authorize-start")
    p_start.add_argument("company_key")
    p_start.set_defaults(func=cmd_authorize_start)

    p_finish = sub.add_parser("authorize-finish")
    p_finish.add_argument("company_key")
    p_finish.add_argument("code")
    p_finish.set_defaults(func=cmd_authorize_finish)

    p_health = sub.add_parser("healthcheck")
    p_health.set_defaults(func=cmd_healthcheck)

    p_monitor = sub.add_parser("monitor")
    p_monitor.add_argument("--dry-run", action="store_true", help="状態ファイル・ログを更新しない")
    p_monitor.add_argument("--days", type=int, default=90, help="取得期間（日数、既定90）")
    p_monitor.add_argument("--min-days", type=int, default=3, help="未処理明細を滞留とみなす日数（既定3）")
    p_monitor.add_argument("--stall-days", type=int, default=30,
                           help="API連携口座の最新明細がこの日数より古ければ連携停止の疑いとして報告（既定30）")
    p_monitor.add_argument("--deal-days", type=int, default=365,
                           help="証憑の照合に使う取引を遡る日数（既定365。証憑は後から上がるため）")
    p_monitor.add_argument("--read-limit", type=int, default=10,
                           help="1回の監視で画像を読む証憑の上限（既定10。日付・金額が空の証憑だけ）")
    p_monitor.set_defaults(func=cmd_monitor)

    p_attach = sub.add_parser("attach-receipt")
    p_attach.add_argument("company_key")
    p_attach.add_argument("receipt_id", type=int, help="ファイルボックスの証憑ID")
    p_attach.add_argument("deal_id", type=int, help="添付先の取引ID")
    p_attach.add_argument("--execute", action="store_true", help="添付する（無ければ送る本文を出すだけ）")
    p_attach.set_defaults(func=cmd_attach_receipt)

    p_interest = sub.add_parser("interest")
    p_interest.add_argument("--dry-run", action="store_true", help="登録・ログ書き込みをしない")
    p_interest.add_argument("--days", type=int, default=90, help="取得期間（日数、既定90）")
    p_interest.set_defaults(func=cmd_interest)

    p_reconcile = sub.add_parser("reconcile")
    p_reconcile.add_argument("--dry-run", action="store_true", help="書き込み・ログ書き込みをしない")
    p_reconcile.add_argument("--days", type=int, default=90, help="対象にする未処理明細の期間（日数、既定90）")
    p_reconcile.add_argument("--history-days", type=int, default=365,
                             help="未決済の取引と、振込名義の対応表を作る実績を遡る日数（既定365）")
    p_reconcile.set_defaults(func=cmd_reconcile)

    p_undo = sub.add_parser("reconcile-undo")
    p_undo.add_argument("company_key")
    p_undo.add_argument("txn_id", type=int)
    p_undo.set_defaults(func=cmd_reconcile_undo)

    p_apply = sub.add_parser("apply-rules")
    p_apply.add_argument("company_key")
    p_apply.add_argument("--execute", action="store_true", help="適用する（無ければ対象を出すだけ）")
    p_apply.add_argument("--days", type=int, default=90, help="対象にする未処理明細の期間（日数、既定90）")
    p_apply.add_argument("--wait", type=int, default=120, help="反映を待つ最大秒数（既定120）")
    p_apply.add_argument("--interval", type=int, default=10, help="読み直しの間隔（秒、既定10）")
    p_apply.set_defaults(func=cmd_apply_rules)

    p_cand = sub.add_parser("rule-candidates")
    p_cand.add_argument("company_key")
    p_cand.add_argument("--days", type=int, default=365, help="学習に使う過去の日数（既定365）")
    p_cand.add_argument("--weekly", action="store_true", help="まだ出していない候補だけ出し、状態ファイルに覚える")
    p_cand.add_argument("--no-mark", action="store_true", help="--weekly で「出した」と覚えない（rule-candidates-mark で後から覚える）")
    p_cand.add_argument("--dry-run", action="store_true", help="候補ファイル・状態・ログを書かない")
    p_cand.add_argument("--today", help=argparse.SUPPRESS)
    p_cand.set_defaults(func=cmd_rule_candidates)

    p_mark = sub.add_parser("rule-candidates-mark")
    p_mark.add_argument("company_key")
    p_mark.add_argument("candidates_json", help="rule-candidates が保存した候補ファイル")
    p_mark.set_defaults(func=cmd_rule_candidates_mark)

    p_create = sub.add_parser("rule-create")
    p_create.add_argument("company_key")
    p_create.add_argument("candidates_json", help="rule-candidates が保存した候補ファイル")
    p_create.add_argument("--only", help="作る番号（例 1,2,5）")
    p_create.add_argument("--except", dest="exclude", help="作らない番号（例 3）")
    p_create.add_argument("--all", action="store_true", help="全部作る")
    p_create.add_argument("--execute", action="store_true", help="作る（無ければ内容を出すだけ）")
    p_create.add_argument("--days", type=int, default=90, help="作成後に数える未処理明細の期間（日数、既定90）")
    p_create.set_defaults(func=cmd_rule_create)

    for cmd, func, helptext in (("create-deals", cmd_create_deals, "確立パターンの明細を取引として登録"),
                                ("create-transfers", cmd_create_transfers, "自社口座間の資金移動を口座振替として登録"),
                                ("ignore-zero", cmd_ignore_zero, "0円の明細を無視にする")):
        p_auto = sub.add_parser(cmd, help=helptext)
        p_auto.add_argument("company_key", nargs="?", help="会社名（省略で全社）")
        p_auto.add_argument("--execute", action="store_true", help="書き込む（無ければ予定を出すだけ）")
        p_auto.add_argument("--days", type=int, default=90, help="対象にする未処理明細の期間（日数、既定90）")
        p_auto.add_argument("--history-days", type=int, default=365, help="実績を遡る日数（既定365）")
        p_auto.set_defaults(func=func)

    p_dundo = sub.add_parser("create-deals-undo")
    p_dundo.add_argument("company_key")
    p_dundo.add_argument("deal_id", type=int)
    p_dundo.set_defaults(func=cmd_create_deals_undo)

    p_tundo = sub.add_parser("create-transfers-undo")
    p_tundo.add_argument("company_key")
    p_tundo.add_argument("transfer_id", type=int)
    p_tundo.set_defaults(func=cmd_create_transfers_undo)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
