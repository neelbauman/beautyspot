# serializer

`beautyspot.serializer` モジュールは、計算結果やオブジェクトツリーを永続化可能なバイナリ形式に変換するための、安全で拡張可能なシリアライゼーション機構を提供します。

::: beautyspot.serializer

## プロトコル定義

`beautyspot` では、特定のクラスに依存しない疎結合な設計を維持するため、2つのプロトコルを定義しています。

### 1. SerializerProtocol

シリアライザーが実装すべき最小限のインターフェースです。

* `dumps(obj: Any) -> bytes`: オブジェクトをバイナリに変換します。
* `loads(data: bytes) -> Any`: バイナリをオブジェクトに復元します。

### 2. TypeRegistryProtocol

カスタム型の登録を受け入れるためのインターフェースです。

* `register(type_class, code, encoder, decoder)`: 特定の型に対して、一意の識別コード（0-119）と変換ロジックを紐付けます。120-127 は組み込み形式のために予約されています。

## MsgpackSerializer クラス

MessagePack をバックエンドに使用した、本ライブラリの標準シリアライザーです。

### 技術的特徴

* **スレッドセーフ設計**:
内部的な `threading.Lock` により、レジストリの更新、LRU キャッシュの操作、サブクラス解決が保護されています。これにより、バックグラウンドでの非同期保存中であっても安全に共有・利用が可能です。
* **知的なサブクラス解決**:
登録されていない型が渡された場合、そのクラスの MRO (Method Resolution Order) をスキャンして、登録済みの基底クラスが存在するかを確認します。
* **LRU キャッシュによる最適化**:
サブクラス解決の結果は内部でキャッシュされます。動的な型生成（namedtuples や Pydantic モデルなど）によるメモリ肥大化を防ぐため、最大サイズ（デフォルト 1024）を超えると古いエントリから自動的に破棄されます。

### 設定なしで扱える型

基本型とコンテナに加えて、次の型は登録なしでシリアライズできます。保存されるのはデータだけで、クラスの名前や場所は含まれません。

| 型 | 保存される形 |
| --- | --- |
| `set` / `frozenset` | リスト |
| `Enum` | 値（`.value`） |
| dataclass | フィールドの dict |
| pydantic モデル (v2) | `model_dump(mode="json")` の結果 |
| NumPy のスカラー | Python のスカラー（`.item()`） |

元の型への復元は、シリアライザではなく [`beautyspot.restore`](restore.md) が、関数の戻り値アノテーションに従って行います。登録済みの型がある場合は、そちらが優先されます。

### 配列・表データの組み込み形式

次の値は、標準的なバイナリ形式に変換し、予約済みの拡張コードを付けて保存します（`beautyspot._data`）。こちらは戻り値アノテーションによらず、元の型で復元されます。

| 拡張コード | 値 | 形式 |
| --- | --- | --- |
| 120 | `numpy.ndarray` | `.npy`（`allow_pickle=False`） |
| 121 | `pandas.DataFrame` | Arrow IPC stream（pyarrow が必要） |
| 122 | `pandas.Series` | Arrow IPC stream（pyarrow が必要） |

拡張コードは保存形式の識別子で、クラスの場所ではありません。numpy / pandas / pyarrow は、該当する値を扱うときにだけ参照されます（`pip install "beautyspot[data]"`）。

### カスタム型の登録手順

```python
from beautyspot.serializer import MsgpackSerializer

serializer = MsgpackSerializer()

serializer.register(
    type_class=MyCustomClass,
    code=10,  # 0-119 の一意な数値
    encoder=lambda obj: obj.to_dict(),
    decoder=lambda data: MyCustomClass.from_dict(data)
)

```

## 例外ハンドリング

シリアライズ過程で発生する問題は、すべて `beautyspot.exceptions.SerializationError` として集約されます。

* **エンコード失敗**: カスタムエンコーダ内で例外が発生した場合、原因となった型名と共に報告されます。
* **非シリアライズ型**: 登録されていない型をシリアライズしようとした場合、設定なしで扱える型の一覧と、`spot.register` の使用を案内するメッセージが表示されます。
* **データ破損**: デコード時にデータが不整合な場合、キャッシュの破損（Corrupted）として扱われます。
