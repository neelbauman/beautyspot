# src/beautyspot/_data.py
"""配列・表データを結果として保存するための組み込み形式 (ADR-062)。

NumPy 配列と pandas の DataFrame / Series は、MessagePack の素のデータ
(list や map) では dtype・形状・インデックスを忠実に表せない。そこで、
それぞれに標準的なバイナリ形式を使い、MessagePack の拡張型 (ExtType) として
埋め込む。

==========  ====================  ==========================================
ExtCode     値                    形式
==========  ====================  ==========================================
120         ``numpy.ndarray``     ``.npy`` (``allow_pickle=False``)
121         ``pandas.DataFrame``  Arrow IPC stream (pyarrow)
122         ``pandas.Series``     1 列の DataFrame として Arrow IPC stream
==========  ====================  ==========================================

* 拡張コードは **データ形式の識別子** であり、クラスの場所ではない。読み出し
  時に、データが指定した任意のクラスが import・構築されることはない
  (pickle 不採用の理由を保つ。ADR-008)。
* どちらの形式も pickle を使わない。object 型の配列や、型の混在した列の
  ように pickle なしでは表せない値は、保存せずに ``SerializationError`` にする。
* numpy / pandas / pyarrow は、該当する値が来たときにだけ参照する。
  beautyspot 本体はこれらに依存しない (``pip install "beautyspot[data]"``)。
"""

from __future__ import annotations

import io
import sys
from typing import Any

import msgpack

from beautyspot.exceptions import SerializationError

EXT_NDARRAY = 120
EXT_DATAFRAME = 121
EXT_SERIES = 122

#: beautyspot の組み込み形式のために予約している拡張コード。
#: 利用者が ``register_type`` で使えるのは 0〜119。
RESERVED_EXT_CODES = range(120, 128)

NOT_DATA: Any = object()

_INSTALL_HINT = 'Hint: pip install "beautyspot[data]"'


def _pyarrow() -> Any:
    try:
        import pyarrow as pa
        import pyarrow.ipc  # noqa: F401  (pa.ipc を確実に使えるようにする)
    except ImportError as e:
        raise SerializationError(
            "Storing a pandas DataFrame / Series needs pyarrow.\n" + _INSTALL_HINT
        ) from e
    return pa


# --- NumPy -------------------------------------------------------------------


def _encode_ndarray(np: Any, arr: Any) -> msgpack.ExtType:
    buf = io.BytesIO()
    try:
        np.save(buf, arr, allow_pickle=False)
    except Exception as e:
        raise SerializationError(
            f"Cannot store a numpy array of dtype '{arr.dtype}' without pickle.\n"
            "Hint: object arrays are not supported; convert the array to a "
            "numeric or string dtype, or return a list."
        ) from e
    return msgpack.ExtType(EXT_NDARRAY, buf.getvalue())


def _decode_ndarray(data: bytes) -> Any:
    try:
        import numpy as np
    except ImportError as e:
        raise SerializationError(
            "The cached value is a numpy array, but numpy is not installed.\n"
            + _INSTALL_HINT
        ) from e
    return np.load(io.BytesIO(data), allow_pickle=False)


# --- pandas ------------------------------------------------------------------


def _frame_to_ipc(frame: Any) -> bytes:
    pa = _pyarrow()
    try:
        table = pa.Table.from_pandas(frame, preserve_index=True)
        sink = pa.BufferOutputStream()
        with pa.ipc.new_stream(sink, table.schema) as writer:
            writer.write_table(table)
        return sink.getvalue().to_pybytes()
    except Exception as e:
        raise SerializationError(
            "Cannot store this pandas object without pickle: "
            f"{type(e).__name__}: {e}\n"
            "Hint: columns must have a single type each, and column names "
            "must be unique."
        ) from e


def _ipc_to_frame(data: bytes) -> Any:
    try:
        import pandas  # noqa: F401
    except ImportError as e:
        raise SerializationError(
            "The cached value is a pandas object, but pandas is not installed.\n"
            + _INSTALL_HINT
        ) from e
    pa = _pyarrow()
    return pa.ipc.open_stream(data).read_all().to_pandas()


# Series は 1 列の DataFrame として保存する。先頭 1 バイトは、名前が None
# だったかどうか (DataFrame の列名としては None を表せないため)。
_SERIES_UNNAMED = b"\x01"
_SERIES_NAMED = b"\x00"


def _encode_series(series: Any) -> msgpack.ExtType:
    flag = _SERIES_UNNAMED if series.name is None else _SERIES_NAMED
    return msgpack.ExtType(EXT_SERIES, flag + _frame_to_ipc(series.to_frame()))


def _decode_series(data: bytes) -> Any:
    frame = _ipc_to_frame(data[1:])
    series = frame.iloc[:, 0]
    if data[:1] == _SERIES_UNNAMED:
        series.name = None
    return series


# --- entry points ------------------------------------------------------------


def encode_data(obj: Any) -> Any:
    """配列・表データなら保存用の値を返す。該当しなければ ``NOT_DATA``。

    numpy / pandas を import していないプロセスに import コストを払わせない
    よう、値の型が属するモジュール名で先に絞り込む。該当する型の値が存在
    するなら、そのライブラリは既に import 済みである。
    """
    root = (type(obj).__module__ or "").partition(".")[0]

    if root == "numpy":
        np = sys.modules.get("numpy")
        if np is None:  # pragma: no cover - 値があるなら import 済みのはず
            return NOT_DATA
        if type(obj) is np.ndarray:
            return _encode_ndarray(np, obj)
        if isinstance(obj, np.generic):
            # numpy のスカラーは Python のスカラーとして保存する
            # (np.float64 は float の派生型なので、もともとそうなっている)。
            value = obj.item()
            return NOT_DATA if isinstance(value, np.generic) else value
        if isinstance(obj, np.ndarray):
            # MaskedArray / matrix など。.npy にすると付加情報 (マスクなど) が
            # 黙って失われるので、保存しない。
            raise SerializationError(
                f"numpy array subclass '{type(obj).__name__}' is not stored "
                "automatically, because its extra state would be lost.\n"
                "Hint: convert it with `np.asarray(...)`, or use `spot.register(...)`."
            )
        return NOT_DATA

    if root == "pandas":
        pd = sys.modules.get("pandas")
        if pd is None:  # pragma: no cover - 値があるなら import 済みのはず
            return NOT_DATA
        if type(obj) is pd.DataFrame:
            return msgpack.ExtType(EXT_DATAFRAME, _frame_to_ipc(obj))
        if type(obj) is pd.Series:
            return _encode_series(obj)
        return NOT_DATA

    return NOT_DATA


_DECODERS = {
    EXT_NDARRAY: _decode_ndarray,
    EXT_DATAFRAME: _ipc_to_frame,
    EXT_SERIES: _decode_series,
}


def decode_data(code: int, data: bytes) -> Any:
    """予約済みの拡張コードを持つデータを復元する。"""
    decoder = _DECODERS.get(code)
    if decoder is None:
        raise SerializationError(
            f"Received ExtType with reserved code={code}, which this version of "
            "beautyspot does not understand. The cache may have been written "
            "by a newer version."
        )
    try:
        return decoder(data)
    except SerializationError:
        raise
    except Exception as e:
        raise SerializationError(
            f"Failed to decode built-in data format (ExtCode={code}).\n"
            "The cached data might be corrupted."
        ) from e
