# src/beautyspot/exceptions.py

from typing import Any


class BeautySpotError(Exception):
    """
    Base exception for all beautyspot errors.
    ユーザーが `except BeautySpotError:` でライブラリ起因のエラーを
    一括キャッチできるようにするための基底クラスです。
    """


class CacheCorruptedError(BeautySpotError):
    """
    Raised when cache data (DB record or Blob file) is lost,
    unreadable, or logically corrupted.
    """


class SerializationError(BeautySpotError):
    """
    Raised when the serializer fails to encode or decode data.

    Attributes:
        result: 関数の戻り値を保存できなかった場合の、その戻り値。関数は実行済み
            なので、結果を捨てずに使える (``except bs.SerializationError as e:
            e.result``)。保存以外の場面 (読み込みの失敗など) で送出された場合は
            ``None``。保存の失敗で送出される例外は、種類によらずこの属性を持つ
            (DB への書き込みに失敗した場合の ``sqlite3.OperationalError`` など)。
    """

    result: Any = None


class ConfigurationError(BeautySpotError):
    """
    Raised when there is a logical error in the user's configuration
    (e.g., invalid retention policy, incompatible storage options).
    """


class ValidationError(ConfigurationError, ValueError):
    """
    メソッド呼び出し時の引数やバリデーションエラー。
    ValueError のサブクラスでもあるため、既存の `except ValueError:` でも捕捉できます。
    """


class IncompatibleProviderError(ConfigurationError, ValueError):
    """
    注入された依存オブジェクト（Serializer, Storage, DB）が
    要求された機能を提供していない場合のエラー。
    ValueError のサブクラスでもあるため、既存の `except ValueError:` でも捕捉できます。
    """


class KeyGenerationError(BeautySpotError):
    """
    引数から安定したキャッシュキーを生成できない場合に送出されます。

    beautyspot は「誤った結果を返さない」ことを最優先とするため、同一性を
    確実に判定できない値（状態が C 拡張の内部に隠れているオブジェクト、
    lambda、循環参照など）を ``str()`` などで「それらしく」ハッシュすることは
    しません。既定ではこの例外は内部で捕捉され、その呼び出しだけキャッシュを
    バイパスして関数を実行します（``CacheBypassWarning`` を発行）。
    ``bs.Spot(strict_keys=True)`` の場合は呼び出し元へ送出されます。
    """


class CacheBypassWarning(UserWarning):
    """
    キャッシュキーを生成できず、その呼び出しがキャッシュされなかったことを示す警告。

    対処: ``keygen=KeyGen.ignore("引数名")`` で対象の引数を除外するか、
    ``keygen=`` に独自のキー関数を渡すか、``canonicalize.register(型)`` で
    正規化関数を登録してください。
    """


class UntypedResultWarning(UserWarning):
    """
    関数が構造化された値 (pydantic モデル / dataclass / NamedTuple / Enum) を返したが、
    戻り値アノテーションがその型を指していないため、プレーンなデータ
    (dict / list など) として返したことを示す警告。関数ごとに 1 度だけ出ます。

    結果はクラス名を付けずに保存され、戻り値アノテーションが指す型に復元されます。
    アノテーションがないと、初回の呼び出しでもキャッシュヒットでも、プレーンな
    データが返ります。

    対処: 戻り値アノテーションを付けてください (``-> MyModel``、``-> list[MyModel]``)。
    プレーンなデータのままでよい場合は、この警告を無視して構いません。
    """


class AmbiguousFunctionIdentityWarning(UserWarning):
    """
    同じ関数定義が、異なるクロージャ変数の値で複数回 ``mark`` されたことを示す警告。

    関数の同一性は ``モジュール名.qualname`` と ``version`` で決まるため、
    これらの関数はキャッシュを共有します。区別する必要がある場合は
    ``version=`` を変えるか、その値を関数の引数として渡してください。
    """


class ArgumentBindingError(TypeError):
    """呼び出しの引数を、関数のシグネチャに束縛できなかった。

    引数の過不足など、関数をそのまま呼び出しても ``TypeError`` になる呼び出しで
    発生する。Spot はこれを受け取ると、キャッシュを介さずに元の関数を呼び出し、
    Python 本来のエラーメッセージを利用者に見せる。
    """
