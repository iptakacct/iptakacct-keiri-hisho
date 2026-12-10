"""OAuth のトークン更新の共通部品（2026-11-02、効率化レビュー C）。

MF会計（mf_api）・MF請求書（請求/lib/mf_invoice_api）・freee（freee_api）・invox（invox_api）の4か所に、
同じ「ロックを取って読み直し → 更新 → 失敗したら読み直して勝った側に乗り換え → 一時ファイル経由で保存」が
別々に書かれていた（freee だけ乗り換えが無かった）。ここに1つにまとめ、各モジュールは自分の
更新の呼び出し（認証の方式が本文かBasicかで違う）・保存・ロック名を渡すだけにする。

refresh_token は4社とも使い捨て（更新のたびに新しい値になり、古い値はその場で消える）。
同じ認証情報を使う処理が重なると後発は必ず失敗するので、二段で守る
（.claude/rules/automation.md「使い捨て（ローテーションする）リフレッシュトークン」）。
  1. 更新の前後だけ認証情報ごとのロックを取り、取ったらファイルを読み直す
  2. それでも更新に失敗したらファイルを読み直し、refresh_token が変わっていれば勝った側に乗り換える。
     変わっていなければ本当の失効として、元の例外を投げる
"""
from __future__ import annotations

from typing import Callable, Optional, Tuple, Type

import mf_lock


def refresh_if_needed(credentials_path: str, *,
                      load: Callable[[str], dict],
                      save: Callable[[str, dict], None],
                      is_fresh: Callable[[dict], bool],
                      refresh: Callable[[dict], dict],
                      merge: Callable[[dict, dict], dict],
                      lock_name: str,
                      errors: Tuple[Type[BaseException], ...],
                      lock=None) -> str:
    """有効な access_token を返す。is_fresh が False のときだけ、ロックの中で更新して保存する。

    refresh(creds) はトークンエンドポイントの応答を返す。errors はその失敗として投げられる例外。"""
    creds = load(credentials_path)
    if is_fresh(creds):
        return creds["access_token"]
    with (lock or mf_lock.company_lock)(lock_name):
        creds = load(credentials_path)
        if is_fresh(creds):
            return creds["access_token"]  # 待つ間に先客が更新していた
        used = creds.get("refresh_token")
        try:
            resp = refresh(creds)
        except errors:
            latest = load(credentials_path)
            if latest.get("refresh_token") == used:
                raise  # 誰も更新していない＝本当に失効している
            if is_fresh(latest):
                return latest["access_token"]
            # 勝った側の結果も期限が近いなら、その新しい refresh_token で1回だけやり直す
            resp = refresh(latest)
            creds = latest
        creds = merge(creds, resp)
        save(credentials_path, creds)
        return creds["access_token"]


def make_is_fresh(needs_refresh: Callable[[str], bool], stale_token: Optional[str] = None):
    """期限が近くなければ有効。stale_token を渡すと、そのトークンは期限に関係なく無効とみなす（401のとき用）。"""
    def is_fresh(c: dict) -> bool:
        if not c.get("access_token") or not c.get("expires_at"):
            return False
        if stale_token is not None and c["access_token"] == stale_token:
            return False
        return not needs_refresh(c["expires_at"])
    return is_fresh
