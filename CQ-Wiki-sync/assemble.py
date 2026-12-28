"""Build a clean latest-only snapshot and independently verify its derived data."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict

from catalog import (
    build_catalog,
    enrich,
    extension,
    filemap,
    merge_xml,
    update_meta,
    verify_one,
)
from changes import write_log
from common import (
    BASE,
    cq_media_urls,
    dump,
    lines,
    log,
    pack,
    pretty,
    read,
    require,
    valid_url,
    write,
)
from remote import current_state, img_fields, load_base
from storage import finish_stage, stage_assets


def unique(rows, key):
    table = {}
    for r in rows:
        k = r[key]
        require(k not in table, "重复的 " + key + " " + str(k))
        table[k] = r
    return table


def check_pages(src):
    titles = set()
    revs = set()
    for p in src:
        b = p["content"].encode("utf-8")
        require(
            isinstance(p["pageid"], int)
            and p["pageid"] > 0
            and isinstance(p["revid"], int)
            and p["revid"] > 0,
            "页面编号或修订号异常",
        )
        require(
            len(b) == p["size"] and hashlib.sha1(b).hexdigest() == p["sha1"],
            "页面大小或 SHA-1 不符 " + p["title"],
        )
        require(
            p["title"] not in titles and p["revid"] not in revs and enrich(dict(p)) == p,
            "页面重复或链接异常",
        )
        titles.add(p["title"])
        revs.add(p["revid"])


def merge(old, new, deletions):
    require(
        len(set(deletions)) == len(deletions)
        and set(deletions) <= set(old)
        and not set(deletions) & set(new),
        "删除项与起始版本不符",
    )
    return {**{k: v for k, v in old.items() if k not in deletions}, **new}


def merge_rows(root, patch):
    def index(folder):
        out = {}
        if (folder / "changes.jsonl").exists():
            for row in lines(folder / "changes.jsonl"):
                k = (row["date"], row["pageid"], "" if row["pageid"] else row["title"])
                require(
                    k not in out and pretty(row["last_utc"])[:10] == k[0], "日报有重复项或时区不符"
                )
                require(
                    not set(row) & {"content", "text", "revisions", "old_content", "body"},
                    "日报不得保存源码",
                )
                out[k] = row
        return out

    rows = {**index(root), **index(patch)}
    return sorted(rows.values(), key=lambda r: (r["date"], r["last_utc"], r["pageid"], r["title"]))


def verify_references(src, files, refs):
    found = defaultdict(list)
    for p in src:
        for url in set(cq_media_urls(p["content"])):
            found[url].append(p["pageid"])
    require({a["url"]: a["pageids"] for a in refs} == found, "直链媒体引用页不符")
    lookup = {a["path"]: a for a in files}
    for a in refs:
        if a["status"] == "upload":
            f = lookup[a["path"]]
            require(a["sha1"] == f["sha1"] and a["size"] == f["size"], "直链与原件不符")
        elif a["status"] == "supplement":
            require(a["path"] == "linked/" + a["url"].split("/")[-1], "直链路径错误")
        else:
            require(a["status"] == "unavailable" and not a.get("path"), "直链状态无效")


def verify_database(dest, src, files, meta):
    db = sqlite3.connect(
        (dest / "cqwiki.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1", uri=True
    )
    db.row_factory = sqlite3.Row
    try:
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "数据库损坏")
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "数据库的关联记录缺失")
        require(
            json.loads(pack(meta))
            == {r[0]: json.loads(r[1]) for r in db.execute("select * from metadata")},
            "数据库元数据不一致",
        )
        for row, p in zip(db.execute("select * from pages order by pageid"), src, strict=True):
            require(
                dict(row) == {column: p.get(column) for column in tuple(row.keys())},
                "SQLite 源码与清单不符",
            )
        for row, a in zip(db.execute("select * from files order by name"), files, strict=True):
            require(
                dict(row) == {column: a.get(column) for column in tuple(row.keys())},
                "SQLite 原件与清单不符",
            )
        for table, key in (
            ("templates", "template_calls"),
            ("parameters", "template_parameters"),
            ("links", "wikilinks"),
            ("page_search", "pages"),
        ):
            require(
                db.execute("select count(*) from " + table).fetchone()[0] == meta[key],
                table + " 总数不符",
            )
        diagnostics = []
        for r in db.execute(
            "select f.*,p.revid from file_pages f join pages p using(pageid) where f.status!='direct' order by pageid"
        ):
            v = {
                "pageid": r["pageid"],
                "title": r["title"],
                "revid": r["revid"],
                "status": r["status"],
            }
            if r["status"] == "redirect":
                v.update(target=r["redirect_target"], sha1=r["sha1"], path=r["path"])
            diagnostics.append(v)
        require(len(diagnostics) == meta["file_pages_without_upload"], "文件说明页计数不符")
        return {
            "page_count": len(diagnostics),
            "status_counts": dict(Counter(a["status"] for a in diagnostics)),
            "pages": diagnostics,
        }
    finally:
        db.close()


def verify_view(dest, src, files):
    html = (dest / "index.html").read_text(encoding="utf-8")
    payload = html.split('<script id="payload" type="application/octet-stream">', 1)[1].split(
        "</script>", 1
    )[0]
    rows = json.loads(gzip.decompress(base64.b64decode(payload, validate=True)))
    linked = {a["pageid"]: a for a in files}
    for r, p in zip(rows, src, strict=True):
        require(
            r[:6] == [p[k] for k in ("pageid", "ns", "title", "revid", "timestamp", "model")]
            and r[7] == p["content"]
            and r[8] == p["size"],
            "离线搜索源码不符",
        )
        f = linked.get(p["pageid"])
        require((r[9][0] if r[9] else None) == (f["path"] if f else None), "离线媒体链接不符")
    daily = (
        (dest / "changes.html")
        .read_text(encoding="utf-8")
        .split('<script type="application/json" id="data">', 1)[1]
        .split("</script>", 1)[0]
    )
    entries = [item for day in json.loads(daily)["groups"] for item in day["items"]]
    require(len(entries) == sum(1 for r in lines(dest / "changes.jsonl")), "离线日报数量不符")
    return len(rows)


def check_files(files, src):
    mapped = filemap([img_fields(a) for a in files], {p["title"]: p for p in src})
    require(mapped == files, "原件路径或关联页面不符")
    require(
        all(
            valid_url(a["url"], False)
            and a["name"] == a["title"].split(":", 1)[1].replace(" ", "_")
            for a in files
        ),
        "原件地址与名称不符",
    )


def assemble(root, patch, dest, report, base_sums):
    prev, pages, files = load_base(root)
    state = current_state(root)
    require(
        report["from_utc"] == state["through_utc"] and report["through_utc"] >= report["from_utc"],
        "增量日期与起始快照不符",
    )
    updates = unique(lines(patch / "pages.jsonl"), "pageid")
    imgs = unique(lines(patch / "files.jsonl"), "title")
    require(
        len(updates) == report["upsert_pages"] and len(imgs) == report["upsert_files"],
        "增量清单数量不符",
    )
    changed = merge(pages, updates, report["removed_pageids"])
    uploads = merge(files, imgs, report["removed_file_titles"])
    refs = merge(
        unique(lines(root / "linked_files.jsonl"), "url"),
        unique(lines(patch / "linked_files.jsonl"), "url"),
        report["removed_linked_urls"],
    )
    linked = sorted(refs.values(), key=lambda x: x["url"])
    src = [changed[i] for i in sorted(changed)]
    files = sorted(uploads.values(), key=lambda a: a["name"])
    require(
        len(src) == report["pages_after"] and len(files) == report["files_after"], "增量合并数不符"
    )
    require(
        all(p["timestamp"] <= report["through_utc"] for p in updates.values()),
        "增量出现晚于核验时间的修订",
    )
    check_pages(src)
    check_files(files, src)
    verify_references(src, files, linked)
    for a in imgs.values():
        b = (patch / a["path"]).read_bytes()
        require(not verify_one(b, a, True, full=True), "无法验证增量原件")
    meta = update_meta(prev, src, files, report)
    xsd = merge_xml(root, dest, patch, src, report["removed_pageids"], updates)
    log("XML 通过官方格式校验，每页只有一版，共", len(src), "页。")
    newstate = {
        "format": 1,
        "origin_utc": state["origin_utc"],
        "through_utc": report["through_utc"],
        "anchor": report["anchor"],
        "gaps": list(state.get("gaps", [])),
    }
    if report["gap"]:
        newstate["gaps"].append({"from": report["from_utc"], "to": report["through_utc"]})
    dump(dest / "sync.json", newstate)
    rows = merge_rows(root, patch)
    write_log(dest, rows, newstate, src, files)
    build_catalog(dest, src, files, meta, linked)
    meta = read(dest / "site.json")
    view = verify_view(dest, src, files)
    diagnostics = verify_database(dest, src, files, meta)
    assets = stage_assets(root, dest, patch, base_sums, files, linked)
    log("离线搜索、SQLite 与全部媒体校验通过。")
    v = {
        "verified_at_utc": report["through_utc"],
        "source": BASE,
        "method": report["mode"],
        "since_utc": report["from_utc"],
        "events": report["events"],
        "daily_rows": len(rows),
        "upsert_pages": report["upsert_pages"],
        "upsert_files": report["upsert_files"],
        "page_sha1_matches": len(src),
        "native_xml_pages": len(src),
        "mediawiki_xml_schema": xsd,
        "sqlite_integrity": "ok",
        "sqlite_foreign_key_errors": 0,
        "offline_view_pages": view,
        "local_media_sha1_matches": len(files),
        "unique_file_sha1": meta["unique_file_sha1"],
        "media_bytes": meta["media_bytes"],
        "normalized_file_extensions": sum(
            not a["name"].lower().endswith(extension(a)) for a in files
        ),
        "file_pages_without_direct_upload": diagnostics,
        "template_calls": meta["template_calls"],
        "parameters": meta["template_parameters"],
        "direct_cq_media_urls": {
            "total_urls": len(linked),
            "page_url_pairs": sum(len(a["pageids"]) for a in linked),
            "not_separately_listed": [a for a in linked if a["status"] != "upload"],
        },
    }
    dump(dest / "verification.json", v)
    write(dest / "README.md", guide(meta, v, newstate))
    return finish_stage(dest, assets)


def guide(m, v, state):
    with_files = True
    nsp = m["namespace_counts"]
    dt = m["verified_at_china"].replace("T", " ")[:19]
    html = "使用新版浏览器打开 `index.html`。页面内已包含本地检索数据。"
    if with_files:
        media_section = f"""- `media/` 保存 {m["uploaded_files"]:,} 个本地原件，文件总计 {m["media_bytes"]:,} 字节。可在离线目录的“文件”栏预览图片。PDF 可用本地阅读器打开。"""
        ds = m["direct_cq_media_urls"]
        media_section += f"""
- `linked_files.jsonl` 记录当前源码直接写出的 {ds["unique"]:,} 个站内 CQ 媒体地址，其中 {ds.get("upload", 0):,} 个可对应上传清单，{ds.get("supplement", 0):,} 个可读的额外资源收在 `linked/`，{ds.get("unavailable", 0):,} 个原站无法提供。对应的引用页可用 `media_references` 查询。"""
        for ref in v["direct_cq_media_urls"]["not_separately_listed"]:
            if ref["status"] == "unavailable":
                media_section += f" 原站对页面编号 {'、'.join(map(str, ref['pageids']))} 引用的[这项资源]({ref['url']})返回 {ref['server_response']}，保留引用地址。"
    else:
        media_section = (
            "- 这是文本与索引包，含文件清单和原站下载地址。原图及 PDF 位于单独的完整包内。"
        )
    xml = (
        "- `current.xml.gz` 是由站点公开导出结果合并的 MediaWiki XML，每页恰好一个最新修订。含对应修订的公开署名等元数据。解压后可用 XML 工具读取。"
        if v.get("native_xml_pages")
        else ""
    )
    if with_files and "mediawiki_xml_schema" in v:
        xml += " 已通过 [MediaWiki 官方 0.11 XML Schema](https://www.mediawiki.org/xml/export-0.11.xsd) 校验。"
    lines_ns = "\n".join(
        "| "
        + (m["namespaces"][str(k)] or "主名字空间")
        + " | "
        + str(k)
        + " | "
        + format(nsp[str(k)], ",")
        + " |"
        for k in sorted(map(int, nsp))
        if nsp[str(k)]
    )
    localtext = (
        f"本地原件按所有文件名重复核对字节数与 SHA-1，共通过 {v['local_media_sha1_matches']:,} 项。"
        if with_files
        else "本包对照了站点的当前文件清单。"
    )
    if with_files:
        localtext += " 新增与更新的图片另行解码。"
    counts = v["file_pages_without_direct_upload"]["status_counts"]
    proof = (
        "全部文件说明页可在 SQLite 视图 `file_pages` 中查询。从当前文件清单与重定向关系核对，其中 "
        + str(counts.get("redirect", 0))
        + " 个重定向的目标文件与已收录原件逐个匹配，另有 "
        + str(counts.get("empty_page", 0))
        + " 个空页和 "
        + str(counts.get("description_only", 0))
        + " 个纯说明页没有当前原件。逐页记录见 `verification.json`。"
    )
    return f"""
# 克鲁赛德战记 BWIKI · 当前公开数据

网站为 [克鲁赛德战记 BWIKI]({m["base"]})。北京时间 **{dt}** 完成在线核对。时间字段 `timestamp` 使用 UTC。仅保存当时每个页面和每个上传文件的最新版本。很久没有修改的页面也会保留，其修改时间可能早于采集日期多年。

## 每日变更

[每日变更](changes.html) 支持按日期、标题、参数和摘要检索。点击标题即可在本地查看最新源码。也可直接读取 [Markdown](CHANGELOG.md) 或 [JSONL](changes.jsonl)。每个日期按页面编号合并多次编辑。仅日志保留变化说明和标识，不存旧正文或旧文件。

日志从北京时间 {pretty(state["origin_utc"])} 开始。最新进度保存在 `sync.json` 中。把配套的 `CQ-Wiki-sync` 与本目录并排放置，双击其中的 `update.cmd` 即可按需更新。默认只更新目录，若需要重新打包可运行 `uv run ../CQ-Wiki-sync/sync.py --zip`。无需手动编辑数据文件。

## 使用

{html}支持按标题、源码全文或模板参数搜索。可以将筛选结果导出为 JSON，也可以单独保存源码。预览图需要保持目录结构。自动生成的页面、模板、站点脚本及 Lua 代码均不会在本地运行。原站排版请用详情中的“在原站阅读”。

- `pages.jsonl` 保存 {m["pages"]:,} 个公开页面。每行是一个 UTF-8 JSON 对象，含页面编号 `pageid`、名字空间 `ns`、标题 `title`、最新修订号 `revid`、时间、内容模型、重定向信息、源码 `content` 和 SHA-1。空源码按原样保留。
{xml}
- `files.jsonl` 逐项列出文件名 `name`、文件说明页 `title`、页面编号 `pageid`、原站地址 `url`、MIME、尺寸、字节数、SHA-1 和本地相对路径 `path`。路径按哈希前两位分目录，文件名前加页面编号以防重名。有 {v["normalized_file_extensions"]:,} 个文件按实际 MIME 统一了扩展名。原始字节保持不变。
{media_section}
- `templates.jsonl` 按源码顺序保存 {v["template_calls"]:,} 次模板及解析器函数调用、{v["parameters"]:,} 个参数。嵌套调用也计入。参数按顺序保留，允许同名重复，未求值。
- `cqwiki.sqlite3` 提供相同的页面、文件和模板数据，以及站内链接与全文索引。原件通过 `files.path` 关联。
- `site.json` 记录核对时间、名字空间、内容模型和统计数据。`verification.json` 记录交叉核对结果。`SHA256SUMS.txt` 可校验本包中除它本身以外的全部文件。

## 公开页面范围

| 名字空间 | ID | 页数 |
| --- | ---: | ---: |
{lines_ns}
| 合计 | | {m["pages"]:,} |

其中主名字空间的 {nsp.get("0", 0):,} 个页面包含 {m["main_redirects"]:,} 个重定向。全站有 {m["redirects"]:,} 个重定向、{m["empty_sources"]:,} 个空源码页面。文件说明页与实际上传文件分别计数，有 {m["file_pages_without_upload"]:,} 个文件说明页没有同名当前原件，{m["uploads_without_page"]:,} 个原件没有同名说明页。所有原件按文件名计 {m["uploaded_files"]:,} 个，按 SHA-1 去重后为 {m["unique_file_sha1"]:,} 份。

{proof}

[MediaWiki API]({m["api"]}) 的 `siteinfo.statistics` 显示 {m["site_statistics"]["pages"]:,} 页、{m["site_statistics"]["images"]:,} 个文件。最初全量清单按 `allpages` 和 `allimages` 实际枚举，站点统计存在差额。此后通过 `recentchanges`、当前导出和 `imageinfo` 核对变更。计数以本地最新清单为准。每份源码按 UTF-8 重新计算 SHA-1。{localtext}

范围包括公开可读的 Wiki 页面源码与站内当前上传清单。未采集修订历史、删除内容、非公开数据、站外链接目标、平台后台或动态生成的特殊页面。站点原有源码中的日期、历史叙述或链接按原样保留。页面和媒体权利归相关作者和权利人所有。

## 查询示例

使用支持 SQLite FTS5 和 trigram 的工具打开数据库，或用普通 SQLite 查询常规表。

```sql
-- 常规页面与最新修订
SELECT pageid, title, revid, timestamp, content
FROM pages WHERE title = '副本数据';

-- 包含三个或更多连续字符的短语
SELECT p.pageid, p.title
FROM page_search s JOIN pages p ON p.pageid = s.rowid
WHERE page_search MATCH '勇士图鉴' LIMIT 20;

-- 一至两个字符可以用 instr
SELECT title FROM pages WHERE ns = 0 AND instr(content, '专武') > 0 LIMIT 20;

-- 直接读取模板参数
SELECT title, template, field, value
FROM template_fields
WHERE template = '勇士测评' AND field = '别名' AND trim(value) <> '' LIMIT 20;

-- 由页面标题定位上传原件
SELECT title, path, mime, width, height, sha1
FROM files WHERE name LIKE '%莉莉丝%' LIMIT 20;
```

`links` 中的 `target` 和 `label` 来自 Wikitext。能静态匹配现有页面的链接提供 `target_pageid`，包含命名空间别名和部分相对路径。模板动态生成的链接可能无法静态解析。以 `pages.content` 原文为准。
"""
