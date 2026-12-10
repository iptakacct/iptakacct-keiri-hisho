"""マネーフォワード クラウド会計API連携の共通ロジック（トークン管理・API呼び出し）。
複数社対応を前提に、認証情報ファイルのパスを都度引数で受け取る。"""
from __future__ import annotations
import base64
import hashlib
import http.client
import json
import os
import tempfile
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone

import mf_lock

AUTHORIZE_ENDPOINT = "https://api.biz.moneyforward.com/authorize"
TOKEN_ENDPOINT = "https://api.biz.moneyforward.com/token"
API_BASE = "https://api-accounting.moneyforward.com/api/v3"
REDIRECT_URI = "http://localhost:8765/callback"
# 読み取り専用のスコープだけを要求する（最小権限）。仕訳の登録・書き換えを自前APIで行う仕組みを
# 入れるときは、書き込み用スコープ（journal.write / transaction.write 等）を足して再認可する。
SCOPES = [
    "mfc/accounting/offices.read",
    "mfc/accounting/accounts.read",
    "mfc/accounting/taxes.read",
    "mfc/accounting/departments.read",
    "mfc/accounting/master.read",
    "mfc/accounting/report.read",
    "mfc/accounting/journal.read",
    "mfc/accounting/trade_partners.read",
    "mfc/accounting/transaction.read",
    "mfc/accounting/connected_account.read",
    "mfc/accounting/voucher.read",
]
SCOPE = " ".join(SCOPES)
REFRESH_BUFFER_MINUTES = 10
RETRY_STATUSES = (429, 500, 502, 503, 504)
RETRY_WAITS = (1.5, 3.0, 6.0)


class MfApiError(Exception):
    """マネーフォワードAPIとの通信・認証で発生したエラー。"""


class MfMaintenanceWindow(MfApiError):
    """MFの夜間メンテナンスの時間帯なので、問い合わせずに止めた。

    文面に `"status":"maintenance"` を含めるので、通知側はMFが503で返したメンテナンスと同じ扱い
    （続いても知らせない）にできる。
    """


MAINTENANCE_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mf-maintenance.json")
JST = timezone(timedelta(hours=9))


def in_maintenance_window(now: datetime | None = None, config_path: str | None = None) -> bool:
    """いまがMFの夜間メンテナンスの時間帯か（設定 mf-maintenance.json。無い・読めなければ False）。

    設定の例は mf-maintenance.example.json。環境変数 MF_MAINTENANCE_CHECK=0 で判定を止める
    （テストが夜中に走っても落ちないように）。
    """
    if now is None and os.environ.get("MF_MAINTENANCE_CHECK") == "0":
        return False
    try:
        with open(config_path or MAINTENANCE_CONFIG, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        now = (now or datetime.now(JST)).astimezone(JST)
        day = now.strftime("%Y-%m-%d")
        if cfg.get("from") and day < cfg["from"]:
            return False
        if cfg.get("until") and day > cfg["until"]:
            return False
        d = cfg.get("daily") or {}
        start = datetime.strptime(d["start"], "%H:%M").time()
        end = datetime.strptime(d["end"], "%H:%M").time()
        return start <= now.time().replace(tzinfo=None) < end
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _stop_if_maintenance() -> None:
    if in_maintenance_window():
        raise MfMaintenanceWindow(
            'HTTP 503: {"message":"Scheduled maintenance（MFの夜間メンテナンスの時間帯のため問い合わせていません）","status":"maintenance"}')


def load_credentials(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_credentials_atomic(path: str, data: dict) -> None:
    """認証情報を一時ファイルに書いてからリネームすることで、
    書き込み途中のクラッシュで内容が壊れる（refresh_tokenを失う）ことを防ぐ。"""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".mf_creds_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def token_needs_refresh(expires_at_iso: str, now: datetime | None = None) -> bool:
    """access_tokenの残り有効時間がREFRESH_BUFFER_MINUTES未満ならTrue。"""
    now = now or datetime.now(timezone.utc)
    expires_at = datetime.fromisoformat(expires_at_iso)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return (expires_at - now) < timedelta(minutes=REFRESH_BUFFER_MINUTES)


def build_authorize_url(client_id: str) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
    }
    return f"{AUTHORIZE_ENDPOINT}?{urllib.parse.urlencode(params)}"


def basic_auth_header(client_id: str, client_secret: str) -> str:
    """トークンエンドポイントのクライアント認証（HTTP Basic）用ヘッダー値を作る。
    freeeがclient_id/secretをPOSTボディに含める方式なのと異なり、
    マネーフォワードはBasic認証ヘッダーを要求する。"""
    raw = f"{client_id}:{client_secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _post_form(url: str, data: dict, auth_header: str) -> dict:
    _stop_if_maintenance()  # トークンの取得・更新も MF への問い合わせなので同じくよける
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Authorization", auth_header)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise MfApiError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')}") from e


def exchange_code_for_token(client_id: str, client_secret: str, code: str) -> dict:
    return _post_form(
        TOKEN_ENDPOINT,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
        },
        basic_auth_header(client_id, client_secret),
    )


def refresh_token_pair(client_id: str, client_secret: str, refresh_token: str) -> dict:
    return _post_form(
        TOKEN_ENDPOINT,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        basic_auth_header(client_id, client_secret),
    )


def merge_token_response(existing: dict, token_response: dict) -> dict:
    """トークンエンドポイントの応答を、既存の認証情報（client_id等）に上書きマージする。
    refresh_tokenが応答に含まれない場合は既存の値を維持する
    （両対応にする）。"""
    now = datetime.now(timezone.utc)
    expires_in = int(token_response["expires_in"])
    expires_at = now + timedelta(seconds=expires_in)
    merged = dict(existing)
    merged["access_token"] = token_response["access_token"]
    merged["refresh_token"] = token_response.get("refresh_token", existing.get("refresh_token"))
    merged["expires_at"] = expires_at.isoformat()
    return merged


def token_lock_name(credentials_path: str) -> str:
    """トークン更新のロック名。1ファイル＝1事業者なので、パスから決めれば事業者単位になる。
    呼び出し側に名前を渡させないことで、付け方のずれによる排他漏れを防ぐ。"""
    digest = hashlib.sha1(os.path.abspath(credentials_path).encode("utf-8")).hexdigest()[:12]
    return f"mf-token-{digest}"


# 実行中に401（トークン切れ）が返ったとき、更新してやり直すための対応表。
# ensure_access_token が返したトークン → 認証情報のパス、パス → いちばん新しいトークン。
_TOKEN_SOURCE: dict = {}
_TOKEN_LATEST: dict = {}


def _remember(credentials_path: str, token: str) -> str:
    _TOKEN_SOURCE[token] = credentials_path
    _TOKEN_LATEST[credentials_path] = token
    return token


def ensure_access_token(credentials_path: str, *, stale_token: str | None = None) -> str:
    """有効なaccess_tokenを返す。期限が近ければ更新してファイルに保存する。

    stale_token を渡すと、期限に関係なく「このトークンはもう効かない」とみなして更新する
    （APIが401を返したとき用。ファイルのトークンが既に別のものに替わっていれば、それを使う）。

    マネーフォワードはrefresh_tokenを使い捨てにする（更新のたびに新しい値が発行され、
    古い値はその場で消える）。同じ認証情報を使う処理が重なると後発は必ず
    `[A053305] ... does not exist.`（invalid_grant）になるので、二段で守る。
      1. 更新の前後だけ会社ごとのロックを取り、取ったらファイルを読み直す
         （待つ間に先客が更新していれば、それを使う）
      2. それでも失敗したらファイルを読み直し、値が変わっていれば勝った側に乗り換える。
         変わっていなければ本当の失効として投げる
    手順は共通部品 oauth_refresh に切り出してある。
    """
    import oauth_refresh
    token = oauth_refresh.refresh_if_needed(
        credentials_path, load=load_credentials, save=save_credentials_atomic,
        is_fresh=oauth_refresh.make_is_fresh(token_needs_refresh, stale_token),
        refresh=lambda c: refresh_token_pair(c["client_id"], c["client_secret"], c["refresh_token"]),
        merge=merge_token_response, lock_name=token_lock_name(credentials_path),
        errors=(MfApiError,), lock=mf_lock.company_lock)
    return _remember(credentials_path, token)


# 通信の途中切れ・応答なし（読み取りだけ再試行する）
NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)


def _request(access_token: str, path: str, *, retries: int = 3, sleep=time.sleep,
             retry_statuses=RETRY_STATUSES, retry_network: bool = True) -> dict:
    """MFのAPIをGETで1回呼ぶ。秒間制限（429）と一時的なサーバーエラー（5xx）、通信の途中切れだけ、間隔を空けて再試行する。

    MFは秒あたりの呼び出し数に上限があり、まとめて処理すると 429 が返る。
    呼び出し側が件数を気にせず使えるよう、ここで吸収する。恒久的なエラー（400・403等）は再試行しない。
    読み取りは何度再試行しても副作用が無いので、5xxも再試行してよい。

    401（トークン切れ）は、ensure_access_token で取ったトークンなら1回だけ更新してやり直す。
    """
    url = f"{API_BASE}{path}"
    last: Exception | None = None
    source = _TOKEN_SOURCE.get(access_token)
    if source:
        access_token = _TOKEN_LATEST.get(source, access_token)  # 実行中に更新済みなら新しい方を使う
    refreshed = False
    for attempt in range(retries + 1):
        _stop_if_maintenance()  # 各試行の直前に見る（メンテナンス開始時刻をまたぐ再試行でも送らない）
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {access_token}")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            last = MfApiError(f"HTTP {e.code}: {detail}")
            if e.code == 401 and source and not refreshed:
                refreshed = True
                access_token = ensure_access_token(source, stale_token=access_token)  # leak-scan:allow
                # 更新後の再送は一時的な失敗の再試行回数と無関係に、必ず1回行う（最後の試行でも諦めない）
                req = urllib.request.Request(url, method="GET")
                req.add_header("Authorization", f"Bearer {access_token}")
                try:
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        body = resp.read().decode("utf-8")
                        return json.loads(body) if body else {}
                except urllib.error.HTTPError as e2:
                    detail2 = e2.read().decode("utf-8", "replace")
                    last = MfApiError(f"HTTP {e2.code}: {detail2}")
                    if e2.code not in retry_statuses or attempt >= retries:
                        raise last from e2
                    sleep(RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)])
                    continue
                except NETWORK_ERRORS as e2:
                    if not retry_network or attempt >= retries:
                        raise
                    last = MfApiError(f"通信エラー: {type(e2).__name__}: {e2}")
                    sleep(RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)])
                    continue
            if e.code not in retry_statuses or attempt >= retries:
                raise last from e
            sleep(RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)])
        except NETWORK_ERRORS as e:
            if not retry_network or attempt >= retries:
                raise
            last = MfApiError(f"通信エラー: {type(e).__name__}: {e}")
            sleep(RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)])
    raise last  # ここには来ない（ループ内で必ず return か raise する）


def api_call(access_token: str, method: str, path: str, json_body: dict | None = None) -> dict:
    """読み取り専用（GETのみ）。書き込みは受け付けない。"""
    if method.upper() != "GET":
        raise MfApiError(
            f"書き込み（{method.upper()} {path}）は api_call では行えません。"
            "このスキルは読み取り専用です。"
        )
    return _request(access_token, path, retry_network=True)


def verify_single_office(office: dict, expected_office_id: str) -> None:
    """GET /offices の応答（接続中の1事業者のオブジェクト。code＝事業者コード）が
    想定の事業者か確かめる。"""
    code = office.get("code") if isinstance(office, dict) else None
    if code != expected_office_id:
        raise MfApiError(
            f"想定外の事業者に接続しています（期待: {expected_office_id}, 実際: {code}）。"
            "事業者選択をやり直してください。"
        )
