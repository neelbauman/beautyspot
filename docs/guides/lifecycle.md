# データのライフサイクル管理 (Lifecycle Management)

**既定では、キャッシュは無期限に保持されます。** 課金して得た結果が、知らないうちに期限切れで消えることはありません。

鮮度が必要なデータ（価格、検索結果、日次の集計など）には、保持期間（Retention）を指定します。期限を過ぎた結果はキャッシュミスとして扱われ、関数が再実行されます。

## 保持期間を指定する

### 関数ごとに指定する

```python
import beautyspot as bs

spot = bs.Spot("my_app")

# 7 日間保持（その後は再実行される）
@spot.mark(retention="7d")
def weekly_report(data):
    ...

# 12 時間保持
@spot.mark(retention="12h")
def search(query: str):
    ...

# 指定なし: 無期限に保持
@spot.mark
def ask_llm(prompt: str) -> str:
    ...
```

`retention` には、次の形式を指定できます。

| 形式 | 例 |
|---|---|
| 文字列（`d` = 日、`h` = 時間、`m` = 分） | `"7d"`, `"12h"`, `"30m"` |
| `datetime.timedelta` | `timedelta(hours=6)` |
| 整数（秒） | `3600` |

### 関数名のパターンでまとめて指定する (`LifecyclePolicy`)

個々のデコレータに書く代わりに、関数名のパターンで保持期間を決めることもできます。

```python
import beautyspot as bs
from beautyspot.lifecycle import LifecyclePolicy, Rule

policy = LifecyclePolicy(rules=[
    Rule(pattern="debug_*", retention="1h"),   # デバッグ用の関数は 1 時間
    Rule(pattern="*_tmp", retention="30m"),    # 一時的な計算は 30 分
    Rule(pattern="*_daily", retention="1d"),   # 日次の集計は 1 日
])

spot = bs.Spot("my_app", lifecycle_policy=policy)
```

* `pattern` は Unix シェル形式のワイルドカード（`*`, `?`）で、関数名に対して照合されます。
* ルールは**上から順に**評価され、最初にマッチしたものが適用されます。
* どのルールにもマッチしない関数の結果は、無期限に保持されます。全体に既定の期限を設けたい場合は、`default_retention` を指定します。

```python
policy = LifecyclePolicy(rules=[], default_retention="30d")
```

### 優先順位

1. `@spot.mark(retention=...)` の指定
2. `LifecyclePolicy` のルール（上から順に、最初にマッチしたもの）
3. `LifecyclePolicy` の `default_retention`（既定は無期限）

## 期限切れのデータはいつ消えるのか

期限を過ぎたデータは、**読み出されなくなります**（キャッシュミスとして扱われ、関数が再実行されます）。ただし、ディスク上のデータが削除されるのは、次のいずれかのときです。

### 手動で削除する (`beautyspot gc`)

```bash
beautyspot gc             # 期限切れのデータと、孤立したファイルを削除
beautyspot gc --dry-run   # 何が削除されるかを確認するだけ
```

定期的に実行する場合の例（crontab）:

```cron
0 3 * * * cd /path/to/project && beautyspot gc --force
```

### 自動で削除する (`gc_probability`)

長時間動き続けるプロセスでは、新しい結果を保存するたびに、一定の確率で掃除を走らせることができます。既定は `0.0`（無効）です。

```python
# 新しい結果を保存するたびに、1% の確率で掃除を行う
spot = bs.Spot("my_app", gc_probability=0.01)
```

* 掃除はバックグラウンドのスレッドで行われるため、関数の応答時間には影響しません。
* 複数のスレッドやプロセスから同時に起動された場合は、1 つだけが実行され、他はスキップされます。

## 無期限に保持する場合のディスク使用量

既定では結果が消えないため、長く使うとディスク使用量が増えていきます。次のコマンドで確認・整理できます。

```bash
beautyspot stats .beautyspot/my_app.db                 # 関数ごとの件数とサイズ
beautyspot prune .beautyspot/my_app.db --days 90       # 90 日以上前の結果を削除
beautyspot clear .beautyspot/my_app.db --func old_fn   # 使わなくなった関数の結果を削除
```

`version` を上げた後に残る古いバージョンの結果も、`prune` や `clear` で削除できます。詳しくは [CLI & Dashboard](cli.md) を参照してください。
