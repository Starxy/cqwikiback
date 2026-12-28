
# 克鲁赛德战记 BWIKI · 当前公开数据

网站为 [克鲁赛德战记 BWIKI](https://wiki.biligame.com/cq/)。北京时间 **2026-12-28 22:33:15** 完成在线核对。时间字段 `timestamp` 使用 UTC。仅保存当时每个页面和每个上传文件的最新版本。很久没有修改的页面也会保留，其修改时间可能早于采集日期多年。

## 每日变更

[每日变更](changes.html) 支持按日期、标题、参数和摘要检索。点击标题即可在本地查看最新源码。也可直接读取 [Markdown](CHANGELOG.md) 或 [JSONL](changes.jsonl)。每个日期按页面编号合并多次编辑。仅日志保留变化说明和标识，不存旧正文或旧文件。

日志从北京时间 2026-12-24 00:43:10 开始。最新进度保存在 `sync.json` 中。把配套的 `CQ-Wiki-sync` 与本目录并排放置，双击其中的 `update.cmd` 即可按需更新。默认只更新目录，若需要重新打包可运行 `uv run ../CQ-Wiki-sync/sync.py --zip`。无需手动编辑数据文件。

## 使用

使用新版浏览器打开 `index.html`。页面内已包含本地检索数据。支持按标题、源码全文或模板参数搜索。可以将筛选结果导出为 JSON，也可以单独保存源码。预览图需要保持目录结构。自动生成的页面、模板、站点脚本及 Lua 代码均不会在本地运行。原站排版请用详情中的“在原站阅读”。

- `pages.jsonl` 保存 22,394 个公开页面。每行是一个 UTF-8 JSON 对象，含页面编号 `pageid`、名字空间 `ns`、标题 `title`、最新修订号 `revid`、时间、内容模型、重定向信息、源码 `content` 和 SHA-1。空源码按原样保留。
- `current.xml.gz` 是由站点公开导出结果合并的 MediaWiki XML，每页恰好一个最新修订。含对应修订的公开署名等元数据。解压后可用 XML 工具读取。 已通过 [MediaWiki 官方 0.11 XML Schema](https://www.mediawiki.org/xml/export-0.11.xsd) 校验。
- `files.jsonl` 逐项列出文件名 `name`、文件说明页 `title`、页面编号 `pageid`、原站地址 `url`、MIME、尺寸、字节数、SHA-1 和本地相对路径 `path`。路径按哈希前两位分目录，文件名前加页面编号以防重名。有 104 个文件按实际 MIME 统一了扩展名。原始字节保持不变。
- `media/` 保存 10,822 个本地原件，文件总计 965,722,776 字节。可在离线目录的“文件”栏预览图片。PDF 可用本地阅读器打开。
- `linked_files.jsonl` 记录当前源码直接写出的 49 个站内 CQ 媒体地址，其中 47 个可对应上传清单，1 个可读的额外资源收在 `linked/`，1 个原站无法提供。对应的引用页可用 `media_references` 查询。 原站对页面编号 9、21998 引用的[这项资源](https://patchwiki.biligame.com/images/cq/5/5a/3v95lz89cwn7a6wqxr23c51nd8dod6p.png)返回 HTTP 404，保留引用地址。
- `templates.jsonl` 按源码顺序保存 28,390 次模板及解析器函数调用、189,443 个参数。嵌套调用也计入。参数按顺序保留，允许同名重复，未求值。
- `cqwiki.sqlite3` 提供相同的页面、文件和模板数据，以及站内链接与全文索引。原件通过 `files.path` 关联。
- `site.json` 记录核对时间、名字空间、内容模型和统计数据。`verification.json` 记录交叉核对结果。`SHA256SUMS.txt` 可校验本包中除它本身以外的全部文件。

## 公开页面范围

| 名字空间 | ID | 页数 |
| --- | ---: | ---: |
| 主名字空间 | 0 | 7,737 |
| 用户 | 2 | 4 |
| 文件 | 6 | 10,853 |
| MediaWiki | 8 | 43 |
| 模板 | 10 | 3,351 |
| 帮助 | 12 | 3 |
| 分类 | 14 | 10 |
| 属性 | 102 | 83 |
| 表单 | 106 | 1 |
| smw/schema | 112 | 2 |
| 模块 | 828 | 307 |
| 合计 | | 22,394 |

其中主名字空间的 7,737 个页面包含 800 个重定向。全站有 834 个重定向、1,658 个空源码页面。文件说明页与实际上传文件分别计数，有 31 个文件说明页没有同名当前原件，0 个原件没有同名说明页。所有原件按文件名计 10,822 个，按 SHA-1 去重后为 9,645 份。

全部文件说明页可在 SQLite 视图 `file_pages` 中查询。从当前文件清单与重定向关系核对，其中 22 个重定向的目标文件与已收录原件逐个匹配，另有 7 个空页和 2 个纯说明页没有当前原件。逐页记录见 `verification.json`。

[MediaWiki API](https://wiki.biligame.com/cq/api.php) 的 `siteinfo.statistics` 显示 22,369 页、10,818 个文件。最初全量清单按 `allpages` 和 `allimages` 实际枚举，站点统计存在差额。此后通过 `recentchanges`、当前导出和 `imageinfo` 核对变更。计数以本地最新清单为准。每份源码按 UTF-8 重新计算 SHA-1。本地原件按所有文件名重复核对字节数与 SHA-1，共通过 10,822 项。 新增与更新的图片另行解码。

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
