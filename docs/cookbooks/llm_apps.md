# 🤖 LLM Applications

LLM を使うアプリケーションで、`beautyspot` を使う代表的なパターンをまとめます。
例では `client` を「LLM の SDK のクライアント」として書いています。お使いの SDK に読み替えてください。

## 1. 応答をキャッシュする

LLM を呼び出す部分を関数にして、`@spot.mark` を付けます。

```python
import beautyspot as bs

spot = bs.Spot("llm_app")

@spot.mark(version="prompt-v1")
def ask(question: str, model: str = "your-model-name") -> str:
    response = client.generate(model=model, prompt=f"質問に答えてください: {question}")
    return response.text

ask("富士山の高さは？")   # API が呼ばれる
ask("富士山の高さは？")   # キャッシュから返る
```

`model` も引数にしておくと、モデルごとに別の結果として保存されます。

### クライアントを引数で受け取る場合

クライアントのオブジェクトは内容を識別できないため、キーから除外します。

```python
@spot.mark(keygen=bs.KeyGen.ignore("client"))
def ask(question: str, client) -> str:
    ...
```

除外し忘れても誤った結果は返りませんが、キャッシュが効かず、`CacheBypassWarning` が表示されます。

## 2. SDK の応答オブジェクトをそのまま保存する

多くの SDK は、応答を pydantic モデルで返します。戻り値の型を書いておけば、登録なしで保存でき、キャッシュからも同じ型で返ります。

```python
from some_sdk.types import ChatResponse     # SDK の応答の型（pydantic モデル）

@spot.mark
def chat(prompt: str) -> ChatResponse:
    return client.chat(prompt)

response = chat("こんにちは")
print(response.usage.total_tokens)   # キャッシュから返った場合も、同じように属性を参照できる
```

必要な情報だけを保存したい場合は、自前の型に詰め替えます。保存サイズが小さくなり、SDK のバージョンアップの影響も受けにくくなります。

```python
from dataclasses import dataclass

@dataclass
class Answer:
    text: str
    input_tokens: int
    output_tokens: int

@spot.mark
def ask(prompt: str) -> Answer:
    r = client.chat(prompt)
    return Answer(r.text, r.usage.input_tokens, r.usage.output_tokens)
```

詳しくは [戻り値の保存と復元](../guides/serialization.md) を参照してください。

## 3. 構造化出力（Structured Output）

LLM に JSON を出力させて pydantic モデルで受け取るパターンも、同じように書けます。

```python
from pydantic import BaseModel

class Invoice(BaseModel):
    vendor: str
    total: float
    items: list[str]

@spot.mark(version="extract-v3")
def extract_invoice(document: str) -> Invoice:
    raw = client.generate_json(prompt=f"請求書の情報を抽出してください:\n{document}")
    return Invoice.model_validate_json(raw)
```

`Invoice` のフィールドを変えたときは、`version` を上げてください。

## 4. ストリーミング

```python
from typing import Iterator

@spot.mark
def stream(prompt: str) -> Iterator[str]:
    for chunk in client.stream(prompt):
        yield chunk.text

for text in stream("物語を書いてください"):
    print(text, end="", flush=True)
```

初回は API から届いた順に流れ、2 回目以降は保存した内容が再生されます。途中で終わったストリームは保存されません。詳しくは [ストリーミング](../guides/streaming.md) を参照してください。

## 5. 埋め込み（Embeddings）

RAG では、ドキュメントの埋め込み生成に最も費用と時間がかかります。テキストごとにキャッシュしておくと、ドキュメントを追加したときに、新しい分だけが計算されます。

```python
@spot.mark
def embed(text: str, model: str = "your-embedding-model") -> list[float]:
    return client.embed(model=model, input=text).vector

vectors = [embed(t) for t in documents]
```

!!! tip "バッチ API を使う場合"
    複数のテキストをまとめて送る API では、リスト全体が 1 つのキーになります（1 件でも変わると全体が再計算されます）。
    細かく再利用したい場合は、1 件ずつの関数をキャッシュするか、未計算の分だけをバッチに回す処理を自分で書いてください。

## 6. 回数制限を守る

```python
spot = bs.Spot("llm_app", tokens_per_minute=60)

@spot.mark                # 外側
@spot.consume(cost=1)     # 内側: キャッシュに無いときだけ消費する
def ask(prompt: str) -> str:
    ...

for p in prompts:         # 自動的に、毎分 60 回に収まる間隔で実行される
    ask(p)
```

LLM のトークン数（TPM）で制限したい場合は、[Rate Limiting](../guides/rate_limiting.md) の「引数に応じてコストを変える」を参照してください。

## 7. プロンプトのバージョン管理

プロンプトは「コード」の一部です。プロンプトを変えたのに古い結果が返ることを防ぐため、`version` と連動させます。

```python
import hashlib

PROMPT = "あなたは誠実なアシスタントです。質問に答えてください: {question}"
PROMPT_VERSION = hashlib.sha256(PROMPT.encode()).hexdigest()[:12]

@spot.mark(version=PROMPT_VERSION)
def ask(question: str) -> str:
    return client.generate(prompt=PROMPT.format(question=question)).text
```

プロンプトを書き換えると `version` が自動的に変わり、新しい結果が保存されます。古い結果は残るため、プロンプトを元に戻せば再びヒットします。

## 8. 途中で止まったバッチを再開する

大量の入力を処理するバッチでは、特別な仕組みは不要です。もう一度実行すれば、完了済みの分はキャッシュから返り、残りだけが実行されます。

```python
def run_batch(prompts: list[str]) -> list[str]:
    return [ask(p) for p in prompts]    # 何度実行しても、API が呼ばれるのは未完了の分だけ
```

!!! note "失敗した呼び出しは保存されません"
    関数が例外を送出した場合、何も保存されません。次回の実行で、その入力は再び実行されます。

## 9. 対話型アプリで応答を待たせない

```python
spot = bs.Spot("chat_app", save_sync=False)
```

結果をすぐに返し、保存はバックグラウンドで行います。アプリケーションの終了時に `spot.shutdown()`（または `with spot:`）で、未完了の保存を待ってください。Web アプリケーションでの構成は [Web Applications](web_apps.md) を参照してください。

## 10. 節約できたトークン数を集計する

フックを使うと、関数の中身を変えずに集計できます。

```python
from beautyspot.hooks import HookBase

class TokenTracker(HookBase):
    def __init__(self):
        self.spent = 0
        self.saved = 0

    def on_cache_miss(self, context):      # 実際に API を呼んだ
        self.spent += context.result.input_tokens + context.result.output_tokens

    def on_cache_hit(self, context):       # キャッシュで済んだ
        self.saved += context.result.input_tokens + context.result.output_tokens

tracker = TokenTracker()

@spot.mark(hooks=[tracker])
def ask(prompt: str) -> Answer:            # 上の「2.」で定義した Answer
    ...

print(f"消費: {tracker.spent} / 節約: {tracker.saved}")
```

複数のスレッドから呼ぶ場合は、`ThreadSafeHookBase` を使ってください。

## フレームワークと組み合わせる

LangChain や LlamaIndex などのフレームワークを使っている場合も、考え方は同じです。**フレームワークを呼び出す自分の関数**に `@spot.mark` を付けます。

```python
@spot.mark(version="chain-v1")
def run_chain(question: str) -> str:
    return chain.invoke({"question": question}).content
```

チェーンやエージェントの構成を変えたときは、`version` を上げてください（構成の変更は、引数からは検知できません）。
