# tests/integration/storage/test_s3.py
"""S3Storage のテスト (boto3 クライアントをスタブに差し替えて検証する)。

特に、ガベージコレクションの削除候補となる list_keys() が、この Storage 自身が
書き込んだオブジェクトだけを返すことを固定する。S3 の Prefix は単なる文字列の
前方一致なので、範囲を絞らないと他のプレフィックスや無関係なファイルを
孤立 blob と誤認して削除してしまう。
"""

import datetime
import io

import pytest

import beautyspot as bs
from beautyspot.exceptions import CacheCorruptedError, ValidationError
from beautyspot.maintenance import MaintenanceService
from beautyspot.storage import S3Storage, create_storage


class _FakePaginator:
    def __init__(self, client):
        self._client = client

    def paginate(self, Bucket, Prefix):
        self._client.list_calls.append(Prefix)
        keys = sorted(k for k in self._client.objects if k.startswith(Prefix))
        # 複数ページに分かれても正しく扱えること
        for i in range(0, max(len(keys), 1), 2):
            yield {"Contents": [{"Key": k} for k in keys[i : i + 2]]}


class FakeS3Client:
    """list / get / put / delete / head だけを持つ最小限の S3 スタブ。"""

    def __init__(self, objects=None):
        self.objects: dict[str, bytes] = dict(objects or {})
        self.list_calls: list[str] = []
        self.deleted: list[str] = []

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return _FakePaginator(self)

    def upload_fileobj(self, fileobj, bucket, key):
        self.objects[key] = fileobj.read()

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def head_object(self, Bucket, Key):
        # 十分に古い (GC の猶予期間を過ぎている) ことにする
        return {
            "LastModified": datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        }

    def delete_object(self, Bucket, Key):
        self.deleted.append(Key)
        self.objects.pop(Key, None)


def _storage(uri, client):
    storage = S3Storage.__new__(S3Storage)
    parts = uri.replace("s3://", "").split("/", 1)
    storage.bucket_name = parts[0]
    raw_prefix = parts[1].rstrip("/") if len(parts) > 1 else ""
    storage.prefix = raw_prefix if raw_prefix else "blobs"
    storage.s3 = client
    return storage


def test_save_and_load_roundtrip():
    client = FakeS3Client()
    storage = _storage("s3://bkt/exp", client)

    location = storage.save("abc", b"payload")

    assert location == "s3://bkt/exp/abc.bin"
    assert storage.load(location) == b"payload"


def test_list_keys_is_scoped_to_own_prefix_and_blob_suffix():
    client = FakeS3Client(
        {
            "exp/aaa.bin": b"1",  # 自分の blob
            "exp/bbb.bin": b"2",  # 自分の blob
            "exp/notes/readme.txt": b"x",  # 同じプレフィックス配下の無関係なファイル
            "exp/sub/ccc.bin": b"x",  # サブフォルダ (save() はここに書かない)
            "exp/data.csv": b"x",  # .bin 以外
            "exp2/ddd.bin": b"x",  # 別の Spot (prefix 'exp2')
            "exp-prod/eee.bin": b"x",  # 別環境
        }
    )
    storage = _storage("s3://bkt/exp", client)

    listed = sorted(storage.list_keys())

    assert listed == ["s3://bkt/exp/aaa.bin", "s3://bkt/exp/bbb.bin"]
    # Prefix は末尾スラッシュ付きで問い合わせること
    assert client.list_calls == ["exp/"]


def test_gc_does_not_delete_objects_outside_own_scope(tmp_path):
    """GC が、他のプレフィックスや無関係なファイルを削除しないこと。"""
    client = FakeS3Client(
        {
            "exp/referenced.bin": b"1",
            "exp/orphan.bin": b"2",
            "exp/notes/readme.txt": b"x",
            "exp2/other_spot.bin": b"x",
            "exp-prod/prod.bin": b"x",
        }
    )
    storage = _storage("s3://bkt/exp", client)
    db = bs.SQLiteTaskDB(tmp_path / "t.db")
    try:
        db.save(
            "referenced",
            "f",
            "m.f",
            "input",
            None,
            "FILE",
            None,
            result_value="s3://bkt/exp/referenced.bin",
        )
        service = MaintenanceService(db, storage, bs.MsgpackSerializer())

        _, deleted_orphans = service.clean_garbage()
    finally:
        db.shutdown()

    assert deleted_orphans == 1
    assert client.deleted == ["exp/orphan.bin"]
    assert set(client.objects) == {
        "exp/referenced.bin",
        "exp/notes/readme.txt",
        "exp2/other_spot.bin",
        "exp-prod/prod.bin",
    }


def test_default_prefix_is_blobs():
    client = FakeS3Client({"blobs/a.bin": b"1", "blobs-old/b.bin": b"2"})
    storage = _storage("s3://bkt", client)

    assert list(storage.list_keys()) == ["s3://bkt/blobs/a.bin"]


def test_invalid_location_is_rejected():
    storage = _storage("s3://bkt/exp", FakeS3Client())
    with pytest.raises(ValidationError):
        storage.load("/etc/passwd")
    with pytest.raises(ValidationError):
        storage.delete("s3://bkt")


def test_missing_object_is_reported_as_corrupted_cache():
    from botocore.exceptions import ClientError

    class MissingClient(FakeS3Client):
        def get_object(self, Bucket, Key):
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    storage = _storage("s3://bkt/exp", MissingClient())
    with pytest.raises(CacheCorruptedError):
        storage.load("s3://bkt/exp/missing.bin")


def test_create_storage_selects_backend_by_scheme(tmp_path):
    assert isinstance(create_storage(str(tmp_path / "blobs")), bs.LocalStorage)


# --- 自分のバケットとプレフィックスの外は、読まず、消さない ----------------------


class RecordingS3Client(FakeS3Client):
    """どのバケットのどのキーに触れたかを記録するスタブ。"""

    def __init__(self, objects=None):
        super().__init__(objects)
        self.touched: list[tuple[str, str, str]] = []

    def get_object(self, Bucket, Key):
        self.touched.append(("get", Bucket, Key))
        return super().get_object(Bucket, Key)

    def head_object(self, Bucket, Key):
        self.touched.append(("head", Bucket, Key))
        return super().head_object(Bucket, Key)

    def delete_object(self, Bucket, Key):
        self.touched.append(("delete", Bucket, Key))
        super().delete_object(Bucket, Key)


FOREIGN_LOCATIONS = [
    "s3://other-bucket/exp/abc.bin",  # 別のバケット
    "s3://bkt/secrets/abc.bin",  # 別のプレフィックス
    "s3://bkt/exp2/abc.bin",  # 前方一致するだけの別のプレフィックス
    "s3://bkt/exp/sub/abc.bin",  # プレフィックス配下の、save() が作らない階層
    "s3://bkt/exp/../secrets/abc.bin",
    "s3://bkt/exp/notes.txt",  # save() が作らない名前
    "s3://bkt/exp/",
]


@pytest.mark.parametrize("location", FOREIGN_LOCATIONS)
def test_locations_outside_the_storage_are_not_read_or_deleted(location, caplog):
    client = RecordingS3Client({"exp/abc.bin": b"own", "secrets/abc.bin": b"secret"})
    storage = _storage("s3://bkt/exp", client)

    with caplog.at_level("WARNING", logger="beautyspot"):
        with pytest.raises(CacheCorruptedError, match="outside this storage"):
            storage.load(location)
        with pytest.raises(CacheCorruptedError, match="outside this storage"):
            storage.get_mtime(location)
        storage.delete(location)  # 例外にはしない (掃除の処理を止めない)

    assert client.touched == []  # S3 には一切アクセスしていない
    assert client.objects == {"exp/abc.bin": b"own", "secrets/abc.bin": b"secret"}
    assert caplog.text.count("Refusing to") == 3


def test_own_locations_use_the_configured_bucket():
    client = RecordingS3Client()
    storage = _storage("s3://bkt/exp", client)

    location = storage.save("abc", b"payload")
    assert storage.load(location) == b"payload"
    storage.get_mtime(location)
    storage.delete(location)

    assert client.touched == [
        ("get", "bkt", "exp/abc.bin"),
        ("head", "bkt", "exp/abc.bin"),
        ("delete", "bkt", "exp/abc.bin"),
    ]


def test_tampered_record_is_recomputed_instead_of_read(tmp_path):
    """DB の記録が別の場所を指していても、そこを読まずに関数を再実行すること。"""
    import sqlite3

    client = RecordingS3Client({"secrets/prod.bin": b"\xc4\x06secret"})
    storage = _storage("s3://bkt/exp", client)
    db = bs.SQLiteTaskDB(tmp_path / "s3.db")
    spot = bs.Spot("s3", db=db, storage_backend=storage, save_blob=True)
    calls = []

    @spot.mark
    def compute(x: int) -> str:
        calls.append(x)
        return f"result-{x}"

    assert compute(1) == "result-1"
    assert compute(1) == "result-1"
    assert calls == [1]

    with sqlite3.connect(tmp_path / "s3.db") as conn:
        conn.execute("UPDATE tasks SET result_value = 's3://bkt/secrets/prod.bin'")
    client.touched.clear()

    assert compute(1) == "result-1"  # 再実行された
    assert calls == [1, 1]
    assert ("get", "bkt", "secrets/prod.bin") not in client.touched
    assert client.objects["secrets/prod.bin"] == b"\xc4\x06secret"

    spot.shutdown()
    db.shutdown()
