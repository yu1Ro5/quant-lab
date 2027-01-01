# 米国株5分足の検証データセット（V2、#46）

**2026-12-23 判定は正式比較 NO-GO。** 開発用の実ファイルがなく、検証用も一部だけ取得した。
[品質ゲート](backtest-data-quality.md)を通った入力はない。[V1](https://github.com/yu1Ro5/quant-lab/issues/44)の
moomoo の時刻・出来高・日足差分も未解決。#46 は継続し、#48 や最終評価へ進めない。
この調査では戦略を実行していない。

## 固定した範囲

[事前登録](../configs/datasets/us_m5_v2.yaml)は2026-12-23 18:17 JST（米国寄り付き前、コミット `c4de69f`）。
AAPL を基準に、売買株数と価格帯の違いを調べる候補として NVDA と MSFT を選定した。
いずれも大型株で低流動性銘柄を代表しない。米国東部の取引日で両端を含み、XNYS の休日・短縮立会・DST を適用する。

| 用途 | 期間 | 営業日 / 予定5分足（各銘柄） | 利用範囲 |
| --- | --- | --- | --- |
| 開発 | 2025-12-23〜2026-11-18 | 228 / 17,748 | VPS に該当入力なし。品質検査未実施 |
| 検証 | 2026-11-19〜2026-12-22 | 23 / 1,758 | 下記の部分標本のみ。未使用扱いしない |
| 最終 OOS | 2026-12-23〜2027-02-05 | 30 / 2,304 | 将来分として登録。未取得、未閲覧 |

[#39](https://github.com/yu1Ro5/quant-lab/issues/39)で2026年1月〜11月18日は成績確認済み。
12月18日も既存の検証記録がある。別銘柄・別ソースでもこの期間を最終 OOS に流用しない。
欠損を補間せず、比較の都合で登録境界を狭めない。

変更は開発内に限り、理由・差分・旧版と新版のハッシュを残す。検証前にデータ、候補、約定・費用条件を固定する。
検証後の再調整ではその期間を使用済みとし、新しい検証期間と最終 OOS を別版で事前登録する。
V6 で候補・設定・判定基準を凍結し、[V7](https://github.com/yu1Ro5/quant-lab/issues/54)かつ最終日終了まで
最終 OOS の取得・閲覧をしない。保存先は V2 ツリー外の専用ディレクトリとし、V2 の検索・集計に含めない。
V7 で閲覧履歴、期間、ハッシュ、品質を確認し、条件が揃った場合のみ一度評価する。
先行閲覧や混入時は失効。期間不足・取引数不足なら判定を保留し、結果を見て期間を延長しない。

## 取得と照合

| 入力 | 実際の期間（NY） | 通常立会の本数 | 検証期間の欠損日 / 欠損本数 | 取得範囲だけの判定 |
| --- | --- | ---: | ---: | --- |
| FirstRate Data AAPL | 2026-12-07〜12-18 | 780 | 13 / 978 | 構造合格、正式不可 |
| FirstRate Data NVDA | 同上 | 780 | 13 / 978 | 構造合格、正式不可 |
| FirstRate Data MSFT | 同上 | 780 | 13 / 978 | 構造合格、正式不可 |
| Webull AAPL | 2026-12-18 | 78 | 22 / 1,680 | 構造合格、正式不可 |

- [FirstRate Data の無料サンプル](https://firstratedata.com/free-intraday-data)を12月23日に3銘柄各1回取得。
  [利用条件](https://firstratedata.com/about/license)に従い私用の保存原本を再配布しない。配布期間は移動するため同じ URL の再取得では再現できない。
  同梱仕様と配布ページで東部時間の開始ラベル、株数、分割のみ調整を確認。
  5分足CSVから09:30以上16:00未満を抽出し、UTC-aware で保存した。該当10日は全て通常日。
  日曜を含む立会外の件数はローカルの `audit.json` に記録。1分足を左閉区間で集計し各780本の OHLCV が一致した。
  同一提供元内の整合性検査であり、独立照合ではない。
- 既存 CLI の `forward` / `QFQ` は分割調整の方向のみを表す。原条件は `source_adjustment: split_only`。
  配当調整や moomoo との同等性を仮定せず、再調整しない。企業行動の独立確認、確定・訂正条件は未確認。
  同梱の取引所日足とのゼロ許容差照合で全銘柄とも10日全てに出来高差、始値・終値にも差があった。
  参照日足の対象約定・オークション範囲が未確認のため `daily_comparison: unknown`。差を補正しない。
- Webull は保存済みの同一ハッシュの2ファイルを1件として扱った。
  [既存の取得処理](../src/quant_lab/integrations/webull/market_history.py)の M5 / RTH 生応答と時刻・OHLCV が78本一致。
  受信は12月19日09:58 UTC。09:30〜15:55 ET の開始ラベルと未調整は検査上の仮説。
  [履歴足資料](https://developer.webull.co.jp/apis/docs/reference/historical-bars/)だけでは区間、元のTZ、調整、出来高単位、確定条件を証明できない。
  同日 FirstRate Data との独立照合で出来高は78本全て、終値は10本で相違。日足参照も調整条件が異なるため `fail`。
  取得元を混ぜない。録画DBは確定足0件で除外し、合成データも使用しない。
- 検証期間全体では全入力の `session_grid` が `fail`。再開には、承認操作なしで利用可能な同一条件の履歴と
  同じ集計対象の日足を確保し、入力ごとに #37 の根拠を再確認する。
  既存 Webull 経路は初期化でアプリ承認の可能性があり、VPS の OpenD 標準ポートは待受なし。
  代案は元環境の保存済み moomoo データ・生応答・日足の移送と不足期間の別途確保。既存の222日だけでは不足する。

## VPS 上の再検査

実装基点 `adf1e8757b9ea10579aea0506debcb43406934ed` とその `uv.lock` を使用。
VPS の同一利用者に限り、リポジトリ直下から以下を実行する。
`SHA256SUMS` 自体の SHA-256 は `34ee10bfd6091a7b4ef7c62ea57e729b4bfc7ce5a94a6e3674b732142cbd9cf1`。
原本、ローカル再生成スクリプト、入力、設定、根拠のいずれかが異なれば中断する。

```bash
set -eu
umask 077
D="$HOME/quant-lab-validation/v2-20261223"
(cd "$D" && echo '34ee10bfd6091a7b4ef7c62ea57e729b4bfc7ce5a94a6e3674b732142cbd9cf1  SHA256SUMS' | sha256sum -c - && sha256sum -c SHA256SUMS)
cmp configs/datasets/us_m5_v2.yaml "$D/us_m5_v2.yaml"
for cfg in "$D"/frozen/configs/*.yaml; do
  rc=0
  uv run --locked python -m quant_lab.backtest --config "$cfg" --quality-only || rc=$?
  test "$rc" -eq 2
done
```

この版では全16件で終了コード2（検査完了、`backtest_ready=false`）を期待する。1は実行エラー、0は判定変化なので要調査。
`frozen/results/` に毎回新しい品質レポートを生成する。初回分は `REPORTS.sha256` で照合できる。
保存原本から再生成する場合は同じ環境で未作成の出力先を指定する。

```bash
dest=$(mktemp -d "$D/rebuild.XXXXXXXX")
uv run --locked python "$D/prepare.py" "$dest/copy"
diff -qr "$D/frozen/inputs" "$dest/copy/inputs"
cmp "$D/frozen/audit.json" "$dest/copy/audit.json"
```

`frozen/configs/{frd_AAPL,frd_NVDA,frd_MSFT,webull_AAPL}_{validation,available}_{orb,sma}.yaml`
の `validation` は登録期間全体、`available` は取得範囲の切り分け用。どちらも `formal` のまま。
各組は実験名と Entry 以外を共通化した。既存単発設定の固定率 Exit、1株、5,000 USD、1日最大1取引、
確定後の次足始値を維持し、費用は [#39 の基準](backtest-us.md)に揃えた。
`webull_jp_us_equity`、料金表2026-11-21、委託手数料設定0、`exchange`、片道 spread 1 bps・slippage 2 bps。
#48 向け現行料金の再確認は未実施。取得分は最大10営業日しかなく、診断値から優劣を判断しない。
