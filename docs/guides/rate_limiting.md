# Rate Limiting

`beautyspot` には、API の回数制限を守るためのリミッターが組み込まれています。
制限を超えそうになると、関数の実行を自動的に待たせます。

## 基本的な使い方

### 1. Spot に上限を設定する

`tokens_per_minute` に「1 分間に使ってよい量」を指定します。

```python
import beautyspot as bs

# 1 分間に 60 まで（おおよそ 1 秒に 1 回）
spot = bs.Spot("api_client", tokens_per_minute=60)
```

### 2. 関数にコストを設定する

`@spot.consume` で、その関数を 1 回実行するのに必要な量を指定します。

```python
@spot.mark
@spot.consume(cost=1)       # 1 回の実行で 1 消費
def call_endpoint(query: str) -> str:
    ...

@spot.mark
@spot.consume(cost=5)       # 重いエンドポイントは 5 消費
def call_heavy_endpoint(query: str) -> str:
    ...
```

この例では、`call_endpoint` は毎分 60 回、`call_heavy_endpoint` は毎分 12 回まで実行できます。上限は Spot 全体で共有されるため、両方を混ぜて呼ぶと、合計が毎分 60 に収まるように調整されます。

!!! warning "デコレータの順序"
    **`mark` を外側、`consume` を内側**に置いてください。

    ```python
    @spot.mark              # 外側: まずキャッシュを確認する
    @spot.consume(cost=1)   # 内側: 実際に実行されるときだけ消費する
    def call(query): ...
    ```

    逆にすると、キャッシュヒット時にも回数制限を消費し、不要な待ち時間が発生します。

## 「トークン」の意味は自由に決められます

`tokens_per_minute` と `cost` の単位は、利用者が決めます。

| 守りたい制限 | `tokens_per_minute` | `cost` |
|---|---|---|
| 1 分あたりのリクエスト数（RPM） | RPM の値 | `1` |
| 1 分あたりの LLM トークン数（TPM） | TPM の値 | 推定トークン数を返す関数 |

### 引数に応じてコストを変える

`cost` に関数を渡すと、呼び出しごとにコストを計算できます。関数は、元の関数と同じ引数を受け取ります。

```python
def estimate_tokens(prompt: str, **_) -> int:
    return max(1, len(prompt) // 4)      # おおまかな見積もり

spot = bs.Spot("llm", tokens_per_minute=90_000)

@spot.mark
@spot.consume(cost=estimate_tokens)
def ask(prompt: str) -> str:
    ...
```

RPM と TPM の両方を守りたい場合は、厳しいほうに合わせて設定してください（1 つの Spot が持つリミッターは 1 つです）。

## 非同期の関数

`async def` の関数でも同じように使えます。待機は `await asyncio.sleep(...)` で行われ、イベントループを止めません。

```python
@spot.mark
@spot.consume(cost=1)
async def fetch(url: str) -> str:
    ...
```

ジェネレータ関数（[ストリーミング](streaming.md)）にも使えます。この場合、最初の要素が要求された時点で消費されます。

## 制限が適用される範囲

リミッターの状態は、**プロセスのメモリ上**で管理されます。

* 同じプロセス内のスレッドや非同期タスクの間では、上限が共有されます。
* **複数のプロセス**（Gunicorn の複数ワーカーなど）では、プロセスごとに独立して上限が適用されます。全体の上限が毎分 100 でワーカーが 4 つなら、各 Spot には `25` 前後を設定してください。
* プロセスを再起動すると、状態はリセットされます。

## 動作の詳細

リミッターは GCRA（Generic Cell Rate Algorithm）を使っています。

* **均等な間隔で実行されます。** 最初の 1 回はすぐに実行され、以降は上限に合わせた間隔（毎分 60 なら 1 秒ごと）になるよう待機します。しばらく呼び出しが無かった後でも、まとめて一気に実行されることはありません（バーストしません）。
* **上限を超えるコストはエラーになります。** 1 回の `cost` が `tokens_per_minute` を超える場合、どれだけ待っても実行できないため `ValueError` が送出されます。
* **軽量です。** 保持する状態は「次に実行してよい時刻」1 つだけです。
* `tokens_per_minute` を指定しなかった場合の既定値は `10000` です。`@spot.consume` を付けていない関数には、制限は適用されません。
