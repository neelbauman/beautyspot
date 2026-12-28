# tests/scenarios/test_agent_skill.py
"""同梱しているコーディングエージェント向けスキルの検証。

スキルは、エージェントが利用者のコードを書くときの拠り所になる。内容が
現在の API とずれていると、誤ったコードが量産される。そこで、スキルに
書かれた python のコード例をすべて実行し、参照しているファイルや
マニフェストの整合性も確認する。

規約: 実行できる例は ```python、説明用の断片は ```py で書く。
"""

import json
import re
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / "src" / "beautyspot" / "skills" / "beautyspot"
DOCS = [SKILL_DIR / "SKILL.md", SKILL_DIR / "reference.md"]

_BLOCK = re.compile(r"```python\n(.*?)```", re.DOTALL)
_LINK = re.compile(r"\]\(([^)#\s]+)(#[^)\s]*)?\)")


def _examples() -> list[tuple[str, int, str]]:
    found = []
    for doc in DOCS:
        for i, source in enumerate(_BLOCK.findall(doc.read_text(encoding="utf-8"))):
            found.append((doc.name, i, source))
    return found


def _frontmatter(text: str) -> dict[str, str]:
    assert text.startswith("---\n"), "frontmatter must start on the first line"
    end = text.index("\n---", 4)
    fields = {}
    for line in text[4:end].splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def test_skill_frontmatter_is_well_formed():
    text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    fields = _frontmatter(text)

    assert fields["name"] == "beautyspot"
    # 一覧に表示される説明は 1,536 文字で切り詰められる
    assert 50 < len(fields["description"]) <= 1536
    # SKILL.md 本体は 500 行未満に保つ (詳細は reference.md へ)
    assert len(text.splitlines()) < 500


def test_skill_links_point_at_bundled_files():
    for doc in DOCS:
        for target, _anchor in _LINK.findall(doc.read_text(encoding="utf-8")):
            if "://" in target:
                continue
            assert (doc.parent / target).is_file(), f"{doc.name}: broken link {target}"


def test_skill_anchors_exist():
    """`reference.md#...` へのリンクが、実在する見出しを指していること。"""

    def slugs(path: Path) -> set[str]:
        out = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("#"):
                title = line.lstrip("#").strip().lower()
                title = re.sub(r"[^\w\- ]", "", title)
                out.add(title.replace(" ", "-"))
        return out

    for doc in DOCS:
        for target, anchor in _LINK.findall(doc.read_text(encoding="utf-8")):
            if "://" in target or not anchor:
                continue
            assert anchor[1:] in slugs(doc.parent / target), (
                f"{doc.name}: missing anchor {target}{anchor}"
            )


def test_skill_has_examples():
    assert len(_examples()) >= 10


@pytest.mark.parametrize(
    "doc,index",
    [(name, i) for name, i, _ in _examples()],
    ids=lambda v: str(v),
)
def test_skill_example_runs(doc, index, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = next(s for n, i, s in _examples() if n == doc and i == index)

    with warnings.catch_warnings():
        from beautyspot import CacheBypassWarning

        # スキルの例が、非推奨の API やキャッシュされない呼び出しを含まないこと
        warnings.simplefilter("error", DeprecationWarning)
        warnings.simplefilter("error", CacheBypassWarning)
        exec(compile(source, f"{doc}[python block {index}]", "exec"), {})


def test_deprecated_names_in_the_skill_are_still_accepted():
    """reference.md の「Deprecated names」表が、実装と一致していること。"""
    import inspect

    import beautyspot as bs

    text = (SKILL_DIR / "reference.md").read_text(encoding="utf-8")
    table = text[text.index("## Deprecated names") : text.index("## What beautyspot does not do")]
    old_names = set(re.findall(r"`(\w+)=`", table.split("|---|---|", 1)[1]))
    news = {"keygen", "tokens_per_minute", "save_sync", "gc_probability",
            "on_save_error", "blob_threshold", "flush_timeout", "flush_poll_interval"}
    olds = old_names - news

    accepted = set(inspect.signature(bs.Spot).parameters) | set(
        inspect.signature(bs.SpotType.mark).parameters
    )
    assert olds, "the table should list deprecated names"
    assert olds <= accepted, f"not accepted any more: {sorted(olds - accepted)}"
    assert news <= accepted


def test_plugin_manifests_point_at_the_bundled_skill():
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
    marketplace = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())

    assert plugin["name"] == "beautyspot"
    for skills_dir in plugin["skills"]:
        assert skills_dir.startswith("./")
        assert (ROOT / skills_dir / "beautyspot" / "SKILL.md").is_file()

    entry = marketplace["plugins"][0]
    assert entry["name"] == plugin["name"]
    assert entry["source"] == "./"
    assert marketplace["owner"]["name"]
