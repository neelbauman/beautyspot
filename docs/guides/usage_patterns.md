# Getting Started

5 分で `beautyspot` の基本を一通り確認します。

## 1. Spot を作り、関数に印を付ける

```python
import beautyspot as bs

spot = bs.Spot("my_app")

@spot.mark
def ask_llm(prompt: str) -> str:
    return call_expensive_api(prompt)

ask_llm("hello")   # 実行される
ask_llm("hello")   # キャッシュから返る
```

* **Spot** は「保存先」と「回数制限」をまとめたものです。`bs.Spot("my_app")` は、実行時のカレントディレクトリに `.beautyspot/my_app.db` を作ります（[場所を固定する](#beautyspot-dir)）。
* **mark** は「この関数の結果を保存する」という印です。同じ引数での 2 回目以降の呼び出しは、関数を実行せずに保存済みの結果を返します。プロセスを再起動しても同じです。

`async def` の関数にも、同じように使えます。

```python
@spot.mark
async def ask_llm_async(prompt: str) -> str:
    return await client.ask(prompt)
```

!!! note "`.beautyspot/` について"
    `beautyspot` が新しく作成したディレクトリには、キャッシュを誤ってコミットしないよう `.gitignore` が置かれます。
    キャッシュは平文で保存されるため、API の応答に秘密や個人情報が含まれる場合は、保存先のアクセス権で保護してください。

## 2. ロジックを変えたら `version` を上げる

キャッシュのキーは「関数名」「`version`」「引数の内容」で決まります。**関数の中身を書き換えても、キャッシュは無効になりません。**
プロンプトやモデルを変えて結果が変わるときは、`version` を上げます。

```python
@spot.mark(version="2026-01-prompt-v2")
def classify(text: str) -> str:
    ...
```

理由と仕組みは [キャッシュキーの仕組み](caching.md) を参照してください。

## 3. 型を書けば、型付きで返る

SDK が返す pydantic モデルや、自作の dataclass は、型登録なしで保存できます。
戻り値の型アノテーションを書いておけば、キャッシュからも同じ型で返ります。

```python
from pydantic import BaseModel

class Answer(BaseModel):
    text: str
    tokens: int

@spot.mark
def ask(prompt: str) -> Answer:
    return Answer(text="...", tokens=42)

ask("hi")   # Answer が返る（初回）
ask("hi")   # Answer が返る（キャッシュから復元）
```

対応している型と、アノテーションが無い場合の動作は [戻り値の保存と復元](serialization.md) を参照してください。

## 4. ストリーミング

ジェネレータ関数もそのまま `mark` できます。初回は流しながら蓄積し、最後まで読み切られたら保存します。

```python
from typing import Iterator

@spot.mark
def stream(prompt: str) -> Iterator[str]:
    for chunk in client.stream(prompt):
        yield chunk.text
```

詳しくは [ストリーミング](streaming.md) を参照してください。

## 5. 回数制限を守る

```python
spot = bs.Spot("my_app", tokens_per_minute=600)

@spot.mark                 # 外側: キャッシュ
@spot.consume(cost=1)      # 内側: 実際に実行されるときだけ消費する
def call_api(query: str) -> str:
    ...
```

**順序が重要です。** `mark` を外側に置くと、キャッシュヒット時には回数制限を消費しません。詳しくは [Rate Limiting](rate_limiting.md) を参照してください。

## 6. 保存を待つか、待たないか { #save_sync }

既定では、保存が完了してから結果を返します（`save_sync=True`）。保存に失敗した場合は例外になるため、「成功したのに保存されていなかった」ことに気づけます。

応答時間を優先したい場合は、保存をバックグラウンドに回せます。

```python
spot = bs.Spot("my_app", save_sync=False)

with spot:
    for prompt in prompts:
        ask_llm(prompt)      # 結果はすぐ返り、保存は裏で行われる
# with を抜けるとき、未完了の保存が終わるのを待ちます
```

| | `save_sync=True`（既定） | `save_sync=False` |
|---|---|---|
| 結果が返るタイミング | 保存の完了後 | 関数の完了直後 |
| 保存に失敗したとき | 例外が送出される | ERROR ログと `on_save_error` コールバック |
| 向いている用途 | バッチ処理、スクリプト | Web API、対話型の UI |

`with spot:` は保存の完了を待つだけで、Spot を終了しません。ブロックの後も同じ Spot を使い続けられます。
`with` を使えない場面では `spot.flush()` を呼びます（制限時間内に完了したかを `bool` で返します）。

バックグラウンド保存の失敗を監視ツールへ通知する方法は、[キャッシュキーの仕組み](caching.md#on_save_error) の「保存の失敗を検知する」を参照してください。

## 7. 手を入れられない関数をキャッシュする

ライブラリの関数など、デコレータを付けられない関数は `cached_run` で包みます。

```python
from external_lib import simulate

with spot.cached_run(simulate, version="v1") as cached_simulate:
    results = [cached_simulate(x) for x in range(10)]
```

`cached_run` は `mark` と同じオプション（`version`、`keygen`、`retention` など）を受け取ります。複数の関数を渡すと、タプルで返ります。

オブジェクトのメソッド（`client.fetch` など）や `functools.partial` も包めます。このとき、メソッドが束縛されているオブジェクトや、あらかじめ渡した引数も、キーに含まれます。SDK のクライアントのように内容を識別できないオブジェクトのメソッドは、そのままではキャッシュされず `CacheBypassWarning` が表示されます。「どのクライアントで呼んでも結果は同じ」と言える場合は、`self` を除外してください。

```python
with spot.cached_run(client.fetch, keygen=bs.KeyGen.ignore("self")) as fetch:
    fetch("q")
```

詳しくは [メソッドと `self`](caching.md#methods) を参照してください。

## 8. 保存された結果を見る・消す

```bash
beautyspot list  .beautyspot/my_app.db                   # 一覧
beautyspot show  .beautyspot/my_app.db <cache_key>       # 1 件の詳細
beautyspot clear .beautyspot/my_app.db --func ask_llm    # 特定の関数の結果を削除
```

詳しくは [CLI & Dashboard](cli.md) を参照してください。

---

## 知っておくと役立つこと

### 同名の関数は区別されます

キャッシュは関数の完全修飾名（`モジュール名.関数名`）で区別されます。別のモジュールにある同名の関数が、キャッシュを共有することはありません。`python a.py` のように実行したスクリプトの関数は、ファイル名を使って `a.関数名` として区別されます（[詳細](caching.md#script-identity)）。CLI の `--func` には、短い関数名と完全修飾名のどちらも指定できます。

```bash
beautyspot clear .beautyspot/my_app.db --func package_a.tasks.preprocess
```

関数を別のモジュールへ移動したり、名前を変えたりすると、それまでのキャッシュは参照されなくなります。

### 保存先を固定する（`BEAUTYSPOT_DIR`） { #beautyspot-dir }

既定の保存先は、**Spot を作成した時点の**カレントディレクトリの `.beautyspot/` です。同じスクリプトを別のディレクトリから実行すると（cron、IDE の実行ボタン、コンテナなど）、別の空のキャッシュが使われ、すべての呼び出しがもう一度実行されます。エラーや警告は出ません。

環境変数 `BEAUTYSPOT_DIR` を設定すると、どこから実行しても同じ場所に保存されます。コードは変えなくて構いません。

```bash
export BEAUTYSPOT_DIR=/var/cache/my_app
python scripts/batch.py        # /var/cache/my_app/my_app.db に保存される
beautyspot list                # CLI も同じ場所を見る
```

* `.beautyspot/` の代わりに使うディレクトリを指定します。`bs.Spot("my_app")` の DB は `$BEAUTYSPOT_DIR/my_app.db`、大きな結果は `$BEAUTYSPOT_DIR/blobs/my_app/` に保存されます。
* 絶対パスを指定してください。相対パスはカレントディレクトリから解決されるので、場所は固定されません。`~` は展開されます。
* `db=` や `storage_backend=` を明示した場合は、そちらが優先されます。
* 設定していなければ、これまでどおりカレントディレクトリの `.beautyspot/` です。

「保存したはずの結果が使われない」ときは、`echo $BEAUTYSPOT_DIR` と、実行したディレクトリを確認してください。

### 型ヒントと `isinstance` には `bs.Spot` を使います { #spot-type }

`bs.Spot` はクラスです。Spot を受け取る関数の型ヒントや、`isinstance` にそのまま使えます。

```python
def register(spot: bs.Spot) -> None:
    assert isinstance(spot, bs.Spot)
```

以前のバージョンでは `bs.Spot` が関数だったため、型には `bs.SpotType` という別の名前を使う必要がありました。`bs.SpotType` は今も使えます（`bs.Spot(...)` で作ったものは、すべて `bs.SpotType` でもあります）。

### 同時に来た同じ呼び出しは、1 回だけ実行されます

同じプロセスの中で、同じ引数の呼び出しが同時に発生した場合、実行されるのは 1 回だけです。他の呼び出しはその結果を待ちます（ストリーミングを除く）。
複数のプロセスやマシンにまたがる重複実行の抑止は行いません。

待っていた呼び出しは、それぞれ**別のコピー**を受け取ります。キャッシュから読んだときと同じで、1 か所で結果のリストや dict を書き換えても、他の呼び出しが受け取った値は変わりません。

待つ時間に上限はありません。実行中の呼び出しが終わるまで待ち、5 分ごとに警告ログを出します。実行中の呼び出しが例外で終われば、待っていた呼び出しも同じ例外をすぐに受け取ります。

一定時間で待つのをやめたい場合は、`herd_timeout` に秒数を指定します。超えると、待っていた側が `TimeoutError` を送出します。実行中の呼び出しは止まらず、終われば結果が保存されます。

```python
spot = bs.Spot("my_app", herd_timeout=60)  # 60 秒待って終わらなければ TimeoutError
```

!!! note "関数が固まる場合"
    `herd_timeout` は、待っている側を解放するだけです。固まった呼び出しそのものは止まりません。外部 API を呼ぶ関数には、クライアント側のタイムアウトを設定してください。

### 実行状況を集計する（フック）

キャッシュヒット・ミスの回数や、節約できたトークン数を集計したい場合は、フックを使います。

```python
from beautyspot.hooks import ThreadSafeHookBase

class Counter(ThreadSafeHookBase):
    def __init__(self):
        super().__init__()   # 必須: 内部ロックの初期化
        self.hits = 0
        self.misses = 0

    def on_cache_hit(self, context):
        self.hits += 1

    def on_cache_miss(self, context):
        self.misses += 1

counter = Counter()

@spot.mark(hooks=[counter])
def ask_llm(prompt: str) -> str:
    ...
```

`ThreadSafeHookBase` は、複数のスレッドから呼ばれても安全に集計できます。単一スレッドでしか使わない場合は `HookBase` で構いません。
フックが受け取る `context` には、`func_name`、`cache_key`、`args`、`kwargs`、`result`（ヒット時・ミス時）などが含まれます。フックの中で発生した例外は、ログに記録されるだけで、関数の実行には影響しません。

### テストで使う

テストでは、一時ディレクトリに保存先を作ると、テスト同士や本番のキャッシュと干渉しません。

```python
import pytest
import beautyspot as bs

@pytest.fixture
def spot(tmp_path):
    db = bs.SQLiteTaskDB(tmp_path / "test.db")
    spot = bs.Spot("test", db=db, storage_backend=bs.LocalStorage(tmp_path / "blobs"))
    yield spot
    spot.shutdown()
    db.shutdown()   # 自分で渡した DB は、自分で停止します
```

詳しくは [Testing](../cookbooks/testing.md) を参照してください。
