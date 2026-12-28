# beautyspot

![beautyspot_logo](statics/img/beautyspot_logo_with_typo.jpeg)

**LLM や外部 API のように「お金と時間がかかり、回数制限のある」関数呼び出し**のための、永続キャッシュ兼レート制限ライブラリです。

デコレータを 1 つ付けるだけで、結果をディスク（SQLite）に保存します。プロセスを再起動しても、バッチが途中で落ちても、同じ呼び出しを二度実行しません。

```python
import beautyspot as bs

spot = bs.Spot("my_app")

@spot.mark
def ask_llm(prompt: str) -> str:
    return "AI response for: " + prompt   # ここに課金される API 呼び出しを書く

ask_llm("hello")   # 実行される
ask_llm("hello")   # キャッシュから返る（API は呼ばれない）
```

設定は要りません。保存先は `./.beautyspot/`、結果は期限なしで保持されます。

## Installation

```bash
pip install beautyspot
```

Python 3.12 以上が必要です。依存するライブラリは `msgpack` だけです。NumPy 配列や DataFrame を結果として保存する場合は `beautyspot[data]`、S3 に保存する場合は `beautyspot[s3]`、ダッシュボードを使う場合は `beautyspot[dashboard]` を指定します。

## できること

| やりたいこと | 書き方 | 詳しく |
|---|---|---|
| 関数の結果を永続キャッシュする | `@spot.mark` | [Getting Started](guides/usage_patterns.md) |
| SDK の応答（pydantic / dataclass）をそのまま保存する | 戻り値の型アノテーションを書く | [戻り値の保存と復元](guides/serialization.md) |
| ストリーミング応答をキャッシュする | ジェネレータ関数に `@spot.mark` | [ストリーミング](guides/streaming.md) |
| 回数制限を守る | `@spot.consume(cost=1)` | [Rate Limiting](guides/rate_limiting.md) |
| 応答を待たせずに保存する | `bs.Spot(..., save_sync=False)` | [Getting Started](guides/usage_patterns.md#save_sync) |
| 期限を付ける | `@spot.mark(retention="1h")` | [Data Lifecycle](guides/lifecycle.md) |
| 保存された結果を見る・消す | `beautyspot list` / `clear` | [CLI & Dashboard](guides/cli.md) |
| コーディングエージェントに使い方を教える | `beautyspot skill install` | [Coding Agent との連携](guides/agent_skill.md) |

## 覚えておくこと

`beautyspot` を使ううえで知っておくべきことは、次の 3 つです。

1. **ロジックを変えたら `version` を上げる。** キャッシュのキーは「関数名」「`version`」「引数の内容」で決まります。関数の中身を書き換えても、キャッシュは無効になりません。
2. **結果に影響しない引数は、キーから外す。** API クライアントやロガーは `keygen=bs.KeyGen.ignore("client")` で除外します。除外し忘れても誤った結果は返りません（キャッシュされずに実行され、警告が出ます）。
3. **初回も 2 回目以降も、同じ値が返る。** 呼び出し元が受け取るのは、常に「保存した形式から復元した値」です。

それぞれの詳細は [キャッシュキーの仕組み](guides/caching.md) と [戻り値の保存と復元](guides/serialization.md) にあります。

## 何を約束するライブラリか

キャッシュは「速いが、たまに間違った結果を返す」のでは使えません。`beautyspot` は次の点を、速度より優先します。

1. **誤った結果を返さない** — 引数からキーを確実に作れないときは、推測せずにキャッシュを諦めます。
2. **キャッシュを読んでもコードは実行されない** — 保存形式に pickle を使いません。
3. **保存の失敗を隠さない** — 既定では保存の完了を待ち、失敗すれば例外になります。

!!! tip "なぜそうなっているのか"
    pickle を使わない理由、識別できない引数をキャッシュしない理由など、主要な設計判断とその代償は
    [設計判断とその理由](design_decisions.md) にまとめています。

## やらないこと

* **分散キャッシュ・分散ロック** — 重複実行の抑止は同一プロセス内に限られます。
* **関数本体の変更検知** — `version` で明示的に管理します。
* **ワークフローエンジン / ジョブキュー** — 関数を呼び出したその場で仕事をします。

背景は [Philosophy](philosophy.md) を参照してください。

## License

MIT License
