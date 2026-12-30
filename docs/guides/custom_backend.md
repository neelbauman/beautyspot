# 保存先や部品の差し替え（上級者向け）

!!! note "ほとんどの場合、このページは必要ありません"
    `bs.Spot("my_app")` だけで、SQLite とローカルディスクを使った永続キャッシュが動きます。
    このページは、保存先を変えたい場合や、独自のバックエンドを実装したい場合のためのものです。

`beautyspot` の内部は、差し替え可能な部品で構成されています。`bs.Spot(...)` の引数に渡すと、既定の部品の代わりに使われます。

| 引数 | 役割 | 既定 |
|---|---|---|
| `db` | 結果のメタデータと、小さな結果の保存 | `SQLiteTaskDB(".beautyspot/<name>.db")` |
| `storage_backend` | 大きな結果（blob）の保存 | DB の隣: `LocalStorage("<DB のディレクトリ>/blobs/<DB の名前>")`（既定の DB では `.beautyspot/blobs/<name>`） |
| `serializer` | 戻り値とバイト列の変換 | `MsgpackSerializer()` |
| `limiter` | 回数制限 | `Gcra(tokens_per_minute=...)` |
| `storage_policy` | 結果を DB と blob のどちらに保存するかの判定 | サイズで自動判定（1 MiB） |
| `lifecycle_policy` | 保持期間の決定 | 無期限 |

## 保存先のパスを変える

```python
import beautyspot as bs

db = bs.SQLiteTaskDB("/var/cache/my_app/cache.db")
spot = bs.Spot("my_app", db=db)
```

大きな結果（blob）は、**DB の隣**に置かれます。場所は DB のファイルの場所だけから決まり、Spot の名前には依存しません。

| DB のファイル | blob のディレクトリ |
|---|---|
| `.beautyspot/my_app.db`（既定） | `.beautyspot/blobs/my_app/` |
| `/var/cache/my_app/cache.db` | `/var/cache/my_app/blobs/cache/` |
| `data/cache.sqlite`（拡張子が `.db` 以外） | `data/blobs/cache.sqlite/` |

`beautyspot` の CLI（`show` / `clean` / `gc` など）も同じ規則で blob を探すので、DB の場所を変えても追加の指定は要りません。blob を別の場所に置きたい場合だけ、`storage_backend=` を指定します（その場合、`beautyspot clean` には `--blob-dir` で場所を伝えます）。

```python
spot = bs.Spot(
    "my_app",
    db=db,
    storage_backend=bs.LocalStorage("/mnt/large/my_app_blobs"),
)
```

!!! note "置き場所を決められない場合"
    * 同じディレクトリに `app.db` と、拡張子のない `app` という 2 つの DB があると、blob の置き場所が重なります。この場合は `ValidationError` になるので、どちらかの名前を変えるか、`storage_backend=` を指定してください。
    * ファイルを持たない DB（独自の `TaskDB` 実装）で `storage_backend=` を省略すると、blob は `.beautyspot/unmanaged/<name>/` に置かれます。CLI の `gc` はこのディレクトリに触れません。

!!! warning "渡した部品は、自分で片付けます"
    `db=` で渡した DB は、`spot.shutdown()` では停止しません（複数の Spot で 1 つの DB を共有できるようにするためです）。
    不要になったら `db.shutdown()` を呼んでください。`bs.Spot("my_app")` が内部で作成した DB は、`spot.shutdown()` で一緒に停止します。

## 大きな結果を S3 に保存する

```bash
pip install "beautyspot[s3]"
```

```python
import beautyspot as bs
from beautyspot.storage import S3Storage

spot = bs.Spot(
    "my_app",
    storage_backend=S3Storage("s3://my-bucket/beautyspot/my_app"),
)
```

* メタデータと小さな結果（1 MiB 以下）は、引き続きローカルの SQLite に保存されます。すべての結果を S3 に置きたい場合は `save_blob=True` を指定します。
* `S3Storage` の第 2 引数（`s3_opts`）は、`boto3.client("s3", ...)` にそのまま渡されます。S3 互換のストレージを使う場合は `endpoint_url` などを指定します（[Cloud Storage](../cookbooks/cloud_storage.md)）。
* 認証情報は、boto3 の標準的な方法（環境変数、設定ファイル、IAM ロール）で解決されます。

## 独自の DB バックエンドを実装する

`bs.TaskDBBase` を継承し、4 つのメソッドを実装します。次の例は、メモリ上に保存する DB です（テストや、永続化が不要なスクリプト向け）。

```python
from datetime import datetime, timezone
from typing import Any, Optional

import beautyspot as bs


class MemoryTaskDB(bs.TaskDBBase):
    """メモリ上に保存する DB。プロセスが終了すると内容は失われます。"""

    def __init__(self):
        self._rows: dict[str, dict[str, Any]] = {}

    def init_schema(self):
        pass  # 準備するものは無い

    def get(self, cache_key: str, *, include_expired: bool = False):
        row = self._rows.get(cache_key)
        if row is None:
            return None
        expires_at = row["expires_at"]
        if not include_expired and expires_at is not None:
            if expires_at <= datetime.now(timezone.utc):
                return None  # 期限切れは「無い」ものとして扱う
        return row

    def save(
        self,
        cache_key: str,
        func_name: str,
        func_identifier: Optional[str],
        input_id: str,
        version: Optional[str],
        result_type: str,
        content_type: Optional[str],
        result_value: Optional[str] = None,
        result_data: Optional[bytes] = None,
        expires_at: Optional[datetime] = None,
    ):
        # 同じキーで何度呼ばれても、上書きするだけ (Upsert)
        self._rows[cache_key] = {
            "func_name": func_name,
            "func_identifier": func_identifier or func_name,
            "input_id": input_id,
            "version": version,
            "result_type": result_type,
            "content_type": content_type,
            "result_value": result_value,
            "result_data": result_data,
            "expires_at": expires_at,
        }

    def delete(self, cache_key: str) -> bool:
        return self._rows.pop(cache_key, None) is not None
```

```python
spot = bs.Spot("memory_app", db=MemoryTaskDB())

@spot.mark
def double(x: int) -> int:
    return x * 2

double(10)   # 実行される
double(10)   # メモリ上のキャッシュから返る
```

### 実装の要件

* **スレッドセーフであること。** `save_sync=False` や非同期関数では、複数のスレッドから呼ばれます。
* **`init_schema()` は何度呼ばれてもよいこと。** Spot を作成するたびに呼ばれます。
* **`save()` は上書きであること。** 同じキーで複数回呼ばれることがあります。
* **`get()` は期限切れを返さないこと。** `include_expired=False` のとき、`expires_at` を過ぎた行は `None` を返します。
* **`func_identifier` を保存すること。** 関数の完全修飾名です。同名の関数を区別するために使われます。

### メンテナンス機能（任意）

CLI や `gc` に対応させる場合は、`delete_expired`、`prune`、`delete_all`、`get_blob_refs`、`get_keys_start_with` などを実装します。`TaskDBBase` には何もしない既定の実装があるため、必要なものだけ上書きすれば十分です。`SQLiteTaskDB`（`src/beautyspot/db.py`）の実装が参考になります。

## 独自のストレージバックエンドを実装する

`bs.BlobStorageBase` を継承し、次のメソッドを実装します。

| メソッド | 役割 |
|---|---|
| `save(key, data) -> str` | データを保存し、場所を表す文字列を返す |
| `load(location) -> bytes` | `save` が返した場所から読み出す |
| `delete(location)` | 削除する（存在しなくてもエラーにしない） |
| `list_keys()` | 保存されているすべての場所を列挙する（`gc` で使用） |
| `get_mtime(location) -> float` | 最終更新時刻を返す（`gc` が、書き込み中のファイルを消さないために使用） |

!!! danger "`list_keys()` は、自分が保存したものだけを返してください"
    `gc` は、`list_keys()` が返したもののうち、DB から参照されていないものを削除します。
    他の用途のファイルが混ざる場所（共有のバケットなど）では、専用のプレフィックスに限定して列挙してください。

## リミッターを差し替える

`consume(cost)` と `consume_async(cost)` を持つオブジェクトを `limiter=` に渡します。複数のプロセスで上限を共有したい場合（Redis を使うなど）は、ここで独自の実装を注入します。

```python
class MyLimiter:
    def consume(self, cost: int) -> None: ...
    async def consume_async(self, cost: int) -> None: ...

spot = bs.Spot("my_app", limiter=MyLimiter())
```
