"""dist/ の配布物 (sdist と wheel) の中身を検査する。

- sdist に、ローカルの成果物 (キャッシュ、レポート、秘密情報) が混入していないこと。
  hatchling はルートの .gitignore しか見ないため、入れ子の .gitignore で無視されて
  いるだけのファイルは、明示的に除外しないと sdist に入る。
- wheel に、型情報と同梱スキルが入っていて、パッケージの外のファイルが無いこと。

CI (``package`` ジョブ) とリリース (``release.yml``) の両方から呼ぶ。
``--version`` を渡すと、配布物のバージョンがそれと一致することも確かめる
(タグと違うバージョンや、開発版を公開しないため)。

使い方: python3 tools/check_dist.py [--version 3.1.0] [dist]
"""

from __future__ import annotations

import argparse
import glob
import os
import sys
import tarfile
import zipfile

ALLOWED_TOP_LEVEL = {
    "src", "tests", ".claude-plugin", "README.md", "CHANGELOG.md",
    "LICENSE", "pyproject.toml", "PKG-INFO", ".gitignore",
}
REQUIRED_IN_WHEEL = (
    "beautyspot/py.typed",
    "beautyspot/skills/beautyspot/SKILL.md",
    "beautyspot/skills/beautyspot/reference.md",
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dist", nargs="?", default="dist")
    parser.add_argument("--version", help="expected version, without the leading 'v'")
    args = parser.parse_args()

    sdists = glob.glob(f"{args.dist}/*.tar.gz")
    wheels = glob.glob(f"{args.dist}/*.whl")
    if len(sdists) != 1 or len(wheels) != 1:
        sys.exit(f"expected one sdist and one wheel in {args.dist}/: {sdists} {wheels}")
    (sdist,), (wheel,) = sdists, wheels

    if args.version:
        expected = (
            f"beautyspot-{args.version}.tar.gz",
            f"beautyspot-{args.version}-py3-none-any.whl",
        )
        if (os.path.basename(sdist), os.path.basename(wheel)) != expected:
            sys.exit(
                f"built {sdist} and {wheel}, but version {args.version} was expected. "
                "Is the tag on this commit, and is the working tree clean?"
            )

    with tarfile.open(sdist) as archive:
        names = [n.split("/", 1)[1] for n in archive.getnames() if "/" in n]
    unexpected = sorted({n.split("/")[0] for n in names} - ALLOWED_TOP_LEVEL)
    leaked = [n for n in names if "decoy" in n or ".beautyspot" in n or "htmlcov" in n]
    if unexpected or leaked:
        sys.exit(f"sdist contains unexpected files: {unexpected} {leaked[:5]}")

    with zipfile.ZipFile(wheel) as archive:
        wheel_names = archive.namelist()
    for required in REQUIRED_IN_WHEEL:
        if required not in wheel_names:
            sys.exit(f"wheel is missing {required}")
    outside = [n for n in wheel_names if not n.startswith(("beautyspot/", "beautyspot-"))]
    if outside:
        sys.exit(f"wheel contains files outside the package: {outside[:5]}")

    print(f"sdist: {len(names)} files, wheel: {len(wheel_names)} files")


if __name__ == "__main__":
    main()
