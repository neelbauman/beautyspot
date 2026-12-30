# 🌐 Web Applications (FastAPI / Gunicorn)

Web アプリケーションで `beautyspot` を使うときの構成です。

## 1. FastAPI との統合

Spot はモジュールレベルで 1 つ作り、アプリケーションの終了時に `shutdown()` を呼びます。

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI
import beautyspot as bs

spot = bs.Spot(
    "my_web_api",
    tokens_per_minute=60,   # 外部 API の回数制限
    save_sync=False,        # 保存を待たずに応答する
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    # 終了時: バックグラウンドで実行中の保存が終わるのを待つ
    spot.shutdown()

app = FastAPI(lifespan=lifespan)

@spot.mark
@spot.consume(cost=1)
async def predict(text: str) -> dict:
    return await call_external_api(text)

@app.get("/predict")
async def predict_endpoint(text: str):
    return await predict(text)
```

### ストリーミング応答

非同期のジェネレータ関数を `mark` すると、`StreamingResponse` にそのまま渡せます。

```python
from typing import AsyncIterator
from fastapi.responses import StreamingResponse

@spot.mark
async def stream_answer(prompt: str) -> AsyncIterator[str]:
    async for chunk in client.stream(prompt):
        yield chunk.text

@app.get("/stream")
async def stream_endpoint(prompt: str):
    return StreamingResponse(stream_answer(prompt), media_type="text/plain")
```

クライアントが途中で切断した場合、そのストリームは保存されません（[ストリーミング](../guides/streaming.md)）。

## 2. 保存を待つか、待たないか

| | `save_sync=True`（既定） | `save_sync=False` |
|---|---|---|
| 応答時間 | 保存の完了まで待つ | **関数の完了直後に返る** |
| 保存の確実性 | **高い**（失敗は例外になる） | 保存の完了前にプロセスが強制終了されると失われる |
| 向いている用途 | バッチ処理 | **Web API、対話型の UI** |

`save_sync=False` の場合、保存の失敗は例外にならず、ERROR ログと `on_save_error` コールバックで通知されます。監視ツールへの通知は、[保存の失敗を検知する](../guides/caching.md#on_save_error) を参照してください。

## 3. 複数ワーカー（Gunicorn など）での注意

複数のワーカープロセスで動かす場合、プロセスごとに独立した Spot が作られます。

### 回数制限はプロセスごとに適用されます

リミッターの状態は、プロセスのメモリ上にあります。外部 API の上限が毎分 100 でワーカーが 4 つなら、各 Spot には `tokens_per_minute=25` 前後を設定してください。

### 同じ呼び出しが、複数のワーカーで同時に実行されることがあります

「同時に来た同じ呼び出しを 1 回にまとめる」機能は、同じプロセスの中でのみ働きます。別々のワーカーに同時に届いた同じリクエストは、それぞれ実行されます（どちらの結果も正しく、後から保存されたほうが残ります）。

### SQLite への同時書き込み

既定の DB は SQLite（WAL モード）で、複数のプロセスからの読み書きに対応しています。ただし、書き込みが非常に多い場合は `database is locked` が発生することがあります。その規模になったら、[独自の DB バックエンド](../guides/custom_backend.md) や、専用のキャッシュ基盤への移行を検討してください。

## 4. コンテナで動かす場合

既定の保存先は、カレントディレクトリの `.beautyspot/` です。コンテナでは、再起動で失われないよう、永続ボリュームのパスを明示してください。コードを変えたくない場合は、環境変数 `BEAUTYSPOT_DIR=/data/cache` を設定する方法もあります（[保存先を固定する](../guides/usage_patterns.md#beautyspot-dir)）。

```python
db = bs.SQLiteTaskDB("/data/cache/my_web_api.db")
spot = bs.Spot(
    "my_web_api",
    db=db,
    storage_backend=bs.LocalStorage("/data/cache/blobs"),
)
```

この場合、終了時には `spot.shutdown()` に加えて `db.shutdown()` も呼んでください（自分で渡した DB は、自分で停止します）。
