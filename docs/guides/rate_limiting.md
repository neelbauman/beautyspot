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

RPM と TPM の両方を守りたい場合は、[リミッターを重ねます](#multiple-limits)。

## 複数の上限を同時に守る { #multiple-limits }

LLM の API には、たいてい「1 分あたりのリクエスト数」と「1 分あたりのトークン数」の両方に上限があります。上限ごとにリミッターを作り、`@spot.consume` を重ねて、それぞれに `limiter=` で渡します。

```python
import beautyspot as bs

spot = bs.Spot("llm")

requests = bs.Gcra(60)          # 毎分 60 リクエスト
tokens = bs.Gcra(100_000)       # 毎分 100,000 トークン

def estimate_tokens(prompt: str, **_) -> int:
    return max(1, len(prompt) // 4)

@spot.mark
@spot.consume(cost=1, limiter=requests)
@spot.consume(cost=estimate_tokens, limiter=tokens)
def ask(prompt: str) -> str:
    ...
```

* 呼び出しは、**すべての上限を満たす時刻**まで 1 度だけ待ちます。短いプロンプトが続く間はリクエスト数が、長いプロンプトが続く間はトークン数が効きます。
* `limiter=` を省略した `@spot.consume` は、これまでどおり Spot のリミッター（`tokens_per_minute`）を使います。
* 1 つのリミッターを、複数の関数や複数の Spot で共有できます。同じ API キーを使う関数には、同じリミッターを渡してください。
* `bs.Gcra` の最初の引数は「1 分間に使ってよい量」です。[`burst`](#burst) も指定できます（`bs.Gcra(60, burst=10)`）。
* `@spot.mark` は、いちばん外側に置きます（キャッシュヒット時に消費しないため）。

!!! note "重ねた `consume` は、1 回の予約にまとめられます"
    リミッターを 1 つずつ順番に待つと、上限を守れません。大きな呼び出しがトークンの上限で待っている間に、後ろに並んだ小さな呼び出しがリクエスト数の順番だけを先に確保し、待ちが明けた瞬間にまとめて実行されるためです（毎分 60 リクエストの上限で、60 秒間に 900 件以上が実行される例を確認しています）。

    `beautyspot` は、重ねた `@spot.consume` を 1 つにまとめ、すべてのリミッターを同じ瞬間に予約します。`@spot.consume` 同士を直接重ねた場合に限ります。間に別のデコレータを挟んだ場合や、独自のリミッター（`LimiterProtocol` の自作実装）を混ぜた場合、その部分は順番に待ちます。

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

## まとめて実行する（`burst`） { #burst }

既定では、上限に余裕があっても 1 件ずつ間隔を空けて実行します。毎分 60 の上限で 10 件を並列に呼ぶと、10 件目が実行されるのは 9 秒後です。

`burst` を指定すると、しばらく使っていなかった分を貯めておき、一度に使えます。

```python
# 毎分 60 まで。使っていなかった分は 10 まで貯まり、一度に使える
spot = bs.Spot("api_client", tokens_per_minute=60, burst=10)
```

* 単位は `cost` と同じです。`burst=10` なら、`cost=1` の呼び出し 10 件が待たずに実行されます。
* 使い切った後は、均等な間隔に戻ります。使わなかった分は、上限と同じ速さで `burst` まで回復します。
* 既定は `1`（最初の 1 回だけがすぐに実行される）です。指定できるのは 1 から `tokens_per_minute` までです。
* `cost` が 1 より大きい呼び出しは、貯まっている分が少しでも残っていれば実行されます。そのため、最大で呼び出し 1 回分だけ `burst` を超えることがあります。

!!! warning "API 側の上限より低く設定してください"
    長い目で見た消費量は `tokens_per_minute` を超えません。ただし、まとめて使った直後の 1 分間は、最大で `tokens_per_minute + burst` を消費します。

    API の上限が「1 分間に 60」の場合、`tokens_per_minute=60, burst=10` では最初の 1 分間に 70 回呼ぶことがあり、制限に当たる可能性があります。`tokens_per_minute=50, burst=10` のように、合計が API の上限に収まるよう設定してください。「1 秒あたり」の上限がある API では、`burst` をその値以下にしてください。

## 動作の詳細

リミッターは GCRA（Generic Cell Rate Algorithm）を使っています。

* **既定では、均等な間隔で実行されます。** 最初の 1 回はすぐに実行され、以降は上限に合わせた間隔（毎分 60 なら 1 秒ごと）になるよう待機します。しばらく呼び出しが無かった後でも、まとめて一気に実行されることはありません。まとめて実行したい場合は、[`burst`](#burst) を指定します。
* **上限を超えるコストはエラーになります。** 1 回の `cost` が `tokens_per_minute` を超える場合、どれだけ待っても実行できないため `ValueError` が送出されます。
* **軽量です。** 保持する状態は「次に実行してよい時刻」1 つだけです。
* `tokens_per_minute` を指定しなかった場合の既定値は `10000` です。`@spot.consume` を付けていない関数には、制限は適用されません。
