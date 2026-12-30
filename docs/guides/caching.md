# キャッシュキーの仕組み

「この呼び出しは、過去のあの呼び出しと同じか」を決めるのがキャッシュキーです。
このページでは、キーが何から作られ、どう調整できるかを説明します。

## キーを決める 3 つの要素

| 要素 | 内容 | 変わるとどうなるか |
|---|---|---|
| 関数の識別子 | `モジュール名.関数名`（[スクリプトとして実行した場合](#script-identity)はファイル名） | 関数の移動・改名で、過去のキャッシュは参照されなくなります |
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

### スクリプトとして実行した場合 { #script-identity }

`python train.py` のように実行したファイルの中では、Python はモジュール名を `__main__` とします。これをそのまま使うと、別々のスクリプトにある同名の関数が区別できません。そこで `beautyspot` は、**import したときと同じ名前**を識別子に使います。

| 実行方法 | 識別子 |
|---|---|
| `python train.py` | `train.関数名` |
| `python -m pkg.train` | `pkg.train.関数名` |
| ノートブック、REPL、`python -c` | `__main__.関数名` |

* `python train.py` で作ったキャッシュは、`import train` した側からも使えます。
* ノートブックや REPL にはファイル名が無いため、区別できません。**同じ `Spot` の名前を使う複数のノートブックに同名の関数がある場合**は、`Spot` の名前を分けるか、`version` を指定してください。
* 別のディレクトリにある同じファイル名のスクリプト（`exp1/run.py` と `exp2/run.py`）は、同じ識別子になります。同じ保存先を使う場合は、同様に `Spot` の名前か `version` で区別してください。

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

## キーにできる引数 { #supported-values }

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
`keygen=` function, define `__beautyspot_key__()` on your class, or register a canonicalizer
via `beautyspot.cachekey.canonicalize.register(<type>)`.
```

対処方法は 4 つあります。

| 状況 | 対処 |
|---|---|
| その引数は結果に影響しない（クライアント、ロガー、ロック、進捗表示のフラグなど） | `keygen=KeyGen.ignore("引数名")` で除外する |
| 自分で定義したクラスで、何がインスタンスを識別するかを教えたい | クラスに `__beautyspot_key__()` を定義する |
| 手を入れられないクラスで、内容の識別方法を教えたい | `beautyspot.cachekey.canonicalize.register(型)` でハンドラを登録する |
| キーの作り方を完全に自分で決めたい | `keygen=` に関数を渡す（後述） |

### クラスに同一性を宣言する { #beautyspot-key }

`__beautyspot_key__()` は、「このインスタンスを識別する値」を返すメソッドです。定義すると、`beautyspot` は属性を辿らず、返された値だけをキーに使います。

```python
class Connection:
    def __init__(self, dsn):
        self.dsn = dsn
        self._socket = open_socket(dsn)   # 内容を識別できない

    def __beautyspot_key__(self):
        return self.dsn                   # 接続先が同じなら同じとみなす
```

返す値は、文字列・数値・タプルなど、[キーにできる値](#supported-values)であれば何でも構いません。クラス名もキーに含まれるので、別のクラスが同じ値を返しても衝突しません。

手を入れられないクラス（ライブラリの型など）には、`canonicalize.register` を使います。

```python
from beautyspot.cachekey import canonicalize
from external_lib import Connection

@canonicalize.register(Connection)
def _(conn):
    return ("Connection", conn.dsn)
```

!!! note "`__beautyspot_key__` が使われない型"
    `dict` / `list` / `tuple`（`NamedTuple` を含む）/ `Enum` などを継承したクラスでは、その型の規則が優先され、`__beautyspot_key__` は使われません。通常のクラス、dataclass、pydantic モデルで有効です。

### メソッドと `self` { #methods }

メソッドでは、`self` も引数の 1 つです。メソッドは `self.model` や `self.base_url` を読むので、`self` が違えば結果も違う可能性があるためです。これは、メソッドの定義にデコレータを付けた場合も、束縛メソッドを `cached_run` で包んだ場合も同じです。

```python
class Summarizer:
    def __init__(self, model):
        self.model = model
        self.client = make_client()       # 内容を識別できない
        self.calls = 0                    # 呼び出しのたびに変わる

    def __beautyspot_key__(self):
        return self.model                 # 結果を左右するのは model だけ

    @spot.mark
    def summarize(self, text: str) -> str:
        self.calls += 1
        return self.client.complete(self.model, text)
```

`__beautyspot_key__` を定義しない場合、`self` は属性をすべて辿って識別されます。このとき、次の 2 つに注意してください。

| `self` の中身 | 起きること |
|---|---|
| クライアントやロックなど、識別できない属性を持つ | キャッシュせずに実行され、`CacheBypassWarning` が表示されます |
| 呼び出しのたびに変わる属性（カウンタ、内部キャッシュなど）を持つ | 毎回キーが変わるため、**警告なしで毎回実行されます** |

どちらも、`__beautyspot_key__` で結果を左右する値だけを返せば解決します。

!!! warning "`KeyGen.ignore('self')` は、結果がインスタンスに依存しない場合だけ"
    `self` をキーから外すと、モデル名や接続先が違うインスタンスの間でも同じ結果が返ります。SDK のクライアントのメソッドを包むときのように、「どのインスタンスで呼んでも結果は同じ」と言える場合にだけ使ってください。

    ```python
    with spot.cached_run(client.fetch, keygen=bs.KeyGen.ignore("self")) as fetch:
        fetch("q")
    ```

`functools.partial` も同じ考え方で扱われます。あらかじめ渡した引数はキーに含まれ、`partial(f, 1)(2)` は `f(1, 2)` と同じキャッシュを使います。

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

関数に存在しない引数名を指定すると、デコレータを付けた時点で `ValidationError` になります（綴りの誤りに気づけるようにするためです）。関数が `**kwargs` を受け取る場合は検証されません。

`KeyGen.file_content` で指定したファイルを読めなかった場合（権限が無い、ディレクトリだった、など）は、その呼び出しはキャッシュされずに実行されます。

### キーを自分で作る

上記でカバーできない場合は、関数を `keygen` に渡します。関数は、元の関数と同じ引数を受け取り、キーにする値を返します。文字列のほか、タプルなどの値も返せます（`return (document.id, model)`）。文字列以外の値は、引数と同じ規則で内容からキーが作られます。識別できない値を返した場合は、その呼び出しはキャッシュされません。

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

既定（`save_sync=True`）では、保存に失敗すると例外が送出されます。関数は実行済みなので、その戻り値は例外の `result` 属性から取り出せます（[実行済みの結果を取り出す](serialization.md#result-on-error)）。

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
