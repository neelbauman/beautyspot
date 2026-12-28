# tests/scenarios/test_readme_examples.py
"""README のコード例が、現在の API でそのまま動くことを保証する。

README は利用者が最初に実行するコードである。過去に、改名済みの引数
(`default_wait`) や存在しない属性 (`spot.db`) が残り、Quick Start が
TypeError で失敗する状態になっていた。同じことを繰り返さないよう、
README 中の python ブロックをすべて実行する。
"""

import re
import warnings
from pathlib import Path

import pytest

README = Path(__file__).resolve().parents[2] / "README.md"
_BLOCK = re.compile(r"```python\n(.*?)```", re.DOTALL)


def _python_blocks() -> list[str]:
    return _BLOCK.findall(README.read_text(encoding="utf-8"))


def test_readme_has_python_examples():
    assert len(_python_blocks()) >= 4


@pytest.mark.parametrize(
    "index", range(len(_python_blocks())), ids=lambda i: f"block{i}"
)
def test_readme_python_block_runs(index, tmp_path, monkeypatch):
    # 既定の保存先 (./.beautyspot) がリポジトリを汚さないようにする
    monkeypatch.chdir(tmp_path)
    source = _python_blocks()[index]

    with warnings.catch_warnings():
        # README の例が、非推奨の API やキャッシュされない呼び出しを含まないこと
        warnings.simplefilter("error", DeprecationWarning)
        from beautyspot import CacheBypassWarning

        warnings.simplefilter("error", CacheBypassWarning)
        exec(compile(source, f"README.md[python block {index}]", "exec"), {})
