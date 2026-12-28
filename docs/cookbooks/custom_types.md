# 🧩 Custom Types

独自の型や、ライブラリの型を戻り値として保存する方法です。

## まず確認: 登録が要らない型

次の型は、何もしなくても保存できます。戻り値の型アノテーションを書けば、同じ型で復元されます。

* pydantic モデル（v2）
* dataclass
* `Enum`、`NamedTuple`、`tuple`、`set`、`frozenset`

```python
from dataclasses import dataclass
import beautyspot as bs

spot = bs.Spot("my_app")

@dataclass
class Result:
    score: float
    labels: list[str]

@spot.mark
def analyze(text: str) -> Result:
    return Result(score=0.9, labels=["positive"])
```

詳しくは [戻り値の保存と復元](../guides/serialization.md) を参照してください。以降は、それ以外の型を扱う方法です。

## NumPy 配列

```python
import io
import numpy as np

def encode_ndarray(arr: np.ndarray) -> bytes:
    with io.BytesIO() as f:
        np.save(f, arr, allow_pickle=False)
        return f.getvalue()

def decode_ndarray(data: bytes) -> np.ndarray:
    with io.BytesIO(data) as f:
        return np.load(f, allow_pickle=False)

spot.register_type(np.ndarray, code=20, encoder=encode_ndarray, decoder=decode_ndarray)

@spot.mark
def embed_all(texts: list[str]) -> np.ndarray:
    ...
```

!!! warning "`allow_pickle=False` を指定してください"
    `np.load` は、既定の設定によっては pickle を読み込みます。`allow_pickle=False` を明示することで、「キャッシュを読んでもコードは実行されない」という性質を保てます。

## pandas DataFrame

Parquet 形式で保存します（`pyarrow` が必要です）。

```python
import io
import pandas as pd

def encode_df(df: pd.DataFrame) -> bytes:
    with io.BytesIO() as f:
        df.to_parquet(f)
        return f.getvalue()

def decode_df(data: bytes) -> pd.DataFrame:
    with io.BytesIO(data) as f:
        return pd.read_parquet(f)

spot.register_type(pd.DataFrame, code=21, encoder=encode_df, decoder=decode_df)

@spot.mark
def load_and_clean(csv_path: str) -> pd.DataFrame:
    ...
```

1 MiB を超える結果は、自動的に blob ストレージ（ファイル）に保存されます。

## 自作のクラス

dataclass や pydantic モデルにできないクラスは、デコレータで登録します。`encoder` は、保存可能な値（dict など）かバイト列を返します。

```python
@spot.register(
    code=22,
    encoder=lambda obj: {"summary": obj.summary},
    decoder=lambda data: Report(data["summary"]),
)
class Report:
    def __init__(self, summary: dict):
        self.summary = summary
```

## `code` の決め方

* 0〜127 の整数で、Spot の中で重複しないようにします。
* **一度使った番号を、別の型に付け替えないでください。** 過去のキャッシュが、別の型として読まれてしまいます。型を廃止した場合も、その番号は欠番にします。
* アプリケーションの起動時に、キャッシュを読む前に登録してください。未登録の状態で読み出すと、そのエントリは復元できません。

## 特定の関数だけで使う型

Spot 全体に登録したくない場合は、関数ごとにシリアライザを渡せます（[Task-specific Serializers](task_serializer.md)）。
