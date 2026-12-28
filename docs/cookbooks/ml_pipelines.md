# レシピ: データ処理・ML パイプライン

前処理や学習のように、各ステップに時間がかかるパイプラインで、中間結果をキャッシュするパターンです。

!!! note "このレシピの位置づけ"
    `beautyspot` の主な対象は、LLM や外部 API の呼び出しです。データ処理のパイプラインにも使えます。
    NumPy 配列や DataFrame を結果として保存するには、`pip install "beautyspot[data]"` でライブラリを入れてください
    （[配列と表データ](../guides/serialization.md#arrays-and-dataframes)）。

```py
import beautyspot as bs
import pandas as pd

spot = bs.Spot("ml_pipeline", save_sync=False)

@spot.mark(version="v1", keygen=bs.KeyGen.path_stat("raw_path"))
def preprocess(raw_path: str) -> pd.DataFrame:
    # 巨大な特徴量の生成
    return features

@spot.mark(version="v1")
def train(features: pd.DataFrame, learning_rate: float = 0.01) -> dict:
    # 学習
    return metrics

def main():
    with spot:
        # preprocess の保存（ファイルへの書き込みやアップロード）を待たずに、
        # すぐに train を開始できる
        features = preprocess("data/raw.parquet")
        metrics = train(features)

    # with を抜けた時点で、すべての保存が完了している
    print(metrics)
```

## ポイント

* **入力ファイルの変更を検知する:** `KeyGen.path_stat("raw_path")` を指定すると、ファイルのサイズや更新日時が変わったときに再実行されます。中身で厳密に判定したい場合は `KeyGen.file_content` を使います。
* **大きな配列を引数に渡す場合:** 引数の内容からキーを作るため、配列全体のハッシュ計算が毎回行われます。大きなデータは、配列そのものではなく、ファイルパスや ID を引数にするほうが効率的です。
* **大きな結果:** 1 MiB を超える結果は、自動的にファイル（blob）として保存されます。
* **ロジックを変えたら `version` を上げる:** 前処理のロジックを変えた場合、`preprocess` の `version` を上げます。`train` は、引数（特徴量）が変われば自動的に別の呼び出しになります。
