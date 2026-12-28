# tests/cli_runner.py
"""CLI をプロセス内で実行するためのテスト用ヘルパー。

``beautyspot.cli.main(argv)`` を呼び出し、終了コードと出力を捕捉する。
"""

from __future__ import annotations

import io
import sys
from dataclasses import dataclass
from typing import Optional, Sequence

from beautyspot.cli import main


class _Tee(io.StringIO):
    """自分のバッファに加えて、共有バッファにも書き込む。"""

    def __init__(self, shared: io.StringIO):
        super().__init__()
        self._shared = shared

    def write(self, s: str) -> int:
        self._shared.write(s)
        return super().write(s)


@dataclass
class Result:
    exit_code: int
    stdout: str
    stderr: str
    output: str  # stdout と stderr を、書き込まれた順に混ぜたもの


class CliRunner:
    def invoke(self, args: Sequence[str], input: Optional[str] = None) -> Result:
        shared = io.StringIO()
        out, err = _Tee(shared), _Tee(shared)
        saved = sys.stdin, sys.stdout, sys.stderr
        sys.stdin, sys.stdout, sys.stderr = io.StringIO(input or ""), out, err
        try:
            code = main(list(args))
        finally:
            sys.stdin, sys.stdout, sys.stderr = saved
        return Result(code, out.getvalue(), err.getvalue(), shared.getvalue())
