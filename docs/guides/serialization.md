# 戻り値の保存と復元

関数の戻り値は、[MessagePack](https://msgpack.org/) 形式でディスクに保存されます。
このページでは、どんな値を保存できるか、キャッシュから何が返るかを説明します。

!!! note "引数と戻り値は別の話です"
    * **引数**は、キャッシュの**キー**を作るために使われます → [キャッシュキーの仕組み](caching.md)
    * **戻り値**は、ディスクに**保存**されます → このページ

## 設定なしで保存できる値

| 種類 | 例 | 保存される形 |
|---|---|---|
| 基本型 | `None`, `bool`, `int`, `float`, `str`, `bytes` | そのまま |
| コンテナ | `list`, `dict`（キーは文字列以外も可） | そのまま |
| タプル・集合 | `tuple`, `set`, `frozenset` | リスト |
| pydantic モデル（v2） | SDK の応答オブジェクトなど | フィールドの dict |
| dataclass | 自作のデータ型 | フィールドの dict |
| `Enum` | | 値（`.value`） |
| `NamedTuple` | | リスト |
| NumPy 配列 | `np.ndarray`（埋め込みベクトルなど） | `.npy` 形式のバイナリ |
| pandas | `DataFrame`、`Series` | Arrow 形式のバイナリ |

これらを自由に入れ子にできます（`list[Answer]`、`dict[str, tuple[int, Answer]]`、配列をフィールドに持つ dataclass など）。

保存されるのは**データだけ**です。クラスの名前や場所は保存しません。そのため、クラスを別のモジュールへ移動したり改名したりしても、過去のキャッシュを読めます。また、キャッシュを読み込むことで任意のコードが実行されることもありません（[pickle を使わない理由](../design_decisions.md#pickle)）。

## 戻り値の型を書くと、その型で返ります

保存されたデータをどの型に戻すかは、**関数の戻り値アノテーション**で決まります。

```python
from pydantic import BaseModel
import beautyspot as bs

spot = bs.Spot("my_app")

class Answer(BaseModel):
    text: str
    tokens: int

@spot.mark
def ask(prompt: str) -> Answer:
    return Answer(text="...", tokens=42)

ask("hi")   # Answer(text='...', tokens=42)
ask("hi")   # Answer(text='...', tokens=42)  ← キャッシュから復元
```

復元できるアノテーションは次のとおりです。

| アノテーション | 復元される型 |
|---|---|
| pydantic モデル / dataclass / `NamedTuple` / `Enum` | そのクラス |
| `tuple[int, str]`, `tuple[int, ...]` | タプル |
| `set[T]`, `frozenset[T]` | 集合 |
| `list[T]`, `dict[K, V]` | 要素を `T` / `V` として復元 |
| `T | None`（`Optional[T]`） | `None` または `T` |
| `Iterator[T]`, `AsyncIterator[T]` など | 各要素を `T` として復元（[ストリーミング](streaming.md)） |

### アノテーションが無い場合

戻り値の型を書いていない関数では、保存された形のまま（dict やリスト）で返ります。

```python
@spot.mark
def ask(prompt: str):                # アノテーションなし
    return Answer(text="...", tokens=42)

ask("hi")   # {'text': '...', 'tokens': 42}   ← 初回から dict
ask("hi")   # {'text': '...', 'tokens': 42}
```

## 初回も 2 回目以降も、同じ値が返ります

上の例で、**初回から** dict が返っていることに注目してください。

`beautyspot` は、関数を実行した直後に結果を保存形式へ変換し、**そこから復元した値**を呼び出し元へ返します。つまり、呼び出し元が受け取る値は、初回も 2 回目以降も同じです。

これは「1 回目は動くのに、2 回目（キャッシュヒット時）だけ壊れる」という、キャッシュに特有の不具合を防ぐためです。たとえば、アノテーションなしでタプルを返す関数は、初回からリストを返します。キャッシュの有無で動作が変わることはありません。

型付きで受け取りたい場合は、戻り値のアノテーションを書いてください。

!!! note "返される値は、関数が返したオブジェクトとは別のものです"
    呼び出し元が受け取るのは復元されたコピーです。関数の中で保持しているオブジェクトと、同一（`is`）ではありません。
    また、pydantic モデルの private 属性や、dataclass のフィールドではない属性は保存されません。

## 復元できないとき

| 状況 | 動作 |
|---|---|
| クラスの定義を変えて、保存済みのデータと合わなくなった | そのエントリはキャッシュミスとして扱われ、関数が再実行されます（WARNING ログ） |
| アノテーションが `A | B` のように、どちらに戻すか決められない | 復元せず、dict やリストのまま返します（初回から一貫して。WARNING ログが 1 度出ます） |
| 保存できない値を返した | `SerializationError`（次節） |

!!! tip "フィールドを追加したとき"
    必須のフィールドを追加すると、古いエントリは復元に失敗し、再実行されます。既定値のあるフィールドを追加した場合は、古いエントリも既定値で復元されます。
    意味が変わる変更をしたときは、`version` を上げて明示的に無効化するのが確実です。

## 配列と表データ { #arrays-and-dataframes }

NumPy 配列と pandas の DataFrame / Series も、登録なしでそのまま返せます。

```py
import numpy as np
import pandas as pd

@spot.mark
def embed(texts: list[str]) -> np.ndarray:
    return embedding_model.encode(texts)      # dtype と形状を保って保存されます

@spot.mark
def fetch_prices(symbol: str) -> pd.DataFrame:
    return api.history(symbol)                # インデックスや列の型も保たれます
```

必要なライブラリは、次の extra でまとめて入ります。

```bash
pip install "beautyspot[data]"   # numpy, pandas, pyarrow
```

| 値 | 保存形式 | 必要なライブラリ |
|---|---|---|
| `np.ndarray` | `.npy`（pickle なし） | numpy |
| `pd.DataFrame`、`pd.Series` | Arrow IPC | pandas、pyarrow |

* **忠実に復元されます。** 配列の dtype・形状、DataFrame の列の型・インデックス（MultiIndex を含む）・タイムゾーン・カテゴリ、Series の名前が保たれます。
* **NumPy のスカラーは Python の値になります。** `np.int64(3)` は `3`、`np.float32(0.5)` は `0.5` として返ります（初回から一貫して）。
* **忠実に保存できない値は、保存を拒否します。** 次の値を返すと `SerializationError` になります。黙って変形した値を保存することはありません。
    * object 型の配列（`np.array([1, "a"], dtype=object)`）
    * ndarray の派生型（`MaskedArray` など。マスクが失われるため。`np.asarray(...)` で変換すれば保存できます）
    * 型の混在した列や、重複した列名を持つ DataFrame
* **`DataFrame.attrs` は保存されません。**
* **pyarrow が無い環境で DataFrame を返すと、**インストール方法を示す `SerializationError` になります。配列だけなら numpy があれば足ります。
* **保存したときのライブラリが無い環境で読むと、**そのエントリはキャッシュミスとして扱われ、関数が再実行されます。

配列や表データの保存形式も「データ」だけです。形式を表す番号とバイナリを保存し、クラスの名前や場所は保存しません。

## 保存できない値

上記以外の型（`Decimal`、`datetime`、独自のクラスなど）を返すと、`SerializationError` になります。

```text
SerializationError: Object of type 'Decimal' is not serializable.
Value: 19.99...
Hint: dataclasses, pydantic models, enums, sets, numpy arrays and pandas DataFrames are supported out of the box. For other types, use `spot.register(...)`.
```

* `save_sync=True`（既定）: 例外が送出されます。関数は実行済みですが、結果は保存されていません。
* `save_sync=False`: 関数の結果はそのまま返り、保存の失敗が ERROR ログと `on_save_error` で通知されます。

対処は、次のいずれかです。

1. **dataclass や pydantic モデルに変換して返す**（推奨）。保存形式がコードから見て明確になります。
2. **変換方法を登録する**（次節）。

## 変換方法を登録する (`spot.register_type`)

`Decimal` のように、自分で定義していない型を保存したい場合は、バイト列または基本型への変換方法を登録します。

```python
from decimal import Decimal

spot.register_type(Decimal, code=20, encoder=str, decoder=Decimal)
```

* `code` は 0〜119 の整数で、Spot の中で一意である必要があります（120〜127 は、配列・表データの組み込み形式のために予約されています）。**一度使った番号を別の型に付け替えないでください**（過去のキャッシュが別の型として読まれます）。
* `encoder` は、バイト列か、上の表にある保存可能な値（dict など）を返します。
* 登録した型は、戻り値アノテーションが無くても元の型で復元されます。
* 登録した型は、組み込みの変換（dataclass / pydantic / NumPy 配列 / DataFrame など）より優先されます。

自作のクラスには、デコレータ形式も使えます。

```python
@spot.register(
    code=21,
    encoder=lambda obj: {"x": obj.x, "y": obj.y},
    decoder=lambda data: Point(data["x"], data["y"]),
)
class Point:
    def __init__(self, x, y):
        self.x = x
        self.y = y
```

ほかの例は [Custom Types](../cookbooks/custom_types.md) にあります。

## 大きな結果の保存先

結果は、サイズに応じて自動的に保存先が決まります。

| サイズ | 保存先 |
|---|---|
| 1 MiB 以下 | SQLite のデータベース内 |
| 1 MiB を超える | blob ストレージ（既定では `.beautyspot/blobs/<name>/` のファイル） |

しきい値は `bs.Spot(..., blob_threshold=...)`（バイト数）で変更できます。常にどちらかに固定したい場合は、`save_blob=True` / `save_blob=False` を `bs.Spot(...)` または `@spot.mark(...)` に指定します。

## 関数ごとにシリアライザを差し替える（上級者向け）

`mark` や `cached_run` の `serializer` 引数に、`dumps(obj) -> bytes` と `loads(data) -> obj` を持つオブジェクトを渡すと、その関数だけ別のシリアライザを使えます。特定の関数でしか使わない型を、Spot 全体に登録せずに扱いたい場合に使います（[Task-specific Serializers](../cookbooks/task_serializer.md)）。

!!! danger "pickle ベースのシリアライザを使うと、安全性の保証は失われます"
    pickle のデータは、読み込むだけで任意のコードを実行できます。pickle ベースのシリアライザを使う関数については、
    「キャッシュを読んでもコードは実行されない」という `beautyspot` の保証は適用されません。
    キャッシュの保存先（ディレクトリやバケット）に書き込めるのが自分だけである場合に限って使用してください。
    また、クラスの移動・改名やライブラリの更新で、過去のキャッシュが読めなくなることがあります。
