# 開発・検証ガイド

## Issue駆動の自動開発のブランチ名

初回の作業ブランチは `agent/issue-<Issue番号>` とし、再着手・自動修正では同じブランチを使う。

## 検証の分類

| 分類 | 対象 | 外部接続・副作用 |
| --- | --- | --- |
| 単体 | 計算、設定、データ品質判定など | 人工データ・一時ディレクトリを使用する |
| モック結合 | 取得・保存・CLI・レポート間の連携 | 外部API・OpenD・通知をmockし、ネットワークや実データ更新を行わない |
| 実接続 | SDK/OpenDの応答、権限、取得枠、実データの意味 | 許可された読み取り専用の取得に限り、対象・期間・取得量・費用を確認する |

実接続を伴うworkflowの手動実行は、通知・永続データ更新などの副作用も確認し、依頼範囲で許可されている場合に限る。

## CIとローカル検証

検証の正本は [CI workflow](../.github/workflows/ci.yml)。Python 3.14とNode.js 24を用意し、次を実行する。依存関係やlint規則はプロジェクト設定を参照し、この文書へ転記しない。

```bash
uv sync --locked
uv run --locked python -c "import moomoo; import plotly; import kaleido; import yfinance; from webull.data.data_streaming_client import DataStreamingClient"
uv run --locked ruff check .
uv run --locked mypy .
uv run --locked python scripts/check_test_layout.py
uv run --locked python -m unittest discover -v
```

CIは全単体テストを実行し、skipが1件でもあれば失敗する。ローカルでも出力のskipを確認する。CIと同じ終了判定が必要な場合は、workflowの `Run unittest without skips` のPythonコードを使用する。文書のみの変更などで検証を省略する場合は、PRに対象と理由を記載し、未実施を成功とは報告しない。

変更に応じたローカル追加検証と、PRのCI成功は別に確認する。main向けPRでは現在の `CI / test` が全チェックを実行する。ブランチ保護によるrequired check設定はworkflowだけでは確定できないため、マージ時にGitHubの要求も確認する。

パッケージ構成・build設定・配布CLIを変更する場合はwheelを生成し、checkout外の隔離環境でインストール・import・該当CLIの起動を確認する。通常の計算・文書変更で毎回行う必要はない。Parquetの列名は既存の入出力スキーマとテストを正本とし、外部入力を含めた一律の改名は行わない。

### 市場が閉まっているときにAAPLの戦略判定を再現する

依存関係を同期したら、リポジトリのルートで次を実行する。MacとCIで同じコマンドを使える。

```bash
uv run --locked python -m unittest -v tests.integration.live.test_signal_replay
```

`test_offline_replay_*` は、固定UTC受信時刻で人工AAPL TICKを模擬SDKクライアントからM2へ渡す。M3は各区間の終了から4秒後には足を返さず、5秒後に一度だけ結果を返す。区間終了の3秒後に届く約定も、ETの約定時刻に従って終了した区間の終値に含める。M5には人工の `FLAT` と利用可能な過去足を渡し、先頭5分の高値102、安値99をORBの寄り付きレンジに使う。認証情報や実API接続は不要。

| 2本目の入力 | SDKコールバック数／M2正規化数 | M3利用可能足数 | M5評価済み数／シグナル数 | 2本目の結果 |
| --- | --- | --- | --- | --- |
| 終値103 | 32／32 | 2 | 2／1 | `BUY`。足とレンジ根拠が一致し、同じ入力で同じシグナルIDを返す |
| 終値102 | 32／32 | 2 | 2／0 | 終値がレンジ高値と同じなので `no_signal` |
| 始値の約定秒に異なる価格を追加 | 33／33 | 1 | 1／0 | M3は `ambiguous_open`。M5は戦略を呼ばず `pending` を返す |

## Webullの相場参照と観測の検証

相場参照・発注なしの観測の変更では、対象SHAの自動テスト、必須CI、レビューを揃えて通常のマージを判断します。立会中の実配信確認はライブ有効化と運用条件の変更時に実施します。

- 固定時計と模擬SDKで、配信から足の確定・履歴補完・戦略判定まで再生します。変更に応じて応答遅延、受信継続、再試行、期限切れ、入力の棄却、重複判定を確認します。
- HTTPの照会条件や応答変換を変更した場合は、契約に沿う人工応答で確認します。既存の読み取り権限と対象データが利用できる場合は、過去の立会日の履歴APIも時間外に確認します。実応答で確認した項目と未確認の項目を記録します。
- 再生や時間外確認でデータ品質・互換性の問題が判明した場合は、修正と再検証までマージを保留します。立会中にしか測れない応答遅延、配信の挙動、引け後値との一致は、ライブ有効化の判断材料として記録します。

### AAPLの履歴補完とORBをMacで照合する

同じコミットの `scripts.verify_webull_history_orb` で観測と照合を行います。
接続先は日本向け本番の相場HTTP `api.webull.co.jp` と相場配信
`data-api.webull.co.jp:8883`（TLS）です。既存のキーチェーン認証を使います。
AAPLの米国通常取引のみを購読し、寄り付き30分の6本と最初の突破候補1本を観測します。
建玉は人工の `FLAT` です。注文、口座照会、通知はありません。
履歴は観測中最大140回（1足につき最大20回）、引け後の照合は7本を1回で取得します。

1. リポジトリのルートで依存を同期し、検証対象のコミットと米国東部の立会日を指定します。
   T3 worktreeでは、各シェルで先に `export UV_CACHE_DIR="$PWD/.uv-cache"` を実行します。

   ```bash
   uv sync --locked --python 3.14
   git rev-parse HEAD
   session_day=2026-12-04 # 実際に観測する米国東部の立会日に置き換える
   umask 077
   run_dir=$(mktemp -d "${TMPDIR:-/tmp}/quant-lab-orb.XXXXXX")
   git rev-parse HEAD > "$run_dir/sha"
   ```

2. 寄り付き前15分以内に起動し、寄り付きまでに認証と購読を済ませます。
   Webullアプリに承認が表示された場合は手元で承認します。登録が成立すると
   `REGISTERED AAPL RTH` が出ます。最長で寄り付き40分後まで観測します。

   ```bash
   uv run --locked python -m scripts.verify_webull_history_orb observe \
     "$session_day" "$run_dir/observation.json"
   ```

3. 引け30分後以降に、同じシェルで照合します。途中でシェルを閉じる場合は
   `run_dir` と `session_day` を控えておきます。比較する値は銘柄とUTC区間が
   一致するRTHの未調整M5のOHLCVです。

   ```bash
   test "$(git rev-parse HEAD)" = "$(cat "$run_dir/sha")" &&
     uv run --locked python -m scripts.verify_webull_history_orb compare \
       "$session_day" "$run_dir/observation.json"
   ```

終了コード0は、実配信の受信、1本以上の履歴補完、7本すべてのORB評価を確認した状態です。
照合では7本すべての `PASS ohlcv_match` も必要です。`no_signal` は評価成功に含まれます。
終了コード2の `UNCONFIRMED` は、全足が配信で確定して補完を観測できなかった場合や、
足の欠損・期限切れなどで確認条件が揃わなかった場合です。終了コード1の `FAIL` は、
接続失敗、棄却した履歴応答、OHLCVの不一致などです。区間別表示と
`observation.json` の `source`、`http_received_at`、`issues`、`skip_reason` を確認します。
JSONは手元の一時ディレクトリに保存し、Gitへ追加しません。

中止するには端末で `Ctrl-C` を押します。終了コードは130です。購読の接続を閉じ、
処理中のHTTPがある場合はSDKのタイムアウトまで終了を待つことがあります。
照合を終えたら、今回の出力ファイルと一時ディレクトリを削除します。

```bash
rm -f "$run_dir/observation.json" "$run_dir/sha"
rmdir "$run_dir"
```

## OpenD関連PRの実機確認と保留条件

- SDK/OpenD呼び出し、引数、ページング、取引セッション指定、応答の変換、時刻・価格調整・出来高単位の解釈を変更した場合は、Macの既存OpenDで実機確認する。
- 文書のみ、人工データで完結する計算・表示など、接続契約や実データの解釈に影響しない変更では実接続は不要。PRに判断理由を記載する。
- 実機確認では銘柄・期間・時間帯・調整条件・取得件数と検証結果を記録する。認証情報、個人設定、実取得データはPRやGitへ含めない。利用方針は [moomoo OpenAPI動作確認](moomoo-openapi-verification.md#利用方針) とAGENTS.mdに従う。
- 実機確認が必要なのに接続先・権限・取得枠がない場合、mockの成功で代替完了しない。ローカルで可能な検証まで進め、PRをDraftにして未検証項目とMacでの確認手順・再開条件を記載する。注文や取引認証情報で解決しない。

## レビューとマージ判断

実API不要のPRは、Issueの完了条件、関連検証、必要なCI、レビュー指摘の対応が揃った時点でマージ判断へ進める。必要な実機確認が残るPR、必須チェックが失敗したPR、未対応の重要な指摘があるPRは保留する。レビューの解決状態と修正・検証の実態を照合し、返信・スレッド解決は依頼範囲で行う。

## 方針の参照先

共通の不変条件はAGENTS.md、領域別の手順は該当する開発文書、機械的なチェックはCIで管理する。規則変更時は参照先との整合を確認する。

| 公式資料 | 採用する方針 | 公開日・更新日 |
| --- | --- | --- |
| [OpenAI: AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md) | 簡潔な規則と適用範囲、CIとの役割分担 | 本文で確認できず |
| [OpenAI: CodexのGitHubレビュー](https://learn.chatgpt.com/docs/third-party/github) | 影響のある固有規則を優先し、機械的チェックはCIへ委ねる | 本文で確認できず |
| [AGENTS.md公式](https://agents.md/) | 人間向けREADMEを補完し、必要な領域へ規則を配置する | 本文で確認できず |
| [GitHub: PRテンプレート](https://docs.github.com/en/communities/using-templates-to-encourage-useful-issues-and-pull-requests/creating-a-pull-request-template-for-your-repository) | `.github/pull_request_template.md`への配置とIssue・変更内容の提示 | 本文で確認できず |
| [GitHub: IssueとPRの関連付け](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/linking-a-pull-request-to-an-issue) | 完了するIssueへのclosing keyword | 本文で確認できず |
| [GitHub CLI: gh pr create](https://cli.github.com/manual/gh_pr_create) | `--fill`はcommit情報による補完。必要な本文は`--body-file`等で明示する | 本文で確認できず |

全資料の確認日: 2026-11-23。確認日を公開日・更新日とは扱わない。これらは一般的な運用指針であり、検証コマンドや実機確認条件はこのリポジトリのCI・接続契約に合わせた方針である。

## テストの構成

単一モジュールのテストは、`src/quant_lab/` からの相対階層を `tests/` に再現し、`test_<module>.py` と命名します。たとえば、`src/quant_lab/live/orders/risk_check.py` のテストは `tests/live/orders/test_risk_check.py` に置きます。`unittest discover` が見つけられるよう、テストを含む各階層に `__init__.py` を置きます。

リポジトリ内のスクリプトを検証するテストは、`scripts/` からの相対階層を `tests/scripts/` に再現し、`test_<module>.py` と命名します。

複数モジュールの連携を検証する結合・E2E テストは `tests/integration/` に置きます。この階層はパス照合を免除し、`__init__.py` の検査と CI の全テスト実行には含めます。

外部API不要のE2E検証は`uv run python -m unittest tests.integration.backtest.test_experiment_e2e -v`。
固定の人工OHLCVを一時Parquetへ保存し、YAMLから実際のCLIプロセスを起動して、
取引・期待損益・5種類の成果物・再実行時の再現性を確認します。部品のモックは使用しません。
ゼロ取引のCLI検証も維持しています。

バックテストに関係する主なテストを以下に示します。パスは `tests/` からの相対パスです。

- `backtest/fixtures.py`：共通の人工OHLCV・設定・実コンポーネント実行ヘルパー
- `backtest/test_config.py`：YAML設定検証
- `backtest/test_intraday_engine.py`：時系列・建玉管理・部品連携
- `strategies/entry/test_orb.py` / `backtest/strategies/sizing/test_fixed_shares.py`：エントリー判定と数量決定
- `backtest/test_execution.py`：仮想約定・コスト・現金
- `backtest/test_sessions.py`：立会・DST・時刻ラベル・欠損データ
- `backtest/test_registry.py`：戦略登録と差し替え
- `backtest/test_metrics.py`：取引と実験の成績集計
- `backtest/test_runner.py`：結果保存・入力識別・品質警告
- `integration/backtest/test_exit.py`：各決済戦略とエンジンの連携
- `integration/backtest/test_experiment_e2e.py`：CLIから成果物までの一気通貫検証
- `integration/backtest/test_orb_timing.py`：確定足のシグナルと次足の約定
- `integration/backtest/test_quality_gate.py`：品質判定、実験実行、CLIの連携

既存MVPのテストも維持しています。全テストは`uv run python -m unittest discover -v`で実行します。
