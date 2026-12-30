# src/beautyspot/_fs.py
"""キャッシュ用のディレクトリとファイルを作るときの、共通の規則。

キャッシュには、プロンプトや API の応答が平文で入る。umask に任せると、多くの
環境で他のユーザーから読める権限 (ディレクトリ 0755、ファイル 0644) になるため、
**beautyspot が新しく作るもの**は、所有者だけが読める権限にする。

すでに存在するディレクトリやファイルには触れない。利用者が意図して設定した
権限 (グループでの共有など) や、利用者のデータ置き場を変えないため。
``.gitignore`` を置く条件と同じ考え方である。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from beautyspot.exceptions import ValidationError

logger = logging.getLogger("beautyspot")

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

# 既定の保存先を上書きする環境変数の名前。
WORKSPACE_ENV = "BEAUTYSPOT_DIR"
_DEFAULT_WORKSPACE = ".beautyspot"


def default_workspace() -> Path:
    """既定の保存先のディレクトリを返す。

    環境変数 ``BEAUTYSPOT_DIR`` があればその場所 (``~`` は展開する)、無ければ
    カレントディレクトリの ``.beautyspot``。

    カレントディレクトリからの相対パスだけだと、同じスクリプトを別のディレクトリ
    から実行したとき (cron、IDE、コンテナ) に、別の空のキャッシュが黙って使われる。
    環境変数で場所を固定できるようにして、コードを変えずにそれを避けられるようにする。

    ``bs.Spot``・``SQLiteTaskDB()``・CLI は、すべてこの関数を通して既定の場所を
    決める (場所を決める規則を 2 か所に書かない)。
    """
    override = os.environ.get(WORKSPACE_ENV, "").strip()
    if not override:
        return Path(_DEFAULT_WORKSPACE)
    workspace = Path(override).expanduser()
    if workspace.exists() and not workspace.is_dir():
        raise ValidationError(
            f"{WORKSPACE_ENV} must name a directory, but {str(workspace)!r} is a "
            f"file. Point {WORKSPACE_ENV} at a directory, or unset it to use "
            f"./{_DEFAULT_WORKSPACE}/."
        )
    return workspace


def describe_workspace(workspace: Path) -> str:
    """メッセージに出す、保存先の呼び名。"""
    if os.environ.get(WORKSPACE_ENV, "").strip():
        return f"{workspace} (set by {WORKSPACE_ENV})"
    return f"{_DEFAULT_WORKSPACE}/"


def ensure_cache_dir(directory: Path) -> bool:
    """ディレクトリを (無ければ) 作り、新しく作った場合は True を返す。

    新しく作るディレクトリは、途中の階層も含めて 0700 にする。``directory`` 自身を
    新しく作った場合は、キャッシュを誤ってコミットしないよう ``.gitignore``
    (内容は ``*``) を置く。既存のディレクトリ (利用者のデータ置き場や
    プロジェクト直下など) には書き込まない。そこにある無関係なファイルまで
    Git から見えなくなるため。
    """
    if directory.exists():
        return False

    # `mkdir(parents=True, mode=...)` の mode は末端にしか効かないので、
    # 無い階層を上から順に作る。
    missing = []
    current = directory
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for path in reversed(missing):
        try:
            path.mkdir(mode=PRIVATE_DIR_MODE)
        except FileExistsError:
            pass  # 別のスレッド・プロセスが先に作った

    gitignore_path = directory / ".gitignore"
    if not gitignore_path.exists():
        try:
            gitignore_path.write_text("*\n")
        except OSError as e:
            # 権限の問題などで書けない場合は、処理を続ける (ログのみ)
            logger.warning(f"Failed to create .gitignore in {directory}: {e}")
    return True


def create_private_file(path: Path) -> bool:
    """ファイルが無ければ、空のファイルを 0600 で作る。新しく作った場合は True。

    SQLite は、DB ファイルを umask どおりの権限 (多くは 0644) で作る。先に空の
    ファイルを 0600 で作っておくと、SQLite はそれをそのまま使い、WAL / SHM の
    ファイルにも同じ権限を引き継ぐ。すでにあるファイルの権限は変えない。
    """
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE)
    except FileExistsError:
        return False
    except OSError as e:
        # 作れない場所でも、ここでは失敗させない (後続の接続が本来のエラーを出す)
        logger.debug(f"Could not pre-create {path}: {e}")
        return False
    os.close(fd)
    return True
