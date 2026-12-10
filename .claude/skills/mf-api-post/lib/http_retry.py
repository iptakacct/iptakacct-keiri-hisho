"""HTTPの呼び出しの再試行の共通部品（2026-11-02、効率化レビュー C）。

MF会計（mf_api._request）だけが持っていた再試行を、freee・invox・MF請求書でも使えるようにする。
  - 読み取り（GET）：429（秒間制限）・5xx（一時的なサーバーエラー）・通信の途中切れ／応答なしをやり直す
  - 書き込み（GET以外）：429 だけやり直す。5xx と通信断は「サーバーが処理したか分からない」ので
    やり直さない（二重の登録・申請を作らない）
例外の形は変えない：やり直しても駄目なら、元の HTTPError・通信の例外をそのまま投げる
（各モジュールが今までどおり自分のエラーに包む）。
"""
from __future__ import annotations

import http.client
import time
import urllib.error
import urllib.request
from typing import Callable, Tuple

NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)
WAITS = (2, 5, 15)


def open_with_retry(build: Callable[[], urllib.request.Request], *, timeout: float,
                    retries: int = 3, sleep=time.sleep) -> Tuple[int, object, bytes]:
    """build() が作るリクエストを送り、(ステータス, ヘッダー, 本文) を返す。build は毎回新しく作る。"""
    for attempt in range(retries + 1):
        req = build()
        read_only = req.get_method().upper() == "GET"
        last_try = attempt >= retries
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                return (int(status) if isinstance(status, int) else 200,
                        getattr(resp, "headers", None), resp.read())
        except urllib.error.HTTPError as e:
            retryable = e.code == 429 or (read_only and 500 <= e.code < 600)
            if not retryable or last_try:
                raise
            e.close()
        except NETWORK_ERRORS:
            if not read_only or last_try:
                raise
        sleep(WAITS[min(attempt, len(WAITS) - 1)])
    raise AssertionError("ここには来ない")
