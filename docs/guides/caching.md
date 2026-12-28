# キャッシュキーの仕組み

「この呼び出しは、過去のあの呼び出しと同じか」を決めるのがキャッシュキーです。
このページでは、キーが何から作られ、どう調整できるかを説明します。

## キーを決める 3 つの要素

| 要素 | 内容 | 変わるとどうなるか |
|---|---|---|
| 関数の識別子 | `モジュール名.関数名` | 関数の移動・改名で、過去のキャッシュは参照されなくなります |
| `version` | `@spot.mark(version="...")` に指定した文字列 | 変えると、その関数のキャッシュがすべて無効になります |
| 引数の内容 | 引数名と値の組 | 値が 1 つでも違えば、別の呼び出しとして扱われます |

### 関数の本体はキーに含まれません

**関数の中身を書き換えても、キャッシュは無効になりません。** 結果が変わる変更をしたときは、`version` を上げてください。

```python
@spot.mark(version="v2")   # ロジックを変えたら version を上げる
def process(data):
    ...
```

コメントの修正やリファクタリングのたびに、課金済みの結果を捨てないためです。理由の詳細は [設計判断とその理由](../design_decisions.md#function-identity) を参照してください。

!!! tip "プロンプトを `version` に連動させる"
    プロンプトのテンプレートを定数にしている場合、その内容から `version` を作ると、上げ忘れを防げます。

    ```python
    import hashlib

    PROMPT = "次の文章を要約してください: {text}"

    @spot.mark(version=hashlib.sha256(PROMPT.encode()).hexdigest()[:12])
    def summarize(text: str) -> str:
        ...
    ```

### 呼び出し方が違っても、同じ呼び出しは同じキーになります

引数は、関数のシグネチャに当てはめてからキーにします。位置引数で渡してもキーワード引数で渡しても、既定値を省略しても明示しても、同じ呼び出しとして扱われます。

```python
@spot.mark
def ask(prompt: str, temperature: float = 0.0) -> str:
    ...

ask("hi")                       # 実行される
ask(prompt="hi")                # キャッシュヒット
ask("hi", temperature=0.0)      # キャッシュヒット
ask("hi", temperature=0.7)      # 別の呼び出し（実行される）
```

`dict` のキーの順序や、`set` の要素の順序も、キーには影響しません。

!!! note "既定値を変えた場合"
    既定値はキーに含まれます。`temperature: float = 0.0` を `0.2` に変えると、`ask("hi")` は別の呼び出しとして扱われ、再実行されます。

## キーにできる引数

次の値は、設定なしでキーにできます。

| 種類 | 例 |
|---|---|
| 基本型 | `None`, `bool`, `int`, `float`, `str`, `bytes` |
| コンテナ | `list`, `tuple`, `dict`, `set`, `frozenset`, `deque` など（入れ子も可） |
| 構造化された値 | dataclass、pydantic モデル、`NamedTuple`、`Enum`、属性だけを持つ自作クラスのインスタンス |
| 標準ライブラリの値型 | `pathlib.Path`, `datetime` / `date` / `time` / `timedelta`, `Decimal`, `Fraction`, `UUID`, `complex`, `range`, `re.Pattern` |
| 関数・クラス | モジュールレベルの関数、組み込み関数、束縛メソッド、`functools.partial`、クラス |
| 数値計算 | NumPy 配列（object 型を除く）、pandas の DataFrame / Series / Index |

!!! note "`Path` は「パスの文字列」として扱われます"
    ファイルの中身が変わっても、パスが同じならキーは同じです。中身の変更を検知したい場合は、後述の `KeyGen.file_content` / `KeyGen.path_stat` を使います。

## キーにできない引数

`beautyspot` は、内容を確実に識別できる値だけをキーにします。ロック、開いたファイルやストリーム、ジェネレータ、lambda、DB 接続や API クライアントのように**内容を識別できない値**が引数に含まれる場合、キーを推測で作ることはしません。

その呼び出しは**キャッシュせずに実行**され、`CacheBypassWarning` が表示されます。結果は常に正しく、プログラムも止まりませんが、キャッシュは効いていません。

```text
CacheBypassWarning: Caching was bypassed for a call to 'my_module.fetch' because no stable
cache key could be derived: Cannot derive a stable cache key from a value of type
'_thread.lock': ... Exclude the argument with `keygen=KeyGen.ignore(...)`, pass a custom
`keygen=` function, or register a canonicalizer via `beautyspot.cachekey.canonicalize.register(<type>)`.
```

対処方法は 3 つあります。

| 状況 | 対処 |
|---|---|
| その引数は結果に影響しない（クライアント、ロガー、ロック、進捗表示のフラグなど） | `keygen=KeyGen.ignore("引数名")` で除外する |
| 独自の型で、内容の識別方法を教えたい | `beautyspot.cachekey.canonicalize.register(型)` でハンドラを登録する |
| キーの作り方を完全に自分で決めたい | `keygen=` に関数を渡す（後述） |

```python
from beautyspot.cachekey import canonicalize

class Connection:            # 内容を識別できない例
    def __init__(self, dsn): self.dsn = dsn; self._socket = open_socket(dsn)

@canonicalize.register(Connection)
def _(conn):
    return ("Connection", conn.dsn)   # 接続先が同じなら同じとみなす
```

キャッシュが効いていない状態を許容したくない環境（CI や本番）では、`strict_keys=True` を指定すると警告の代わりに `KeyGenerationError` が送出されます。

```python
spot = bs.Spot("my_app", strict_keys=True)
```

なぜ `str()` などで代用しないのかは、[設計判断とその理由](../design_decisions.md#fail-closed-keys) を参照してください。

---

## キーを調整する: `KeyGen`

### 特定の引数を無視する (`KeyGen.ignore`)

API クライアント、ロガー、デバッグ用のフラグなど、**結果に影響しない引数**はキーから除外します。

```python
import beautyspot as bs

@spot.mark(keygen=bs.KeyGen.ignore("client", "verbose"))
def ask(prompt: str, client, verbose: bool = False) -> str:
    ...
```

### ファイルの内容をキーにする

引数がファイルパスの場合、既定では「パスの文字列」だけがキーになります。ファイルの中身が変わったときに再実行させたい場合は、次のいずれかを使います。

| 方法 | 説明 | 向いている用途 |
|---|---|---|
| `KeyGen.file_content("引数名")` | ファイルの中身をすべて読んでハッシュ化します。確実です | 設定ファイル、小さなデータ |
| `KeyGen.path_stat("引数名")` | サイズと更新日時だけを確認します。高速です | 巨大なログ、動画 |

```python
@spot.mark(keygen=bs.KeyGen.file_content("config_path"))
def run(config_path: str) -> dict:
    ...
```

### 引数ごとに指定する (`KeyGen.map`)

```python
@spot.mark(keygen=bs.KeyGen.map(
    data_path=bs.KeyGen.PATH_STAT,       # サイズと更新日時で判定
    config_path=bs.KeyGen.FILE_CONTENT,  # 中身で判定
    debug=bs.KeyGen.IGNORE,              # キーに含めない
))
def analyze(data_path: str, config_path: str, debug: bool = False):
    ...
```

指定しなかった引数は、通常どおり内容がキーになります。`KeyGen` の指定は引数名に基づくため、位置引数で渡してもキーワード引数で渡しても同じように適用されます。

### キーを自分で作る

上記でカバーできない場合は、関数を `keygen` に渡します。関数は、元の関数と同じ引数を受け取り、文字列を返します。

```python
def by_document_id(document, **_):
    return f"doc-{document.id}"

@spot.mark(keygen=by_document_id)
def summarize(document, client=None):
    ...
```

!!! warning "キーを自分で作る場合の責任"
    返した文字列が同じなら、同じ呼び出しとして扱われます。結果に影響する引数をキーに含め忘れると、誤った結果が返ります。
    まずは `KeyGen.ignore` で足りないかを検討してください。

---

## 保存の失敗を検知する { #on_save_error }

既定（`save_sync=True`）では、保存に失敗すると例外が送出されます。

`save_sync=False`（バックグラウンド保存）では、保存の失敗は例外になりません。代わりに、`beautyspot` ロガーへ ERROR として出力され、`on_save_error` コールバックが呼ばれます。

```python
import logging
import beautyspot as bs

logger = logging.getLogger(__name__)

def notify(err: BaseException, context: bs.SaveErrorContext) -> None:
    logger.error("キャッシュの保存に失敗しました: %s (key=%s): %s",
                 context.func_name, context.cache_key, err)
    # sentry_sdk.capture_exception(err) など

spot = bs.Spot("my_app", save_sync=False, on_save_error=notify)
```

`SaveErrorContext` には、次の情報が含まれます。

| 属性 | 内容 |
|---|---|
| `func_name` | 対象の関数名 |
| `cache_key` | キャッシュキー |
| `input_id` | 引数から作られた識別子 |
| `version` | `version` の値 |
| `content_type` / `save_blob` / `expires_at` | 保存時の設定 |
| `result_type` | 保存しようとした戻り値の型名 |
| `result_size` | 戻り値のメモリサイズの概算（取得できた場合） |

戻り値そのものは含まれません（巨大なオブジェクトがコールバック経由で保持され続けるのを防ぐためです）。

個別の関数だけ保存の完了を待たせたい場合は、`@spot.mark(save_sync=True)` で上書きできます。
