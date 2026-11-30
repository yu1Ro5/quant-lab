# Webull証券で米国株を自動売買するための設計

[Issue #45](https://github.com/yu1Ro5/quant-lab/issues/45) の設計資料です。本番では、相場の取得から注文・約定・保有の確認まで、Webullの情報で完結させます。ORB（寄り付き直後の値幅を基準に売買を判断する戦略）は、米国市場の通常取引時間を基準にします。

## 1. 利用条件と確認状況

現在は口座開設待ちです。開設後にOpenAPIを申請し、相場情報はOpenAPI用に別途申し込みます。公式案内ではAPI利用審査の目安は通常1〜2営業日です。個別口座の権限、購読状態、接続結果は未確認です。[利用条件と申請手順](https://www.webull.co.jp/help/faq/1727)

| 項目 | 公式資料で確認できたこと | 確認が残っていること |
| --- | --- | --- |
| 認証 | SDKがAPIリクエストに署名し、取引・口座操作にはWebullアプリで認証したトークンを使う。[認証概要](https://developer.webull.co.jp/apis/docs/about-open-api/) | トークン失効後の再認証に、人の操作が必要となる条件。 |
| 米国株の注文と口座 | 発注・訂正・取消・注文照会、口座情報・保有ポジションの取得が案内されている。[国内サービス案内](https://www.webull.co.jp/open-api) | 利用口座で照会できる取引余力の項目、送信時に付けた注文識別子での照会範囲、一部約定の復元方法。 |
| 相場 | 履歴の5分足（M5）、リアルタイム配信、無料のNasdaq Basicが案内されている。アプリ用の購読とは別にOpenAPI用の購読が必要。相場のHTTP APIは60秒に300回まで。[相場API一覧](https://developer.webull.co.jp/apis/docs/market-data-api/overview/) | 対象銘柄の配信範囲、ライブ運用で確定足を取得できる時刻、ライブと履歴の一致。 |
| 費用 | OpenAPI経由の取引に追加料金はなく、通常の取引手数料が適用される。[取引API FAQ](https://developer.webull.co.jp/apis/docs/trade-api/faq/) | 利用する口座・購読プランに適用される費用。 |
| テスト環境 | Webullはサンドボックスを提供している。[国内FAQ](https://www.webull.co.jp/help/faq/1727) | 利用できる照会機能と、本番の相場・応答との差。 |

相場のHTTP APIは時刻をUnixミリ秒で返すと案内されています。米国株5分足の時刻が区間の始まりか終わりかは、確認できた日本向け資料では未確認です。米東部時間09:30から09:35までの最初の区間を使って確かめます。[Data API仕様](https://developer.webull.co.jp/apis/docs/market-data-api/data-api/)

## 2. 口座開設後に発注せずに確認する手順

1. 口座開設後にOpenAPIを申請し、承認状況を確認する。相場取得前にOpenAPI用の購読と対象市場の権限を確認する。
2. テスト環境で認証し、注文一覧、保有、取引余力を読み取る。空の注文一覧と、権限不足や通信エラーを区別して記録する。注文の作成・訂正・取消は行わない。
3. 通常取引の寄り付き前から、同一銘柄のWebull相場を観測する。足に付いた時刻、受信時刻、OHLCVの更新を記録し、最初の5分間が09:30と09:35のどちらで示されるか、どの時点で確定値を使えるかを確認する。配信が約定単位の場合は、同じ通常取引の5分区間に集計する。
4. 引け後に同じ銘柄・日付・取引時間帯のWebull履歴足を取得する。価格調整と出来高の単位をそろえ、寄り付きレンジの高値・安値と、同じ戦略設定でのブレイク判定を照合する。差があれば、該当する足と判定への影響を記録する。

実施結果は未検証です。実施後は、日付、環境、銘柄、確認結果と残った制約をここに追記します。認証情報・個別口座情報・実取得データはGitに含めません。B2へ進む判断は、口座照会、相場の時刻と再現性、応答が途絶えた注文の照合方法を確認してから行います。

## 3. 本番運用の設計

| 担当 | 処理 |
| --- | --- |
| 相場取得 | Webullから相場を取得し、通常取引の確定足と欠損を判定する。 |
| 戦略判定 | 確定足から寄り付きレンジを求め、売買候補を作る。 |
| リスク判定 | Webullの保有・余力、未約定注文、停止状態を確認して、発注の可否を判断する。 |
| 注文管理 | 発注前の記録と、送信・受付・約定・取消などの状態を管理する。 |
| 口座照合 | Webullの注文・約定・保有をローカルの記録と突き合わせる。 |
| 監視 | 欠損、切断、照合の不一致、停止状態を運用者に知らせる。 |

本番とテストでは接続先・認証情報・注文記録を分けます。起動時に環境と口座を確認し、既存注文・保有の照合が済んでから新規発注を許可します。本番発注は本番移行の合格が明示されるまで無効とします。

```mermaid
stateDiagram-v2
    state "送信前に記録済み" as Saved
    state "送信中" as Sending
    state "結果不明" as Unknown
    state "受付済み" as Accepted
    state "一部約定" as Partial
    state "全約定" as Filled
    state "取消済み" as Canceled
    state "拒否済み" as Rejected
    Saved --> Sending
    Sending --> Accepted
    Sending --> Unknown: 応答なし・再起動
    Sending --> Rejected: 拒否を確認
    Unknown --> Accepted: Webullで受付を確認
    Unknown --> Partial: Webullで一部約定を確認
    Unknown --> Filled: Webullで全約定を確認
    Unknown --> Canceled: Webullで取消を確認
    Unknown --> Rejected: Webullで拒否を確認
    Accepted --> Partial
    Accepted --> Filled
    Accepted --> Canceled
    Partial --> Filled
    Partial --> Canceled
```

**二重発注の防止。** 同じ売買判断には同じ識別子を割り当て、発注意図と送信中の状態を保存してから送信します。同じ識別子の送信開始は一度だけ許可します。応答がなければ「結果不明」とし、再起動後も再送せず、Webullの注文・約定を照合します。注文一覧に見つからない場合も停止を維持し、運用者が確認できるようにします。一部約定後に取消された場合は、約定済み数量を保有の照合に使います。

**欠損・切断。** 必要な足が欠けたり相場接続が切れたりした場合、新規エントリーを止めます。復旧後にWebull履歴で足を補っても、停止中に過ぎたブレイクを遡って発注しません。既存注文と保有の照合は継続し、照合先も切断中なら再接続時に突き合わせます。

**緊急停止と再開。** 緊急停止で新規発注を遮断し、再起動後も停止を維持します。監視と照合を続け、停止前に送信した注文の約定も反映します。未約定注文の取消と保有の決済は、それぞれ独立した操作として扱います。相場の欠損が解消し、注文・約定・保有の照合が済み、結果不明の注文が解消したうえで、運用者が停止を解除します。

## 4. 相場受信（M2）のインターフェース

米国株の `TICK`（約定明細）を受信する。起動側は、未接続の
`DataStreamingClient` と公式SDKの `MarketDataStreaming` クラスを
`MarketStream(client, MarketDataStreaming, symbols, on_trade)` に渡し、
SDKの接続・受信ループを開始する。接続成功コールバックがその接続の
セッションIDを使い、`register_market_subscription()` で登録する。
受信側はSDKがデコードした `on_quotes_message(client, topic, payload)` の
`tick` トピックを扱う。板情報の `QUOTE` と相場概況の `SNAPSHOT` は
約定明細の集計には使わない。
[日本向け配信仕様](https://developer.webull.co.jp/apis/docs/market-data-api/data-streaming-api/)

`on_trade` が受け取る `MarketTrade` は、銘柄と配信種別のほか、
5分区間の割り当てに使う `trade_time`（`Tick.time` から変換したUTC）と、
SDKコールバック入口の `received_at`（UTC）を持つ。価格は1株あたりのUSD、
数量はその約定の株数で、どちらも `Decimal` で保持する。
確定足は後続機能で `market_data.models.Bar` に変換する。

`status(symbol)` で銘柄ごとの状態を確認する。HTTP 200で受信途絶の計測を
開始し、対象銘柄の有効な約定を受け取るたびに単調時計の基準を更新する。
初期値は30秒で、設定した秒数以上経過すると `STALLED` を返す。
SDKの `on_disconnect` が発火すると、そのインスタンスは
`DISCONNECTED` を返す。途絶は閑散時にも起こり得るため、約定の鮮度や
配信の完全性は後続の品質判定で確認する。時計はテストで差し替えられる。SDK内でデコードに失敗した場合は、
そのSDKの受信ループのエラー処理に従う。

リポジトリの `uv.lock` にWebull SDKは含まれていないため、#45・#91で使用した
[公式SDK 3.1.2](https://pypi.org/project/webull-openapi-python-sdk/3.1.2/) の
ソースでコールバックとデコード後の型を確認した。日本向けMQTT仕様は
`Tick.time`・`volume` の単位を明記していない。相場HTTP APIの時刻仕様と
米国株の約定明細の意味に沿ってUnixミリ秒・株数を採用し、時刻の単位を推測して
変換する処理は設けていない。本番配信での項目の単位・配信範囲・履歴足との
一致は未確認であり、5分足の品質を判断する前に照合が必要。
[日本向けHTTP仕様](https://developer.webull.co.jp/apis/docs/market-data-api/data-api/)
