# upstream 同期ログ

取り込み履歴と、汎用化できずに見送った変更の記録。新しいものを上に。

## 2026-12-10 upstream-sync その2（f9bc37bb..e745bc5b、4コミット）

**取り込み**
- `freee-api-post`：上流へ還元した際に上流で足した3点を戻した。消込の409は明細の状態に加えて予定した取引の残額が0かも確かめる／無視の409は無視済みのときだけ済み扱い（登録済みなら食い違い）／明細からの自動登録で消込候補を除くときの payee_map を消込と同じく取引先IDを整数にそろえる
- Codex・Copilotのレビューで足した：409のときは予定した取引の決済に、その明細の口座（種類・ID）・日付・金額のものがあるかも確かめる（欠けた値は一致とみなさない）／payee_map の読み取りを消込の他の設定から切り離す（消込の limit が壊れていても自動登録は止まらない）。上流にも同じ修正を入れた。テスト5件追加

**見送り**
- ルール・SKILL.md のメモリ参照（`[[...]]`）の付け替え：汎用版はメモリ参照を持たない
- `CLAUDE.md` の git add はパス指定：上流の運用（未コミットのクライアント作業が常にある）の決まり
- `mf-api-post/lib/test_mf_rules_ai_skill.py`：特定の会社のルールのテスト
- 上流の 0360ec6c のその他の変更：汎用版から還元したもので、こちらには既にある

## 2026-12-10 upstream-sync（3c46b56b..f9bc37bb、対象パスの変更は約250コミット・241ファイル）

rules → skills → hooks → テンプレート の順に区切って取り込み、区切りごとに leak-scan を通して commit した。

**取り込み**
- ルール：`automate-as-you-go.md` を新規（答えで進めた処理はその場で自動化）。`automation.md`（コネクタと長期トークン・最終行の印で判定・タスクを隠して起動・「最後まで終わったか」で追いかけ・Slackの4,000字分割と表）、`communication.md`（「（自動送信）」と書かない・依頼文にURLと手順・「OK」の一言・聞き済みか確かめる・クリップボードの一時ファイル）、`journal-entry-quality.md`（登録番号のある取引先は確認なしで作成・補助科目の新規作成）、`keiei-summary.md`、`mcp-connection.md`（MFの取得状態はAPIで読める・画面操作の手順書への案内）、`monthly-closing-checklist.md`（19 グループ間残高・20 請求書受領ツールの取り込み漏れ・21 取引先の二重登録）、`output-format.md`（Artifactの型・先方チャットを散らかさない・正常終了は短く・一時的な失敗は通知しない・材料の鮮度・freeeの方針をルール学習＋自動消込に更新）、`security.md`（外部AIに送ってよい範囲）
- `freee-api-post`：自動消込（reconcile）・明細からの自動登録（create-deals／create-transfers／ignore-zero）・ルール学習（rule-candidates／rule-create／apply-rules）・証憑の自動添付・画面手順書。書き込み系はすべて既定無効（`execute: true`・`auto_attach: true` を明記した会社だけ）
- `mf-api-post`（読み取り専用のまま）：401のときのトークン更新と再送・通信断の再試行（http_retry）・トークン更新の共通化（oauth_refresh）・メンテナンス時間帯の判定・`read` の複数パス・未実現仕訳の注意・画面手順書
- `mf-monthly-check`：取引先の二重登録・滞留候補とinvoxの突き合わせ・役員との貸借の節・期首仕訳の除外・経路違いの二重計上の絞り込み。`freee-monthly-check`：役員との貸借の節
- `invox-api`：二重取り込みの検出（invox_dup、通知は各インスタンス）・HTTP再試行とトークン更新の共通部品
- `daily-log`・`new-instance`、`long-task-notify.py`（自動化の癖のリマインド）、`テンプレート/CLAUDE.md`

**汎用版で上流と変えたもの（上流への還元候補）**
- Codex・Copilotのレビューで直した：自動登録3種の `execute` 省略時は予定のみ／MFの最後の試行で401のとき再送されない／高リスク科目は既定一覧を常に適用し、設定が壊れていれば止める／freee-monitor.sh が途中の工程の失敗を終了コードに反映しない／口座振替の入金側を確かめない・409を一律「済み」扱い／名義が取引先に結びつかない消込を自動実行していた（候補止まりに）／消込候補の明細を自動登録で除外できていなかった／給与の締日が複数あるとき1日分で「済み」／自動登録の実績に複数行の取引を数えていた
- 証憑の自動添付を既定無効に（上流は既定有効）
- → 2026-12-10 上流へ還元済み（ai-hisho 0360ec6c）。ただし「名義が取引先に結びつかない消込は候補止まり」は上流では入れない（上流は会社全体で金額が1件に決まる消込を本番で自動実行しており、月次チェックで拾える誤りは自動を優先する方針のため）。証憑の自動添付の既定も上流は有効のまま。還元の際に、409 の消込は予定した取引の残額まで確かめる・無視は無視済みのときだけ済み扱い・payee_map の取引先IDを整数にそろえる、も上流に足した（汎用版にも戻すとよい）

**既知の制約（未対応。上流も同じ）**
- 各 undo が既定でプレビューにならず、自動処理のログと照合しない
- 口座振替の POST 前に入金側の状態を確かめない／POST 成功後の確認がタイムアウトすると作成IDを記録できない
- 証憑の自動添付は日付・金額だけで照合し、GET→PUT の間の更新競合を防げない（既定無効なので、使う会社で dry-run を確かめてから）
- 名義未解決の消込候補が他の明細の候補枠を使う／給与の確認は締日ごとの金額までは照合しない／401 後の再送はメンテナンス判定を通らない

**見送り**
- `automation-systems.md`・`meeting-notes-systems.md`（上流の運用基盤の説明）、settings.json の SessionStart（申し送り基盤）、weekly-template-review.sh の印だけの変更
- freee_review・*-verify-done.sh など #要対応・✅ 基盤に依存するもの、mf-api-post の書き込み・自動登録・特定サービス専用モジュール、月次チェックの毎朝の自動実行（mf_monthly_auto／freee_monthly_run）、invox_dup の #要対応 連携
- 固有語を3つ leak-scan の語リストに追加（メールのドメイン・ローカル部）

**オーナー決定（2026-12-10）**
- 汎用版の想定利用者は「他の事務所の担当者が自分のPCに入れて使う」（オーナーが自分で担当する会社は上流でインスタンスを作る）。受け取る人はターミナルを使う前提
- ルール候補の承認は「週1回Webhookで投稿 → ターミナルで番号を伝える → rule-create」のまま
- 月次チェックの毎朝の自動実行・仕訳の案をSlackで承認する仕組みは、今は入れない（手で回す）

## 2026-10-26 upstream-sync（317de9b..3c46b56b、約200コミット。対象パスの変更90ファイル）

**取り込み**
- 共通ルール：`automation.md`（無人claude -p・--chrome・タスクスケジューラーの型・排他ロック・ローテーションするリフレッシュトークン・定期commitのパス限定）／`communication.md`（横罫線禁止・下書きのクリップボード・答えやすい確認の聞き方・質問前に資金の動きを調べる・結果だけ返す・報告範囲・人名を推測しない）／`data-import.md`（マイナス精算書・「重複」と言う前の7項目）／`monthly-closing-checklist.md`（項目12〜18と3節を追加。既存1〜11の番号は不変）／`output-format.md`（全体通知を少なく重ねない・要確認一覧の列・リマインドにURL・MFはmf-api-post読み取り＋MCP登録・freee自動登録ルールの即時作成）／`security.md`（共有リポジトリへのPRの例外）
- 新規ルール：`journal-entry-quality.md`・`source-materials.md`・`keiei-summary.md`・`mcp-connection.md`（529行→約80行に圧縮）・`client-connection-setup.md`・`monthly-onboarding.md`（後2つは上流でも本文の大半がconsulting-kit側にあり、「常に守ること」のみ）。`CLAUDE.md`の参照先に追記
- 新規スキル `mf-api-post`：**読み取り専用**で移植（認可・ヘルスチェック・read・show-journal・find-journals・open-items・画面手順書）。これに合わせ `mf-fee-post`は「読み取り＝mf-api-post、登録＝MCP」、`mf-monthly-check`は取得をreadに変更し、経路違いの二重計上・繰越のずれ・損益の推移・variance_exempt_accountsを追加
- `freee-api-post`：監視（freee_monitor）・預金利息の源泉振替（interest_withholding）・給与の確定リマインド（payroll_check）・給与の未対応検知（payroll_todo、検知と直接投稿のみ）・タイムアウトとトークン更新ロック。`freee-monthly-check`：variance_exempt_accounts・手作業追記セクションの保持
- `invox-api`：apply/update/delete-invoice・export-journal・prepare-journals・yayoi_journal（部門→会社はaccounts.jsonで設定）、トークン更新ロック
- hooks・scripts：`guard.py`の構造整理（壊れた入力で止めない）、`weekly-template-review.sh`の二重起動防止・候補なしは投稿しない・メンションIDの読み込み不具合修正
- `テンプレート/`：CLAUDE.md・accounting-rulesのMF節更新、新規ひな形12件（tax-profile〈縮約版〉・税務調査対策メモ・設立書類の確認メモ・経理のデータの流れ・source/README・依頼文の文例集・自動化の範囲・引き継ぎチェックリスト・月次レポート・決算整理・経営サマリー・経理の流れ.html）
- スキル：`setup`（税賠保険・設立書類の読み取り・期限届出のヒアリング・MFはmf-api-post）・`new-instance`・`daily-log`（削減時間の記録）・`daily-schedule`・`knowledge-team`

- Codexレビューで上流にもある不具合を直した（上流への還元候補）：invox `export-journal`が上限到達でも成功扱い→終了コード2／`prepare-journals`が部門不明・貸借不一致でも一部の会社分を書き出す→何も書き出さない／freeeのトークン更新ロックが見つからないと黙ってロックなしで続ける→起動時に失敗／給与チェックの明細・経費申請が1ページ目しか取らない→全ページ取得／freee-interest・freee-monitorに二重起動防止を追加／`mf_monthly_check_cli`が繰越のずれ用の前期末・当期首BSを渡しておらずチェックが動かない→引き継ぐ

**見送り**
- `long-task-notify.py`のしきい値5分→10分：オーナー判断で5分のまま
- 仕訳ガード一式（hooks/journal_guard 等）と、それに依存する mf-api-post の書き込み系・自動登録・夜間処理：ガード無しで書き込みを入れるのは安全側でないため
- 上流の運用基盤（general_spool・run_lock・各種収集/ダイジェストスクリプト）：こちらはWebhook直接投稿・インラインのmkdirロックで同等にした
- 上流専用・個人運用のルール4件（tasks・vendor-notices・scan-sort・meeting-notes）、consulting-kit専用のテンプレート5件、給与PDF保存・給与入力案（スマレジ連携）、両月次チェックの「税務の節」（tax_checks.py依存）
- 特定クライアント・特定銀行の記録、特定リポジトリの許可リスト追加、新規スキル群（tax-deadlines・tax-onboarding・tax-planning・income-tax-prep・cashflow・consulting-kit・bpo-morning・smaregi-timecard）
- leak-scanの短い固有語がコード中の英単語（「スキップした」の過去分詞）に誤反応するため、freee-api-postの結果キーを`excluded`に改名（上流との差分になる）

**オーナー決定（2026-10-26）**
- mf-api-post の登録機能：当面入れない（仕訳ガードの汎用版の設計が先）
- 口座連携の無人チェック（bank-link）：入れない
- 月次チェックの税務の節：次回以降、税務系スキルとまとめて検討
- setup 0-a 税賠保険の期限：一般的な注意のまま（具体値は入れない）

**保留（残り）**
- tax-profile.md を tax-deadlines 無しの縮約メモとして置くことでよいか
- payroll_check／payroll_todo のスケジューラー用ラッパー（未整備）、給与機能に要る人事労務APIの権限（setup-guideは会計のみ）
- communication.md のクリップボード手順がWindows前提（macOS並行運用時の書き分け）

## 2026-08-31 追加（先行反映）

- `freee-monthly-check`：増減チェックのバグ修正を上流から先行取り込み（freee `/reports/trial_pl` の `closing_balance` は期首からの累計→当月発生額 `closing - opening` ベースに修正、テスト2件追加、SKILL.mdに制約を記載）。`last_synced_commit`は据え置き（次回の通常syncで差分は適用済みとして流れる）

## 2026-08-31 upstream-sync（5833693..317de9b、23コミット。うち対象パスの変更は20）

**取り込み（24ファイル中22）**
- 共通ルール：`data-import.md`（新規、データ取り込みの二重取り込み防止）／`monthly-closing-checklist.md`（項目8注記：補助科目の付け忘れ、項目9注記：出金申請型決済先、項目11：取り込み単位の二重）／`security.md`（共有リポジトリの読み取り専用参照）／`communication.md`（デスクトップ通知は既定オフ）
- `CLAUDE.md`：「テンプレート・共通への還流」節、参照先にdata-import.md
- 新規移植：`.claude/scripts/weekly-template-review.sh`（週次の還流候補レビュー、bash）／`.claude/skills/template-sync/`。manifestにmappingsを追加
- `hooks/long-task-notify.py`：`LONG_TASK_DESKTOP_NOTIFY`で既定オフ（手動マージ）
- `freee-api-post`：④証憑の取得・添付の手順（fd94789、社名除去）、`ignored_company_ids`（lib・CLI・テスト3件は汎用IDで手動追加）、SKILL.md③登録済み取引のPUT修正（社名・取引ID除去）、setup-guide「開発用テスト事業所が消せない場合」
- `mf-monthly-check`／`freee-monthly-check`：補助科目（freeeは取引先・品目）の付け忘れ検出を追加（lib・tests・SKILL.md。テストデータの取引先名は汎用名に置換）
- `new-instance`／`setup`：MF/freee両パターンの片付け手順
- `テンプレート/`：CLAUDE.md「会計システム接続時の動き」「連携ツール接続時の動き」、accounting-rules.md「会計システム」節をMF/freee並記に置換＋「飲食費の会議費／交際費の判定」「速報締め→確定締め」節、`systems.md`（新規）

**見送り**
- `.claude/skills/tax-return-prep/`（317de9b、新規・開発途中）：安定後に移植。manifestのexcludedに保留として記録
- `.claude/rules/output-format.md`：変更箇所が特定クライアントのSlack Bot（振込承認リマインドの猶予・月末定型リマインド）の記述のみ。excluded対象（クライアント固有Bot）
- `.claude/skills/freee-api-post/companies.json`：実データ。`companies.example.json`に`ignored_company_ids`の説明は追加せず、SKILL.mdの説明で代替

## 初回作成

- 上流コミット `5833693` 時点の内容から汎用版を作成。`manifest.json` の `excluded` に記載したものは意図的に取り込んでいない
- 見送り（次回以降の候補）：
  - 定時サマリー・Slack返信反映・モデル定期レビューの各スクリプト（PowerShell依存。bash版を作る際に移植）
  - 請求書管理システムの承認自動化（判断基準が特定クライアント固有。汎用の型が抽出できたら）
  - クライアントSlackの常設Bot（収集・リマインド）
