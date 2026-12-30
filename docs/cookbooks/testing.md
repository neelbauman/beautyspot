# 🧪 Testing

`beautyspot` を使ったコードをテストするときのパターンです。

## テストごとに独立した保存先を使う

テストが本番のキャッシュ（`.beautyspot/`）を読み書きしないよう、一時ディレクトリに保存先を作ります。

```python
import pytest
import beautyspot as bs

@pytest.fixture
def spot(tmp_path):
    db = bs.SQLiteTaskDB(tmp_path / "test.db")
    spot = bs.Spot(
        "test",
        db=db,
        storage_backend=bs.LocalStorage(tmp_path / "blobs"),
    )
    yield spot
    spot.shutdown()
    db.shutdown()    # 自分で渡した DB は、自分で停止します

def test_caching(spot):
    calls = []

    @spot.mark
    def double(x: int) -> int:
        calls.append(x)
        return x * 2

    assert double(10) == 20
    assert double(10) == 20     # 2 回目はキャッシュヒット
    assert calls == [10]        # 実行されたのは 1 回だけ
```

## モジュールレベルの Spot を持つコードをテストする

アプリケーションのコードが `spot = bs.Spot("my_app")` をモジュールレベルで作っている場合、最も簡単なのは、テストの間だけカレントディレクトリを一時ディレクトリに変えることです（既定の保存先は、**Spot を作成した時点の**カレントディレクトリからの相対パスです）。

```python
import importlib
import pytest

@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)          # .beautyspot/ が tmp_path の下に作られる
    # または: monkeypatch.setenv("BEAUTYSPOT_DIR", str(tmp_path / "cache"))
    import my_app.llm as module
    module = importlib.reload(module)    # Spot を作り直す
    yield module
    module.spot.shutdown()
```

Spot を関数（ファクトリ）で作るようにしておくと、テストでの差し替えがより簡単になります。

```python
# my_app/cache.py
import beautyspot as bs

def create_spot(name: str = "my_app", **kwargs) -> bs.Spot:
    return bs.Spot(name, **kwargs)
```

## キャッシュが効いていないことをテストで検出する

テストでは、警告をエラーにしておくと、「引数を識別できずにキャッシュが効いていない」状態を見逃しません。

```toml
# pyproject.toml
[tool.pytest.ini_options]
filterwarnings = [
    "error::beautyspot.CacheBypassWarning",
]
```

または、Spot に `strict_keys=True` を指定します（警告の代わりに `KeyGenerationError` が送出されます）。

## LLM の応答を固定してテストする

本物の API を呼ぶテストは、遅く、不安定で、費用がかかります。`beautyspot` のキャッシュをリポジトリに置いて「録画した応答」として使うこともできますが、**キャッシュは平文**であり、応答に秘密が含まれないことを確認する必要があります。
通常は、API を呼ぶ関数をモックに差し替えるほうが単純です。

```python
def test_summarize(spot, monkeypatch):
    monkeypatch.setattr("my_app.llm.client.generate", lambda **_: FakeResponse("要約"))
    ...
```
