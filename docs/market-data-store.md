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

## 保存済みティックから5分足を再構成する

正常終了した1銘柄・1立会日の記録を対象に、次のコマンドで確定判定と分析用の推定を
同じ入力で比較できる。上の例と同じ `recording` を使う場合は次を実行する。

```bash
uv run --locked --offline python -m scripts.replay_five_minute_bars \
  --symbol AAPL --date 2026-12-02 --directory "$recording"
```

依存関係は同期済みとする。`market.sqlite` は URI の `mode=ro` で開き、
`counts.json` は読み取りだけに使う。出力は件数、品質理由、照合結果に限る。
記録の失敗、採否の不一致、受理件数ゼロ、集計の不一致などは終了コード1になる。
終了コード0でも、欠落区間や推定値を含み得る。足の保存や公式値との一致は検証しない。

- `market_data.five_minute_replay.replay_five_minute_bars()` は各区間に既存の
  `FiveMinuteBars` の結果（`strict`）と受理件数を返す。登録時刻と実際の判定時刻は
  記録にないので、最初の受信から観測したと仮定し、各区間終了の5秒後までに
  届いた分を処理して判定する。締切ちょうどの遅着も判定前に処理する。
  実際のポーリング時刻によって遅着や途絶の扱いが異なる場合がある。
- 保留理由が `ambiguous_open`、`ambiguous_close` の片方または両方だけなら、
  `estimate` に分析専用の `ReceiptOrderEstimate` を返す。最初の約定秒の先頭と
  最後の約定秒の末尾を、それぞれ始値・終値とする。同じ秒の中だけ初回保存順
  （`sequence`）を使う。直列の記録処理では受信順に対応するが、取引所の約定順は
  分からない。高値・安値・出来高には同一内容の受信も含め、全受理分を使う。
  未配信や重複配信は識別できない。推定値は確定足テーブルや戦略には渡さない。
- `strict` は確定本数、`estimated` は推定本数、`missing` はどちらもない区間数、
  `empty` は受理件数ゼロの区間数。`strict_issues` は推定前の品質理由別の区間数。
  照合では保存された採否と件数を確認し、受理分をUTCの300秒ごとに別途集計して
  各区間の件数と、生成できた足の受信順規則によるOHLCVを検算する。

### Webullの履歴5分足と照合する

引け30分後以降のWebullの未調整M5（RTH）と、銘柄・UTC区間開始をそろえて比較する。
既存の履歴照会権限で実行できる場合は、対話端末で次を実行する。
既存のWebull認証経路を使い、対象立会の履歴を1回取得する。

```bash
uv run --locked --offline python -m scripts.compare_webull_tick_replay \
  --date 2026-12-18 --directory "$HOME/quant-lab-recordings/AAPL-20261218a" --webull
```

引け後のAPI応答JSONが手元にあれば、`--webull` の代わりに
`--history-json /絶対パス/履歴.json` を指定してオフラインで比較できる。
出力は比較本数、全項目の完全一致本数、項目別の完全一致率と平均・最大絶対誤差。
始値・終値は、それぞれ同一秒内の受信順で選んだ区間の結果も集計する。
価格差の単位はUSD、出来高差は株数。終了コード0は全区間で比較できたことを示す。
値の差は集計に出力する。欠落があれば2、無効な応答や実行エラーは1を返す。

差の原因を調べる場合は `--diagnose` を追加する。終値・出来高の絶対差が最大の区間、
履歴値から再構成値を引いた差、履歴終値が最終約定秒の候補に含まれるかを出力する。
出来高については差の方向、履歴と再構成の比率、引け時刻ちょうどに除外された約定の
件数と数量も表示する。その数量を最後の足に仮に加えた場合の残差は診断用に限る。
