# ☁️ Cloud Storage

大きな結果を、S3 や S3 互換のストレージに保存する方法です。

## Amazon S3

```bash
pip install "beautyspot[s3]"
```

```python
import beautyspot as bs
from beautyspot.storage import S3Storage

spot = bs.Spot(
    "my_app",
    storage_backend=S3Storage("s3://my-bucket/beautyspot/my_app"),
    save_blob=True,     # すべての結果を S3 に保存する（省略すると 1 MiB を超える結果だけ）
)

@spot.mark
def generate_report(topic: str) -> bytes:
    ...
```

* 認証情報は、boto3 の標準的な方法（環境変数、`~/.aws/`、IAM ロール）で解決されます。
* 「どの結果がどこにあるか」というメタデータは、ローカルの SQLite（`.beautyspot/my_app.db`）に保存されます。**このファイルが無いと、S3 上のデータは参照できません。** 複数のマシンでキャッシュを共有したい場合は、[独自の DB バックエンド](../guides/custom_backend.md) が必要です。

!!! danger "プレフィックスは専用のものを使ってください"
    `beautyspot gc` や `clean` は、指定したプレフィックス配下のうち、DB から参照されていないオブジェクトを削除します。
    他の用途のファイルと同じプレフィックスを共有しないでください。

## S3 互換のストレージ（MinIO、Cloudflare R2 など）

`S3Storage` の第 2 引数は、`boto3.client("s3", ...)` にそのまま渡されます。

```python
storage = S3Storage(
    "s3://my-bucket/beautyspot",
    {
        "endpoint_url": "https://<account>.r2.cloudflarestorage.com",
        "region_name": "auto",
    },
)
spot = bs.Spot("my_app", storage_backend=storage)
```

アクセスキーは、コードに書かずに環境変数（`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`）で渡すことを勧めます。

## Rclone 経由で Google Drive などを使う

[Rclone](https://rclone.org/) は、Google Drive などのストレージを S3 互換の API として公開できます。

### 1. Rclone を S3 ゲートウェイとして起動する

Rclone のインストールとリモートの設定（`rclone config`）は、[公式ドキュメント](https://rclone.org/install/) を参照してください。ここでは、リモート名を `gdrive` として設定済みとします。

```bash
rclone serve s3 gdrive: \
    --addr 127.0.0.1:8080 \
    --auth-key "$RCLONE_ACCESS_KEY,$RCLONE_SECRET_KEY" \
    --vfs-cache-mode full
```

### 2. Spot の保存先に指定する

```python
import os
import beautyspot as bs
from beautyspot.storage import S3Storage

storage = S3Storage(
    # Google Drive 直下のフォルダ名が、バケット名として扱われます
    "s3://beautyspot-cache/my_app",
    {
        "endpoint_url": "http://127.0.0.1:8080",
        "aws_access_key_id": os.environ["RCLONE_ACCESS_KEY"],
        "aws_secret_access_key": os.environ["RCLONE_SECRET_KEY"],
        "region_name": "us-east-1",     # 値は任意ですが、指定が必要です
    },
)

# Google Drive 側のアクセス制限に配慮して、回数制限をかけておく
spot = bs.Spot("gdrive_app", storage_backend=storage, save_blob=True, tokens_per_minute=60)

@spot.mark(version="v1")
@spot.consume(cost=1)
def generate_large_dataset() -> bytes:
    return b"..." * 1024 * 1024
```

## キャッシュの内容は暗号化されません

`beautyspot` は、結果を平文で保存します。秘密や個人情報を含む結果をクラウドに置く場合は、バケットの暗号化（SSE）とアクセス制御を設定してください。
