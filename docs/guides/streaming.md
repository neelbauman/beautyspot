# ストリーミング

LLM の応答を少しずつ受け取る「ストリーミング」も、そのままキャッシュできます。
ジェネレータ関数（`yield` を使う関数）に `@spot.mark` を付けるだけです。

```python
from typing import Iterator
import beautyspot as bs

spot = bs.Spot("my_app")

@spot.mark
def stream(prompt: str) -> Iterator[str]:
    for chunk in client.stream(prompt):
        yield chunk.text

for text in stream("こんにちは"):     # 初回: API から届いた順に流れる
    print(text, end="", flush=True)

for text in stream("こんにちは"):     # 2 回目: 保存した内容を再生する（API は呼ばれない）
    print(text, end="", flush=True)
```

## 動作

| | 動作 |
|---|---|
| **初回（キャッシュミス）** | 元のジェネレータが出した要素を、**その都度**呼び出し元へ流しながら蓄積します。最後まで読み切られた時点で、まとめて保存します |
| **2 回目以降（キャッシュヒット）** | 保存した要素を、同じ順序で再生します。元の関数は実行されません |

初回でも、応答全体の完了を待たずに最初の要素が届きます。ストリーミングの体験は損なわれません。

!!! note "再生は一瞬で終わります"
    キャッシュからの再生では、要素は待ち時間なしで順に返されます。元のストリームの時間間隔は再現しません。

## 途中で終わったストリームは保存されません

次の場合、そのストリームは**保存されません**。次回の呼び出しでは、関数が最初から再実行されます。

* 途中で例外が発生した（接続断、API エラーなど）
* 呼び出し元が途中で読むのをやめた（`break`、ジェネレータの `close()`）
* 非同期タスクがキャンセルされた

途中までの応答を「完全な応答」としてキャッシュしてしまうと、以後ずっと不完全な結果が返ることになるためです。

```python
for text in stream("長い質問"):
    if "STOP" in text:
        break            # ここで打ち切ると、このストリームは保存されない
```

!!! tip "途中で打ち切る可能性がある場合"
    「最初の数個だけ欲しい」という使い方では、キャッシュが効きません。全体をキャッシュしたい場合は、最後まで読み切ってください。

## 非同期のストリーム

`async def` のジェネレータにも対応しています。

```python
from typing import AsyncIterator

@spot.mark
async def stream(prompt: str) -> AsyncIterator[str]:
    async for chunk in client.stream(prompt):
        yield chunk.text

async for text in stream("こんにちは"):
    print(text, end="", flush=True)
```

## 構造化された要素

要素が pydantic モデルや dataclass の場合、`Iterator[T]` の `T` を書いておけば、再生時にも同じ型で返ります。

```python
from pydantic import BaseModel

class Chunk(BaseModel):
    index: int
    delta: str

@spot.mark
def stream(prompt: str) -> Iterator[Chunk]:
    for i, event in enumerate(client.stream(prompt)):
        yield Chunk(index=i, delta=event.text)
```

要素の扱いは、通常の戻り値と同じです（[戻り値の保存と復元](serialization.md)）。初回に流れる要素も、再生時と同じ値になるよう、保存形式を経由した値が返ります。

!!! warning "SDK のストリームイベントをそのまま `yield` する場合"
    SDK のイベント型が複数の型の和（`EventA | EventB | ...`）になっている場合、どの型に戻すかを決められないため、要素は dict として返ります（初回から一貫して）。
    必要な情報だけを取り出した自前の型（上の `Chunk` のようなもの）や文字列を `yield` するほうが、扱いやすく、保存サイズも小さくなります。

## レート制限との組み合わせ

通常の関数と同じく、`mark` を外側、`consume` を内側に置きます。キャッシュからの再生では、回数制限を消費しません。

```python
@spot.mark
@spot.consume(cost=1)
def stream(prompt: str) -> Iterator[str]:
    ...
```

## 知っておくべきこと

* **保存は、ストリーム全体を 1 件として行います。** 要素はメモリ上に蓄積されるため、終わりのないストリームや、極端に大きなストリームには向きません。
* **同時に来た同じ呼び出しは、それぞれ実行されます。** 通常の関数と違い、ストリームには「同時に来た同じ呼び出しを 1 回にまとめる」機能が働きません。
* **フック**は、`on_cache_miss` がストリームの完了後に、`on_cache_hit` が再生の開始前に呼ばれます。どちらも `context.result` は要素のリストです。途中で終わったストリームでは `on_cache_miss` は呼ばれません。
* **保存に失敗した場合**（`save_sync=True`）は、最後の要素を渡した後に例外が送出されます。
* **`send()` / `throw()` を使うジェネレータ**（双方向のやり取り）には対応していません。値を順に取り出す使い方だけを想定しています。

設計の背景は [設計判断とその理由](../design_decisions.md#streaming)を参照してください。
