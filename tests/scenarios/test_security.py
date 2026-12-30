# tests/scenarios/test_security.py

import pytest
from beautyspot.storage import LocalStorage
from beautyspot.exceptions import ValidationError


@pytest.fixture
def storage(tmp_path):
    s = LocalStorage(str(tmp_path / "blobs"))
    return s


def test_path_traversal_save(storage):
    """Test that saving with a key containing path traversal characters fails."""
    unsafe_key = "../../../etc/passwd"
    data = b"secret"

    # Bug Fix (Bug10): ValueError ではなく ValidationError を明示的に期待する。
    # ValidationError は ValueError のサブクラスだが、将来の継承関係変更に対して堅牢にする。
    with pytest.raises(ValidationError, match="Invalid key"):
        storage.save(unsafe_key, data)


def test_path_traversal_key_validation(storage):
    """Test various unsafe keys."""
    unsafe_keys = ["../foo", "foo/bar", "\\foo", "foo\\bar"]

    for key in unsafe_keys:
        with pytest.raises(ValidationError, match="Invalid key"):
            storage.save(key, b"data")


def test_valid_save_load(storage):
    """Test that valid keys still work."""
    key = "valid_key_123"
    data = b"hello world"

    # v2.5.0 change: save() returns filename (relative path), not absolute path
    filename = storage.save(key, data)

    # 検証: base_dir と結合してファイルの存在を確認
    # storage.base_dir は pathlib.Path オブジェクトです
    full_path = storage.base_dir / filename
    assert full_path.exists()

    # load() はファイル名（相対パス）を受け取って正しく解決できるはず
    loaded = storage.load(filename)
    assert loaded == data


def test_load_outside_base_dir(storage, tmp_path):
    """Test that loading a file outside the base dir fails."""
    # Create a dummy file outside base dir (in parent of tmp_path)
    outside_file = tmp_path.parent / "outside.txt"
    outside_file.write_bytes(b"outside")

    try:
        abs_path = str(outside_file.absolute())

        # Try to load it via LocalStorage
        from beautyspot.exceptions import CacheCorruptedError

        with pytest.raises(CacheCorruptedError, match="Access denied"):
            storage.load(abs_path)
    finally:
        if outside_file.exists():
            outside_file.unlink()


# --- エラーメッセージに値の中身を出さない ---------------------------------------

_SECRET = "sk-live-SECRET-123"  # テスト用の偽の値  # pragma: allowlist secret


class _ApiClient:
    """保存できない値の例: 秘密を持ち、repr にそれが出るオブジェクト。"""

    def __init__(self):
        import threading

        self.api_key = _SECRET
        self.lock = threading.Lock()

    def __repr__(self):
        return f"_ApiClient(api_key={self.api_key!r})"


def _everything_said(excinfo, caplog) -> str:
    err = excinfo.value
    return "\n".join(
        [str(err), repr(err), *getattr(err, "__notes__", [])]
        + [record.getMessage() for record in caplog.records]
        + [str(record.exc_text or "") for record in caplog.records]
    )


def test_unsavable_result_does_not_leak_its_contents(tmp_path, caplog):
    """保存できない値のエラーに、値の中身 (repr) が含まれないこと。"""
    import logging

    import beautyspot as bs

    spot = bs.Spot(
        "leak",
        db=bs.SQLiteTaskDB(tmp_path / "leak.db"),
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
    )

    @spot.mark
    def make_client():
        return {"client": _ApiClient()}

    @spot.mark
    def stream_clients():
        yield _ApiClient()

    for call in (make_client, lambda: list(stream_clients())):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="beautyspot"):
            with pytest.raises(bs.SerializationError) as excinfo:
                call()

        said = _everything_said(excinfo, caplog)
        assert _SECRET not in said
        assert "Object of type '_ApiClient' is not serializable" in str(excinfo.value)

    # 値そのものは、例外から取り出せる
    with pytest.raises(bs.SerializationError) as excinfo:
        make_client()
    assert excinfo.value.result["client"].api_key == _SECRET

    spot.shutdown()


def test_unsavable_result_in_background_save_does_not_leak(tmp_path, caplog):
    """save_sync=False でも、ERROR ログと on_save_error に値の中身が出ないこと。"""
    import logging

    import beautyspot as bs

    seen = []
    spot = bs.Spot(
        "leak_bg",
        db=bs.SQLiteTaskDB(tmp_path / "leak_bg.db"),
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
        save_sync=False,
        on_save_error=lambda err, ctx: seen.append(f"{err} {ctx}"),
    )

    @spot.mark
    def make_client():
        return _ApiClient()

    with caplog.at_level(logging.DEBUG, logger="beautyspot"):
        client = make_client()
        spot.flush()

    assert client.api_key == _SECRET  # 関数の結果はそのまま返る
    logged = "\n".join(
        [r.getMessage() for r in caplog.records]
        + [str(r.exc_text or "") for r in caplog.records]
        + seen
    )
    assert "_ApiClient" in logged
    assert _SECRET not in logged

    spot.shutdown()


# --- 型に戻せなかったときのメッセージに、入力された値を出さない -------------------


def _restore_spot(tmp_path, name):
    import beautyspot as bs

    return bs.Spot(
        name,
        db=bs.SQLiteTaskDB(tmp_path / f"{name}.db"),
        storage_backend=bs.LocalStorage(tmp_path / f"{name}-blobs"),
    )


def _remark(spot, name, return_type, body):
    """同じ識別子の関数を、戻り値の型ヒントだけ変えて mark し直す。"""

    def fn(x):
        return body()

    fn.__module__, fn.__qualname__ = __name__, name
    if return_type is not None:
        fn.__annotations__["return"] = return_type
    return spot.mark(fn)


def test_restore_failure_on_first_call_does_not_leak_the_value(tmp_path, caplog):
    """戻り値が型ヒントと合わないときのエラーに、入力された値が含まれないこと。"""
    import logging

    import beautyspot as bs
    from pydantic import BaseModel

    class Out(BaseModel):
        count: int
        tags: list[int]

    spot = _restore_spot(tmp_path, "first")
    fn = _remark(spot, "first_call", Out, lambda: {"count": _SECRET, "tags": [1, _SECRET]})

    with caplog.at_level(logging.DEBUG, logger="beautyspot"):
        with pytest.raises(bs.SerializationError) as excinfo:
            fn(1)

    message = str(excinfo.value)
    assert _SECRET not in message
    # beautyspot 自身の ERROR ログ (トレースバック込み) にも出ない
    logged = "\n".join(
        r.getMessage() + "\n" + str(r.exc_text or "") for r in caplog.records
    )
    assert "Cache save failed" in logged
    assert "Traceback" in logged
    assert _SECRET not in logged
    # どのフィールドが、なぜ失敗したかは分かる
    assert "2 validation errors" in message
    assert "count: Input should be a valid integer" in message
    assert "tags.1: Input should be a valid integer" in message
    # 元の例外は原因として残る (値を見たい場合はこちら)。利用者が例外を
    # トレースバックごと出力すれば、pydantic の文面として値が出る (既知の代償)。
    import traceback

    assert type(excinfo.value.__cause__).__name__ == "ValidationError"
    assert _SECRET in "".join(traceback.format_exception(excinfo.value))
    assert excinfo.value.result == {"count": _SECRET, "tags": [1, _SECRET]}

    spot.shutdown()


def test_restore_failure_on_cache_hit_does_not_leak_the_value(tmp_path, caplog):
    """古い値を新しい型に戻せないときの WARNING ログに、値が含まれないこと。"""
    import dataclasses
    import enum
    import logging

    from pydantic import BaseModel

    class Model(BaseModel):
        count: int

    @dataclasses.dataclass
    class Checked:
        token: str

        def __post_init__(self):
            raise ValueError(f"rejected token {self.token}")

    class Color(enum.Enum):
        RED = "red"

    cases = {
        "model": (Model, {"count": _SECRET}, "count: Input should be a valid integer"),
        "dataclass": (Checked, {"token": _SECRET}, "ValueError was raised"),
        "enum": (Color, _SECRET, "not a member of the enum"),
    }

    for name, (return_type, stored, expected) in cases.items():
        spot = _restore_spot(tmp_path, f"hit_{name}")
        calls = []

        def old_body(stored=stored):
            return stored

        def new_body(calls=calls):
            calls.append(1)
            return "recomputed"

        _remark(spot, f"hit_{name}", None, old_body)(1)  # 型ヒントなしで保存
        retyped = _remark(spot, f"hit_{name}", return_type, new_body)
        # 再実行の結果は型と合わないので、ここでは保存だけ止めて戻り値を確かめる
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="beautyspot"):
            try:
                retyped(1)
            except Exception:
                pass

        assert calls == [1], name  # 古い値は使われず、再実行された
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "treated as a cache miss" in logged, name
        assert expected in logged, name
        assert _SECRET not in logged, name
        spot.shutdown()


def test_missing_dataclass_field_is_named_without_the_value(tmp_path, caplog):
    import dataclasses
    import logging

    @dataclasses.dataclass
    class New:
        secret: str
        added: int  # 後から足した必須フィールド

    spot = _restore_spot(tmp_path, "missing")
    _remark(spot, "missing_field", None, lambda: {"secret": _SECRET})(1)
    retyped = _remark(spot, "missing_field", New, lambda: New(_SECRET, 1))

    with caplog.at_level(logging.WARNING, logger="beautyspot"):
        assert retyped(1) == New(_SECRET, 1)

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "missing fields ['added']" in logged
    assert _SECRET not in logged
    spot.shutdown()
