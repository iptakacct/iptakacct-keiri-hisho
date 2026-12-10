#!/usr/bin/env bash
# freee の無人処理（平日朝）。順に次を行い、最後に監視の結果を Slack に投稿する。
#   1. reconcile      未処理明細を既存の未決済取引へ消し込む（companies.json の auto_reconcile）
#   2. create-deals / create-transfers / ignore-zero
#                     確立パターンの明細の自動登録・口座振替・0円の無視（auto_create_deal 等）
#   3. rule-candidates（月曜のみ）自動登録ルールの新しい候補を投稿（承認後に rule-create で作る）
#   4. monitor        未処理明細の滞留・ファイルボックスの未添付証憑（確実な候補は自動で添付）・
#                     口座連携の異常を検知し、報告すべきものがある会社だけ投稿する
# どれも companies.json で有効にした会社だけ動く（既定は無効）。Slackへは報告しない処理は、失敗だけ通知する。
#
# 投稿先：会社エントリの notify_webhook_env（.env のキー名）があればそのWebhook、無ければ
#   GENERAL_SLACK_WEBHOOK_URL（全体通知チャンネル）。メンションは SLACK_MENTION_USER_ID（無ければなし）。
# 失敗時：全体通知チャンネルにメンション付きで通知（automation.md の型）。
# 使い方：freee-monitor.sh [--dry-run]（dry-run は投稿・書き込み・状態更新なし、予定と本文を標準出力へ）
# FORCE_WEEKLY=1 で曜日に関係なくルール候補を出せる（手元確認用）。
set -uo pipefail
export PYTHONIOENCODING=utf-8 PYTHONUTF8=1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd "$SKILL_DIR/../../.." && pwd)"
ENV_FILE="$REPO_ROOT/.claude/scripts/.env"
LOG_DIR="$SKILL_DIR/work"
LOG_FILE="$LOG_DIR/monitor-wrapper.log"
SLACK_USER_ID="${SLACK_MENTION_USER_ID:-}"
DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

mkdir -p "$LOG_DIR"
timestamp() { date '+%Y-%m-%d %H:%M:%S'; }
log() { echo "[$(timestamp)] $1" >> "$LOG_FILE"; }

# 二重起動防止（スリープ復帰時の同時起動などで同じ処理が並走すると二重起票になりうる）。
# 30分を過ぎたロックは異常終了の残骸とみなして引き継ぐ
LOCK_DIR="$LOG_DIR/monitor.lock"
if [ -d "$LOCK_DIR" ] && [ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +30 2>/dev/null)" ]; then
  rmdir "$LOCK_DIR" 2>/dev/null || true
fi
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  log "先行の実行が続いているため終了"
  exit 0
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null || true' EXIT

# メンション文字列（SLACK_MENTION_USER_ID が無ければ空）
mention() { [ -n "$SLACK_USER_ID" ] && printf '<@%s> ' "$SLACK_USER_ID" || true; }

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"; s="${s//\"/\\\"}"; s="${s//$'\r'/}"; s="${s//$'\t'/ }"; s="${s//$'\n'/\\n}"
  printf '%s' "$s"
}

# 引数: Webhook URL, 本文。成功なら0
# 日本語を含むJSONはコマンドライン引数で渡すと文字化けしうるため、一時ファイル経由で渡す
post_webhook() {
  local url="$1" message="$2" payload_file http_status
  payload_file="$(mktemp)"
  printf '{"text":"%s"}' "$(json_escape "$message")" > "$payload_file"
  http_status=$(curl -sS -o /dev/null -w "%{http_code}" -X POST \
    -H 'Content-type: application/json; charset=utf-8' --data-binary "@${payload_file}" \
    "$url" || echo "curl-failed")
  rm -f "$payload_file"
  [ "$http_status" = "200" ] && return 0
  log "ERROR: Webhook投稿失敗（$http_status）"
  return 1
}

if [ ! -f "$ENV_FILE" ]; then
  log "ERROR: .envが無いため投稿できません: $ENV_FILE"
  [ "$DRY_RUN" = 1 ] || exit 1
else
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  SLACK_USER_ID="${SLACK_MENTION_USER_ID:-$SLACK_USER_ID}"
fi

# 失敗通知など、全体通知チャンネルへの投稿
notify_general() {
  if [ -z "${GENERAL_SLACK_WEBHOOK_URL:-}" ]; then
    log "ERROR: GENERAL_SLACK_WEBHOOK_URLが.envに設定されていません"
    return 1
  fi
  post_webhook "$GENERAL_SLACK_WEBHOOK_URL" "$1"
}

log "開始：freee監視（dry_run=$DRY_RUN）"

# shellcheck disable=SC1091
source "$SKILL_DIR/lib/find_python.sh"
if ! PYTHON_BIN="$(find_python_bin)"; then
  log "ERROR: pythonが見つかりません"
  [ "$DRY_RUN" = 1 ] || notify_general "$(mention)freee監視が失敗しました（pythonが見つかりません）。" || true
  exit 1
fi

OUT_FILE="$(mktemp)"; ERR_FILE="$(mktemp)"
EXTRA=(); [ "$DRY_RUN" = 1 ] && EXTRA=(--dry-run)

# 会社別の通知先Webhook（notify_webhook_env）か、無ければ全体通知チャンネルへ投稿する。引数: .env のキー名, 本文
post_company() {
  local env_key="$1" message="$2" url=""
  if [ -n "$env_key" ]; then url="${!env_key:-}"; fi
  if [ -z "$url" ]; then url="${GENERAL_SLACK_WEBHOOK_URL:-}"; fi
  if [ -z "$url" ]; then
    log "ERROR: 投稿先のWebhookが未設定です（notify_webhook_env か GENERAL_SLACK_WEBHOOK_URL）"
    return 1
  fi
  post_webhook "$url" "$message"
}

STEP_FAIL=0  # 消込・自動登録・週次候補のどれかが失敗したら 1（後続は続けて、最後に異常終了にする）

# 監視の前に、未処理明細を既存の未決済取引へ消し込む（companies.json の auto_reconcile）。
# 消し込んだ明細は、続く監視の「未処理」から消える。Slackへは報告しない（失敗だけ通知する）。
RECON_ERR="$(mktemp)"
"$PYTHON_BIN" "$SKILL_DIR/lib/freee_cli.py" \
  --companies-json "$SKILL_DIR/companies.json" --repo-root "$REPO_ROOT" \
  reconcile ${EXTRA[@]+"${EXTRA[@]}"} > /dev/null 2> "$RECON_ERR"
RECON_RC=$?
cat "$RECON_ERR" >> "$LOG_FILE"
[ "$DRY_RUN" = 1 ] && { echo "--- reconcile"; cat "$RECON_ERR"; }
[ $RECON_RC -ne 0 ] && STEP_FAIL=1
if [ $RECON_RC -ne 0 ] && [ "$DRY_RUN" != 1 ]; then
  DETAIL="$(grep '^FAILURES:' "$RECON_ERR" | head -1)"
  notify_general "$(mention)【freee自動消込失敗】${DETAIL:-（詳細は .claude/skills/freee-api-post/work/monitor-wrapper.log）}" || true
fi
rm -f "$RECON_ERR"

# 消込のあと・監視の前に、確立パターンの明細の自動登録：
# create-deals（過去の実績が揃った明細を取引として登録）→ create-transfers（自社口座間の資金移動を口座振替に）
# → ignore-zero（0円の明細を無視）。companies.json の auto_create_deal／auto_create_transfer／auto_ignore_zero
# で有効にした会社だけ。dry-run のときは --execute を付けず予定だけ出す。Slackへは報告しない（失敗だけ通知。
# 通信断・5xx は一時的な失敗として通知しない）。
for AUTO_CMD in create-deals create-transfers ignore-zero; do
  AUTO_ERR="$(mktemp)"
  AUTO_EXEC=(--execute); [ "$DRY_RUN" = 1 ] && AUTO_EXEC=()
  "$PYTHON_BIN" "$SKILL_DIR/lib/freee_cli.py" \
    --companies-json "$SKILL_DIR/companies.json" --repo-root "$REPO_ROOT" \
    "$AUTO_CMD" ${AUTO_EXEC[@]+"${AUTO_EXEC[@]}"} > /dev/null 2> "$AUTO_ERR"
  AUTO_RC=$?
  cat "$AUTO_ERR" >> "$LOG_FILE"
  [ "$DRY_RUN" = 1 ] && { echo "--- $AUTO_CMD"; cat "$AUTO_ERR"; }
  [ $AUTO_RC -ne 0 ] && STEP_FAIL=1
  if [ $AUTO_RC -ne 0 ] && [ "$DRY_RUN" != 1 ]; then
    DETAIL="$(grep '^FAILURES:' "$AUTO_ERR" | head -1)"
    notify_general "$(mention)【freee自動登録失敗（${AUTO_CMD}）】${DETAIL:-（詳細は .claude/skills/freee-api-post/work/monitor-wrapper.log）}" || true
  fi
  rm -f "$AUTO_ERR"
done

# 月曜だけ、自動登録ルールの新しい候補を会社ごとに投稿する（rule-candidates --weekly）。
# 候補が無い月曜は何もしない。投稿できたら「出した」と覚える（書けなければ次の月曜にもう一度出る）。
# 承認（「全部OK」「3は除く」等）をもらったら、ターミナルで rule-create を流して作る（SKILL.md「自動登録ルールの学習」）。
# FORCE_WEEKLY=1 で曜日に関係なく動かせる（手元確認用）。
if [ "$(date +%u)" = 1 ] || [ "${FORCE_WEEKLY:-0}" = 1 ]; then
  # newline="" にしないと Windows の python は行末に CR を付け、会社名が一致しなくなる
  RULE_COMPANIES="$("$PYTHON_BIN" -c 'import json,sys
sys.stdout.reconfigure(newline="")
for c in json.load(open(sys.argv[1], encoding="utf-8"))["companies"]:
    if c.get("auto_post") is not False and (c.get("monitor") or {}).get("enabled", True):
        print(c.get("notify_webhook_env") or "-", c["name"], sep="\t")' "$SKILL_DIR/companies.json")"
  while IFS=$'\t' read -r hook_env company; do
    [ -n "$company" ] || continue
    [ "$hook_env" = "-" ] && hook_env=""
    RULE_OUT="$(mktemp)"; RULE_ERR="$(mktemp)"
    "$PYTHON_BIN" "$SKILL_DIR/lib/freee_cli.py" \
      --companies-json "$SKILL_DIR/companies.json" --repo-root "$REPO_ROOT" \
      rule-candidates "$company" --weekly --no-mark ${EXTRA[@]+"${EXTRA[@]}"} > "$RULE_OUT" 2> "$RULE_ERR"
    RULE_RC=$?
    cat "$RULE_ERR" >> "$LOG_FILE"
    if [ $RULE_RC -ne 0 ]; then
      STEP_FAIL=1
      [ "$DRY_RUN" = 1 ] && { echo "--- rule-candidates 失敗: $company"; cat "$RULE_ERR"; }
      [ "$DRY_RUN" = 1 ] || notify_general "$(mention)【freeeルール候補の作成失敗】${company}（詳細は .claude/skills/freee-api-post/work/monitor-wrapper.log）" || true
    elif [ -s "$RULE_OUT" ]; then
      RULE_TEXT="$(cat "$RULE_OUT")"
      if [ "$DRY_RUN" = 1 ]; then
        echo "--- rule-candidates ($company)"; echo "$RULE_TEXT"
      else
        RULE_FILE="$(grep -m1 '^候補ファイル：' "$RULE_OUT" | sed 's/^候補ファイル：//')"
        if post_company "$hook_env" "$(mention)【freeeルール候補】${company}
${RULE_TEXT}

承認する番号をターミナルでお伝えください（「全部OK」「3は除く」など。言い方は自由）。作る前に内容を表示して確かめます。"; then
          if [ -n "$RULE_FILE" ]; then
            "$PYTHON_BIN" "$SKILL_DIR/lib/freee_cli.py" --companies-json "$SKILL_DIR/companies.json" --repo-root "$REPO_ROOT" \
              rule-candidates-mark "$company" "$REPO_ROOT/$RULE_FILE" >> "$LOG_FILE" 2>&1 \
              || { STEP_FAIL=1; log "freee-rule-candidates の「出した」の記録に失敗（$company。次の月曜にもう一度出ます）"; }
          else
            STEP_FAIL=1
            log "freee-rule-candidates の候補ファイル名を読めませんでした（$company。次の月曜にもう一度出ます）"
          fi
        else
          STEP_FAIL=1
          log "freee-rule-candidates の投稿に失敗（$company。次の月曜にもう一度出ます）"
        fi
      fi
    fi
    rm -f "$RULE_OUT" "$RULE_ERR"
  done <<< "$RULE_COMPANIES"
fi
"$PYTHON_BIN" "$SKILL_DIR/lib/freee_cli.py" \
  --companies-json "$SKILL_DIR/companies.json" --repo-root "$REPO_ROOT" \
  monitor ${EXTRA[@]+"${EXTRA[@]}"} > "$OUT_FILE" 2> "$ERR_FILE"
RC=$?
cat "$ERR_FILE" >> "$LOG_FILE"

if [ "$DRY_RUN" = 1 ]; then
  echo "--- stderr"; cat "$ERR_FILE"; echo "--- reports (JSON lines)"; cat "$OUT_FILE"
  rm -f "$OUT_FILE" "$ERR_FILE"
  [ $STEP_FAIL -ne 0 ] && exit 1
  exit $RC
fi

POST_FAIL=0
# 1行1社のJSON（company / notify_webhook_env / text / auto_attached）を投稿する。
# 報告する本文が無く、証憑を自動で添付しただけの会社には、件数を1行だけ投稿する
while IFS= read -r line; do
  [ -n "$line" ] || continue
  ENV_KEY="$("$PYTHON_BIN" -c 'import json,sys; print(json.loads(sys.argv[1]).get("notify_webhook_env") or "")' "$line")"
  TEXT="$("$PYTHON_BIN" -c 'import json,sys; print(json.loads(sys.argv[1]).get("text") or "")' "$line")"
  ATTACHED="$("$PYTHON_BIN" -c 'import json,sys; print(json.loads(sys.argv[1]).get("auto_attached") or 0)' "$line")"
  COMPANY="$("$PYTHON_BIN" -c 'import json,sys; print(json.loads(sys.argv[1])["company"])' "$line")"
  if [ -n "$TEXT" ]; then
    MSG="$(mention)【freee監視】要確認があります
${TEXT}"
    [ "$ATTACHED" != "0" ] && MSG="${MSG}
（証憑 ${ATTACHED}件を自動で添付しました）"
  else
    MSG="${COMPANY}：証憑 ${ATTACHED}件を自動で添付しました"
  fi
  post_company "$ENV_KEY" "$MSG" || POST_FAIL=1
done < "$OUT_FILE"
rm -f "$OUT_FILE"

if [ $RC -ne 0 ]; then
  DETAIL="$(grep '^FAILURES:' "$ERR_FILE" | head -1)"
  notify_general "$(mention)【freee監視失敗】${DETAIL:-（詳細は .claude/skills/freee-api-post/work/monitor-wrapper.log）}" || true
fi
rm -f "$ERR_FILE"
if [ $RC -ne 0 ] || [ $POST_FAIL -ne 0 ] || [ $STEP_FAIL -ne 0 ]; then log "終了：異常（rc=$RC post_fail=$POST_FAIL step_fail=$STEP_FAIL）"; exit 1; fi
log "終了：正常"
exit 0
