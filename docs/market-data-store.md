# M4 相場データ保存

`market_data/market_data_store.py` はローカル SQLite に M2 の正規化済み TICK と M3 の利用可能な確定足を別テーブルで保存する。既存の成果物公開用 `storage.publish` と Parquet の仕様は従来どおり。

- 受信ごとに呼び出し側が一意の操作キーを割り当てる。同じ書き込みの再試行では採否を含む引数とキーを再利用する。確認用スクリプトは観測ごとに空の DB を用意し、連番を割り当てる。取引所の約定 ID は推定しない。同じ値が何回届いてもそれぞれの受信を残す。
- `trades()` は初回書き込み順にキー、MarketTrade、M3 の TradeDisposition を返す。未投入は None。単一の直列コンシューマーで受信順に呼ぶ。時刻は M2 の UTC datetime 精度（約定は秒、受信はマイクロ秒）、価格・数量は Decimal の文字列表現を保持する。SDK 生ペイロード、デコード失敗、M2 が正規化できなかった入力は保存対象外。
- `bars()` は銘柄・UTC 区間開始順。キーは銘柄と区間開始。区間終了、M3 の float 精度の OHLCV、source、全 issues を保存する。保留区間は書き込まない。
- どちらも同じキーと同じシリアライズ内容なら再試行は成功する。異なる内容は ValueError。接続はスレッドごとに分ける。SQLite が書き手を直列化し、ロック待ちの期限切れやディスク障害は例外として呼び出し元に返る。異なるコンシューマー間でのネットワーク受信の前後関係は復元しない。
- 各 save の正常復帰は FULL 同期での個別コミット後。プロセス異常終了後はコミット済み行が残り、途中の操作は同一キーで再試行できる。コールバックからコミットまでの未保存分、M3 のメモリ状態、複数の save をまたぐ原子性は保証しない。

## Mac での予約観測

作業ツリーのルートで実行する。macOS の caffeinate、uv、Python 3.14、ロック済みのWebull SDK（3.1.3）、既存のキーチェーン項目と AAPL TICK の購読権限が前提。Mac を充電につなぎ、ふたとターミナルを開けておく。画面消灯は可。Ctrl-C で中止する。

```zsh
M4_DAY=2026-12-02
umask 077
M4_DIR=$(mktemp -d "${TMPDIR:-/tmp}/quant-m4.XXXXXX")
print -r -- "$M4_DIR"
m4_probe() {
  uv run --locked --python 3.14 python -u scripts/verify_market_data_store.py --directory "$M4_DIR" "$@"
}
uv sync --locked --python 3.14 && m4_probe --check &&
  caffeinate -is uv run --locked --python 3.14 python -u scripts/verify_market_data_store.py --date "$M4_DAY" --directory "$M4_DIR"
if [[ -f "$M4_DIR/counts.json" ]]; then m4_probe --verify; fi
```

予約直後にキーチェーンと必要なアプリ承認を済ませ、AUTH_OK と開始時刻を確認する。日付は米国の日付。XNYS の通常立会日に 09:29:35–09:40:15 ET を観測する。12月2日は日本時間 23:29:35–23:40:15。認証例外、購読拒否、切断、遅すぎる起動は FAIL。理由には例外型と利用可能な数値コードだけを出す。途中で中止して counts.json がない場合は照合未完了。

終了後の別プロセスでは SDK tick コールバック数 ≥ M2 正規化数 = M3 受理数 + 理由別除外数（未投入を含む）= DB 受信行数を検証する。受理数は正、採否別内訳も一致すること。SDK と M2 の差はデコード済み tick のうち転送されなかった件数。SDK に届く前の損失は測れない。確定足は M3 利用可能数 = DB 足数で、区間・銘柄・OHLCV・由来・理由のダイジェストを全件照合する。1本以上一致なら PASS。全区間保留なら理由は観測時の出力に残り、確定足保存は UNCONFIRMED。履歴補完は人工データだけで検証する。

DB は表示したフォルダーの market.sqlite。外部に共有するのはコンソール結果のみ。確認後、そのターミナルで次を実行すると実データと照合用集計を削除できる。

```zsh
[[ -d "$M4_DIR" && "${M4_DIR:t}" == quant-m4.* ]] && rm -ri -- "$M4_DIR"
```

## 通常立会を通した記録

定常運用の入口は `python -m quant_lab.live record`。WebullのAAPL TICK購読を使う。
以下はキーチェーンを使うMacの例。Linuxでは `caffeinate -is` を外し、対話端末で
App KeyとApp Secretを毎回非表示で入力する。`verify-recording` に認証は不要。
記録日には米国の取引日を指定する。
開始の25秒前に接続を開始し、引け後15秒まで記録する。短縮立会にも対応する。
予約処理を寄り前に起動し、Webullアプリの承認が出た場合は直ちに操作して
`AUTH_OK` を確認する。

```zsh
uv sync --locked --python 3.14
umask 077
mkdir -p "$HOME/quant-lab-recordings"
recording="$HOME/quant-lab-recordings/AAPL-2026-12-02"
caffeinate -is uv run --locked --python 3.14 python -u -m quant_lab.live record \
  --date 2026-12-02 --directory "$recording" 2>&1 | tee "$recording.log"
uv run --locked --python 3.14 python -m quant_lab.live verify-recording --directory "$recording"
```

保存先の親ディレクトリは事前に用意する。記録ごとに新しいディレクトリを指定する。
Macは電源につなぎ、ふたとターミナルを開けておく。上の例は
12月2日23:29:35から翌06:00:15まで（JST）。`market.sqlite` と `counts.json`、
および区間ごとの品質理由を含むコンソール出力をローカルに残す。
受信経路は相場専用で、切断した実行は失敗扱いになる。引けまで受信できても、
利用可能な確定足がなければ照合結果の足保存は `UNCONFIRMED` になる。
このCLIでは履歴補完を使わない。
