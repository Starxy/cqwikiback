"""Export compact development references from the local CQ BWIKI snapshot, without network access."""

import argparse
import csv
import io
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

WIKI = Path(__file__).resolve().parents[1]
DATABASE = WIKI / "CQ-Wiki-current/cqwiki.sqlite3"
EQUIPMENT = ("武器图鉴", "新武器图鉴", "戒指图鉴", "符文图鉴", "套装符文图鉴")
SKILLS = ("方块技能图鉴", "特殊技能图鉴")
TEMPLATES = ("勇士图鉴", "勇士测评", "副本", *EQUIPMENT, *SKILLS)


def tsv(header: str, rows: Iterable[list[str]]) -> str:
    output = io.StringIO()
    writer = csv.writer(output, delimiter="\t", lineterminator="\n")
    writer.writerow(header.split())
    for row in rows:
        writer.writerow([cell.replace("\t", " ").replace("\r", " ").replace("\n", " ") for cell in row])
    return output.getvalue()


def template_calls(db: sqlite3.Connection) -> dict[tuple[int, str], dict[str, str]]:
    # Keep one call together. Two separate calls with the same name must never be merged.
    query = """
        SELECT p.pageid, p.title, t.call_no, t.name, a.name, a.value
        FROM pages p JOIN templates t USING (pageid) JOIN parameters a USING (pageid, call_no)
        WHERE p.redirect = 0 AND (p.ns = 0 OR (p.ns = 10 AND t.name = '勇士图鉴'))
          AND t.name IN ({}) AND a.named = 1
        ORDER BY p.pageid, t.call_no, a.position
    """.format(",".join("?" for _ in TEMPLATES))
    result: dict[tuple[int, str], dict[str, str]] = {}
    seen: dict[tuple[int, str], int] = {}
    for pid, title, number, name, key, value in db.execute(query, TEMPLATES):
        ident = (pid, name)
        if seen.setdefault(ident, number) != number:
            raise ValueError(f"{title} 有多次 {name} 调用，请先核对取值规则")
        result.setdefault(ident, {})[key] = value.strip()
    return result


def build_indexes(db: sqlite3.Connection) -> dict[str, str]:
    pages: list[tuple[int, str, int, int, str]] = db.execute(
        "SELECT pageid, title, revid, redirect, coalesce(redirect_target, '') FROM pages WHERE ns = 0 ORDER BY pageid"
    ).fetchall()
    if not pages:
        raise ValueError("没有可导出的主名字空间页面")
    templates = dict(db.execute("SELECT title, pageid FROM pages WHERE ns = 10"))
    calls = template_calls(db)
    heroes: list[list[str]] = []
    stages: list[list[str]] = []
    items: list[list[str]] = []
    skills: list[list[str]] = []
    for pid, title, _, redirect, _ in pages:
        if redirect:
            continue
        base = [str(pid), title]
        # Some main pages hold only the review (or no text at all). Avoid legacy “模板:名字数据”.
        for source in (pid, templates.get(f"模板:{title}")):
            if source is None:
                continue
            hero = calls.get((source, "勇士图鉴"))
            if hero and hero.get("名字") == title:
                alias = calls.get((pid, "勇士测评"), {}).get("别名", "")
                fields = ("星级", "职业", "契约类型", "系列", "技能")
                heroes.append(base + [hero.get(k, "") for k in fields] + [alias, str(source)])
                break
        if stage := calls.get((pid, "副本")):
            fields = ("类型", "季度名字", "章节名字", "副本名", "关卡名", "门票名", "门票数", "通关奖励", "编号")
            stages.append([str(pid), *[stage.get(k, "") for k in fields]])
        for name in EQUIPMENT:
            item = calls.get((pid, name), {})
            if item.get("名字"):
                fields = ("名字", "类型", "星级", "职业", "专属", "品级", "套装", "符文1", "符文2")
                items.append(base + [item.get(k, "") for k in fields] + [name])
        for name in SKILLS:
            skill = calls.get((pid, name), {})
            if skill.get("名字"):
                fields = ("名字", "职业", "类型", "被动名", "被动类型", "别名", "级别", "分类")
                skills.append(base + [skill.get(k, "") for k in fields] + [name])
    return {
        "pages.tsv": tsv("pageid 标题 重定向至 revid", ([str(i), t, target, str(r)] for i, t, r, _, target in pages)),
        "heroes.tsv": tsv("pageid 标题 星级 职业 契约类型 系列 技能 别名 图鉴页ID", heroes),
        "stages.tsv": tsv("pageid 类型 季度名字 章节名字 副本名 关卡名 门票名 门票数 通关奖励 编号", stages),
        "equipment.tsv": tsv("pageid 标题 名字 类型 星级 职业 专属 品级 套装 符文1 符文2 模板", items),
        "skills.tsv": tsv("pageid 标题 名字 职业 类型 被动名 被动类型 别名 级别 分类 模板", skills),
    }


def export(database: Path, output: Path, check: bool) -> int:
    if not database.is_file():
        raise FileNotFoundError(f"找不到 {database}，请先检出完整的 CQ-Wiki-current 快照")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        indexes = build_indexes(db)
    if not check:
        output.mkdir(parents=True, exist_ok=True)
    stale = False
    for name, content in indexes.items():
        path = output / name
        changed = not path.exists() or path.read_bytes() != content.encode("utf-8")
        if changed and not check:
            path.write_text(content, encoding="utf-8", newline="\n")
        stale |= changed
        status = ("需刷新" if check else "已刷新") if changed else "一致"
        print(f"{name}  {len(content.splitlines()) - 1} 行  {status}")
    return int(check and stale)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=DATABASE, help="本地 CQ Wiki SQLite 快照")
    parser.add_argument("--check", action="store_true", help="仅比对索引，不写文件")
    args = parser.parse_args()
    raise SystemExit(export(args.database, WIKI / "data", args.check))
