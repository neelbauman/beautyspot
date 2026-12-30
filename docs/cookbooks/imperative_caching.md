# ⚡ Imperative Caching: `with cached_run`

ライブラリの関数や、ソースコードを変更できない関数を「その場限り」でキャッシュしたい場合に最適です。

**Scenario:**
シミュレーションライブラリ `simpy` の関数を実行したいが、パラメータが同じなら計算をスキップしたい。

```python
import beautyspot as bs
from external_lib import run_simulation  # 変更できない外部関数

spot = bs.Spot("simulation_env")

# コンテキスト内でのみ、run_simulation はキャッシュ機能を持つラッパーになります
# version="v1" を指定することで、将来ロジックが変わった時にキャッシュを無効化できます
with spot.cached_run(run_simulation, version="exp-v1") as cached_sim:
    
    # 1回目: 実行される (3秒)
    result1 = cached_sim(param_a=10, param_b=20)
    
    # 2回目: キャッシュから即座に返る (0秒)
    result2 = cached_sim(param_a=10, param_b=20)

print("Done!")

```

## 補足

* `cached_run` は `mark` と同じオプション（`version`、`keygen`、`retention`、`hooks` など）を受け取ります。
* 複数の関数を渡すと、ラッパーがタプルで返ります: `with spot.cached_run(f, g) as (cf, cg): ...`
* 外部の関数が、内容を識別できない引数（クライアントなど）を取る場合は、`keygen=bs.KeyGen.ignore("client")` で除外します。
* オブジェクトのメソッド（`client.fetch`）を渡した場合、そのオブジェクトもキーに含まれます。内容を識別できないオブジェクトで、結果がインスタンスに依存しない場合は `keygen=bs.KeyGen.ignore("self")` を指定します（[メソッドと `self`](../guides/caching.md#methods)）。
* 外部ライブラリをバージョンアップして結果が変わる可能性があるときは、`version` を変えてください。
