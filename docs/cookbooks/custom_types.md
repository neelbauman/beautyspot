# 🧩 Custom Types

独自の型や、ライブラリの型を戻り値として保存する方法です。

## まず確認: 登録が要らない型

次の型は、何もしなくても保存できます。戻り値の型アノテーションを書けば、同じ型で復元されます。

* pydantic モデル（v2）
* dataclass
* `Enum`、`NamedTuple`、`tuple`、`set`、`frozenset`
* NumPy 配列、pandas の DataFrame / Series（`pip install "beautyspot[data]"`）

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

## NumPy 配列・pandas DataFrame

登録は要りません。そのまま返せます。

```py
import numpy as np
import pandas as pd

@spot.mark
def embed_all(texts: list[str]) -> np.ndarray:
    ...

@spot.mark
def load_and_clean(csv_path: str) -> pd.DataFrame:
    ...
```

dtype・形状・インデックスは保たれます。1 MiB を超える結果は、自動的に blob ストレージ（ファイル）に保存されます。保存できない配列（object 型など）については、[配列と表データ](../guides/serialization.md#arrays-and-dataframes) を参照してください。

!!! note "以前のバージョンで `register_type` を使っていた場合"
    `np.ndarray` や `pd.DataFrame` を登録しているコードは、そのまま動きます（登録が優先されます）。登録を外すと保存形式が変わるため、既存のエントリは 1 度だけ再実行されます。

## 標準ライブラリの型

`Decimal` や `datetime` のように、文字列との相互変換がある型は 1 行で登録できます。

```python
from datetime import datetime
from decimal import Decimal

spot.register_type(Decimal, code=20, encoder=str, decoder=Decimal)
spot.register_type(datetime, code=21, encoder=datetime.isoformat, decoder=datetime.fromisoformat)
```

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

* 0〜119 の整数で、Spot の中で重複しないようにします（120〜127 は beautyspot が予約しています）。
* **一度使った番号を、別の型に付け替えないでください。** 過去のキャッシュが、別の型として読まれてしまいます。型を廃止した場合も、その番号は欠番にします。
* アプリケーションの起動時に、キャッシュを読む前に登録してください。未登録の状態で読み出すと、そのエントリは復元できません。

## 特定の関数だけで使う型

Spot 全体に登録したくない場合は、関数ごとにシリアライザを渡せます（[Task-specific Serializers](task_serializer.md)）。
