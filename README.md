![beautyspot_logo](docs/statics/img/beautyspot_logo_with_typo_1.jpeg)

# beautyspot

* [公式ドキュメント](https://neelbauman.github.io/beautyspot/)
* [PyPI](https://pypi.org/project/beautyspot/)
* [設計判断とその理由](docs/design_decisions.md)
* [変更履歴](CHANGELOG.md)

---

`beautyspot` は、**LLM や外部 API のように「お金と時間がかかり、回数制限のある」関数呼び出し**のための、永続キャッシュ兼レート制限ライブラリです。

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

保存先は、実行したときのカレントディレクトリで決まります。cron やコンテナなど、別のディレクトリから実行することがある場合は、環境変数 `BEAUTYSPOT_DIR` で場所を固定できます。

```bash
export BEAUTYSPOT_DIR=/var/cache/my_app   # どこから実行しても、ここに保存される
```

## 📦 Installation

```bash
uv add beautyspot
# or
pip install beautyspot
```

Python 3.12 以上が必要です。依存するライブラリは `msgpack` だけです（CLI も追加の依存なしで動きます）。

| extras | 追加される機能 |
|---|---|
| `beautyspot[data]` | NumPy 配列・pandas の DataFrame を結果として保存 |
| `beautyspot[s3]` | S3 への結果保存 |
| `beautyspot[dashboard]` | ブラウザで見るダッシュボード（`beautyspot ui`） |

## 🚀 できること

### SDK の応答をそのままキャッシュする

LLM の SDK が返すオブジェクト（pydantic モデル）や dataclass は、**型登録なしで**保存できます。戻り値の型アノテーションを書いておけば、キャッシュからも同じ型で返ります。

```python
from dataclasses import dataclass
import beautyspot as bs

spot = bs.Spot("typed_example")

@dataclass
class Answer:
    text: str
    tokens: int

@spot.mark
def ask(prompt: str) -> Answer:          # 戻り値の型を書く
    return Answer(text=f"re: {prompt}", tokens=42)

first = ask("hi")    # 実行される
second = ask("hi")   # キャッシュから。Answer として復元される

assert isinstance(second, Answer)
assert first == second
```

pydantic モデルも同じように動きます（`def ask(prompt: str) -> ChatCompletion:`）。

### ストリーミングをキャッシュする

ジェネレータ関数もそのまま `mark` できます。初回は**流しながら**蓄積し、最後まで読み切られたら保存します。2 回目以降は保存した内容を再生します。

```python
from typing import Iterator
import beautyspot as bs

spot = bs.Spot("stream_example")

@spot.mark
def stream(prompt: str) -> Iterator[str]:
    for token in ["Hello", ", ", "world"]:   # 実際は SDK のストリームを回す
        yield token

assert "".join(stream("hi")) == "Hello, world"   # 実行しながら流れる
assert "".join(stream("hi")) == "Hello, world"   # キャッシュから再生
```

途中で止まったストリーム（エラー、`break`、キャンセル）は保存されません。`async def` のジェネレータにも対応しています。

### 回数制限を守る

```python
import beautyspot as bs

spot = bs.Spot("limited_example", tokens_per_minute=600)

@spot.mark                 # 外側: キャッシュ
@spot.consume(cost=1)      # 内側: 実際に実行されるときだけ消費する
def call_api(query: str) -> str:
    return query.upper()

call_api("a")   # 1 トークン消費して実行
call_api("a")   # キャッシュヒット。消費しない
```

### 応答を待たせずに保存する

Web アプリなどで応答時間を優先したいときは、保存をバックグラウンドに回せます。`with spot:` を抜けるとき、未完了の保存が終わるのを待ちます。

```python
import beautyspot as bs

spot = bs.Spot("background_example", save_sync=False)

@spot.mark
def summarize(text: str) -> str:
    return text[:10]

with spot:
    summarize("long document ...")   # 結果はすぐ返り、保存は裏で行われる
# ここに到達した時点で、保存は完了しています
```

### 期限を付ける

既定では無期限に保持します。鮮度が必要なものにだけ期限を付けます。

```python
import beautyspot as bs

spot = bs.Spot("retention_example")

@spot.mark(retention="1h")
def fetch_price(symbol: str) -> float:
    return 123.4
```

## 🔑 覚えておくこと

`beautyspot` を使ううえで知っておくべきことは、次の 3 つです。

**1. ロジックを変えたら `version` を上げる**

キャッシュのキーは「関数名」「`version`」「引数の内容」で決まります。**関数の中身を書き換えても、キャッシュは無効になりません**（コメントの修正やリファクタリングのたびに、課金済みの結果を捨てないためです）。プロンプトやモデルを変えて結果が変わるときは、`version` を上げてください。

```python
import beautyspot as bs

spot = bs.Spot("version_example")

@spot.mark(version="2026-01-prompt-v2")
def classify(text: str) -> str:
    return "positive"
```

**2. 結果に影響しない引数は、キーから外す**

API クライアントやロガーのように、内容を識別できず、結果にも影響しない引数は除外します。

```python
import threading
import beautyspot as bs

spot = bs.Spot("ignore_example")

@spot.mark(keygen=bs.KeyGen.ignore("client"))
def ask(prompt: str, client) -> str:
    return prompt[::-1]

ask("abc", threading.Lock())   # client はキーに含まれない
ask("abc", threading.Lock())   # キャッシュヒット
```

除外し忘れても、誤った結果が返ることはありません。その呼び出しはキャッシュされずに実行され、`CacheBypassWarning` が対処方法を表示します。

**3. 初回も 2 回目以降も、同じ値が返る**

呼び出し元が受け取るのは、常に「保存した形式から復元した値」です。型アノテーションが無い関数がタプルや dataclass を返すと、初回からリストや dict になります。1 回目は動いて 2 回目に壊れる、ということがありません。pydantic モデルや dataclass が dict になったときは、関数ごとに 1 度だけ `UntypedResultWarning` でお知らせします。

## 🛡️ 何を約束するライブラリか

キャッシュは「速いが、たまに間違った結果を返す」のでは使えません。`beautyspot` は次の点を、速度より優先します。

1. **誤った結果を返さない** — 引数からキーを確実に作れないときは、推測せずにキャッシュを諦めます。
2. **キャッシュを読んでもコードは実行されない** — 保存形式に pickle を使いません。キャッシュファイルを共有しても、S3 に置いても、読み込んだだけでコードが実行されることはありません（内容が書き換えられていないことまでは保証しません。[セキュリティ上の注意](#-セキュリティ上の注意)）。
3. **保存の失敗を隠さない** — 既定では保存の完了を待ち、失敗すれば例外になります。バックグラウンド保存でも、失敗はログとコールバックで通知されます。

理由と、採用しなかった代替案は [設計判断とその理由](docs/design_decisions.md) にまとめています。

## 🧰 CLI

`pip install beautyspot` だけで使えます。

```bash
beautyspot list                            # データベースの一覧
beautyspot list  .beautyspot/my_app.db    # 保存されている結果の一覧
beautyspot show  .beautyspot/my_app.db <cache_key>
beautyspot stats .beautyspot/my_app.db
beautyspot clear .beautyspot/my_app.db --func ask_llm   # 特定の関数の結果を削除
beautyspot gc                              # 期限切れと孤立ファイルの掃除
```

## 🤖 コーディングエージェントと使う

Claude Code などのコーディングエージェント向けに、`beautyspot` の使い方をまとめたスキルを同梱しています。

```bash
beautyspot skill install      # ./.claude/skills/beautyspot/ にインストール
```

Claude Code のプラグインとして追加することもできます。

```text
/plugin install beautyspot --marketplace neelbauman/beautyspot
```

詳しくは [Coding Agent との連携](docs/guides/agent_skill.md) を参照してください。

## 🔒 セキュリティ上の注意

* キャッシュは**平文で**保存されます。`beautyspot` が新しく作るディレクトリとファイルは、所有者だけが読める権限（0700 / 0600）になります。すでにあるディレクトリやファイルの権限は変えないので、自分で用意した保存先や S3 のバケットは、アクセス権で保護してください。
* 既定の保存先 `.beautyspot/` には、作成時に `.gitignore` を置きます。保存先を変えた場合は、キャッシュをコミットしないよう注意してください。
* **改ざんは検知しません。** 保証しているのは「キャッシュを読んでもコードが実行されないこと」までです。保存先（`.beautyspot/` や S3 のバケット）に書き込める人は、保存済みの結果を書き換えられ、書き換えた内容はそのまま関数の結果として返ります。LLM の応答を後続の処理（ツールの実行、コードの生成、利用者への表示）に使う場合は、差し替えられた応答がそこへ流れます。キャッシュを共有するときは、書き込める人を、関数の結果を任せられる範囲に絞ってください。
* `beautyspot ui` のダッシュボードには認証がありません。既定では `localhost` でのみ待ち受けます。

## 🚫 やらないこと

* **分散キャッシュ・分散ロック** — 重複実行の抑止は同一プロセス内に限られます。
* **関数本体の変更検知** — `version` で明示的に管理します。
* **ワークフローエンジン / ジョブキュー** — 関数を呼び出したその場で仕事をします。

背景は [The Philosophy of beautyspot](docs/philosophy.md) を参照してください。

## ⚠️ v2 からのアップグレード

v3.0 では、キャッシュキーの作り方が変わったため、**v2 のキャッシュは引き継がれません**（初回は再実行されます）。その他の変更点は [CHANGELOG](CHANGELOG.md) を参照してください。

## 📖 さらに詳しく

* [Getting Started](docs/guides/usage_patterns.md)
* [キャッシュキーの仕組み](docs/guides/caching.md)
* [戻り値の保存と復元](docs/guides/serialization.md)
* [ストリーミング](docs/guides/streaming.md)
* [LLM アプリケーションのレシピ](docs/cookbooks/llm_apps.md)
* [保存先や部品の差し替え（上級者向け）](docs/guides/custom_backend.md)

## 📄 License

MIT License. [LICENSE](LICENSE) を参照してください。
