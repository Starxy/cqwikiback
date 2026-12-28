# CQ Wiki 增量更新

通过 [cqwikiback](../README.md) 获取快照后，工具会自动查找同级的 `CQ-Wiki-current`。日常更新由 GitHub Actions 执行，独立克隆的本地仓库可用 `git pull --ff-only` 获取已核验的快照。

## 旧版压缩包

- 已下载 2026 年 12 月 24 日 09:44:28 的整站包，或正在使用本机已经更新的目录时，直接打开 [每日变更](../CQ-Wiki-current/changes.html)，无需再打补丁。
- 已有同日 00:43:10 的整站快照时，把 `CQ-Wiki-sync.zip` 解压到它的上一级，让 `CQ-Wiki-sync`、`CQ-Wiki-delta.zip` 和 `CQ-Wiki-current` 三者并排。在工具目录内双击 [apply.cmd](apply.cmd) 即可应用随附增量。如果已有对应整站 ZIP 和校验文件，会同时刷新整站 ZIP。随附补丁覆盖 9 个既有页面、1 个新文件说明页和 1 张新原图。
- [首日变更](CHANGELOG.md) 列出本次增量内容。以后请看资料库内的 [持续更新日志](../CQ-Wiki-current/changes.html)。以下时间均为北京时间。

## 每次更新

Windows 下双击 [update.cmd](update.cmd)。命令会读取 [CQ BWIKI 的公开接口](https://wiki.biligame.com/cq/api.php)，按需取回当前版本，成功后打开离线日报。关闭正在写入或占用数据库的程序可避免文件替换失败。此工具不会设置定时任务。

首次运行需要 [uv](https://docs.astral.sh/uv/) 和网络，以便准备脚本声明的 Python 依赖。已准备好依赖的机器可用 `uv run --offline sync.py --apply ../CQ-Wiki-delta.zip` 断网应用补丁。工具不需要站点登录、Cookie 文件或 API 密钥。

### 在本目录打开命令行

| 用途 | 命令 |
| --- | --- |
| 只看上次进度以来的页面、日期和次数 | `uv run sync.py --check` |
| 立即更新本地资料库 | `uv run sync.py` |
| 仅在有新记录时改写本地资料库 | `uv run sync.py --skip-unchanged` |
| 刷新仓库根目录下的五张 TSV 索引 | `uv run export_wiki.py` |
| 更新并另存一份可转交的增量包 | `uv run sync.py --delta ../CQ-Wiki-delta.zip` |
| 对另一份匹配的整站快照应用增量包 | `uv run sync.py --apply ../CQ-Wiki-delta.zip` |
| 更新并重新打包整站 ZIP | `uv run sync.py --zip` |
| 离线核验数据、媒体与检索索引 | `uv run sync.py --verify` |
| 核验后仅从本地重新打包 | `uv run sync.py --verify --zip` |
| 上次进度过期，重新比较全站当前清单 | `uv run sync.py --reconcile` |
| 断电等意外导致安装中断后恢复 | `uv run sync.py --recover` |

数据目录在其他位置时，在命令后加 `--root "D:\资料\CQ-Wiki-current"`。直接执行 `uv run sync.py` 默认只更新解压目录。双击 `update.cmd` 时，如果旁边已有 `CQ-Wiki-current.zip` 和对应校验文件，也会在内容变化后重新打包。需要约 1 GB 临时空间。无变化时不重复打包。

### 阅读变更

- [每日变更](../CQ-Wiki-current/changes.html) 支持按北京时间选择日期、查询标题、模板参数名和摘要。点标题查看本地最新源码或原件，点右侧链接前往原站。
- [Markdown 清单](../CQ-Wiki-current/CHANGELOG.md) 适合阅读和做笔记。[变化记录 JSONL](../CQ-Wiki-current/changes.jsonl) 每行是一个日期和页面编号的合并结果，时间戳采用 UTC。可按 `date`、`pageid` 取出相应页面并用 `pageid` 关联 `pages.jsonl` 或 SQLite 的 `pages` 表。
- `events` 为当天相关记录数。`actions` 为分类计数。`last_revid` 为最后观察到的修订编号，已删除时可能为空。`fields` 列出更改的命名模板参数。`scores` 保存识别到的评分数值变化。`sections` 列出变动的章节标题。`media` 说明原件操作。旧页面正文、增量前的文件内容和中间修订均不写入日报。
- 首批人工核对的摘要保存在 `annotations.json`，只有起止修订完全匹配时才使用。以后按源码自动比较模板字段、数值和小节标题，无法稳妥判断时只报告字节变化。日志记录 Wiki 编辑，不能据此推断游戏本体已更新。
- 若同一页跨数天编辑而期间没有运行本工具，仍按日记录活动。为遵守仅取最新版的要求，不下载中间版本。较早日期的 `scope` 为 `activity`，合并内容差异记在最后一天并标记为 `interval`。同一天重复更新会合并次数和摘要。若每天均需获得当日独立差异，宜每天运行一次。

### 用于增量导入

`CQ-Wiki-delta.zip` 是针对特定起始版本的补丁。不要直接解压到整站目录，否则会把完整清单替换成局部清单。使用 `--apply` 可在本地重建整套数据。已有最新整站包时，无需再应用同一补丁。

- `manifest.json` 中的 `base_id` 和 `target_id` 分别标识起点与结果。`from_utc`、`through_utc` 记录已核对的时间范围。`anchor` 是下次查询重叠检查的近期更改编号及时间。遇到重复补丁时跳过，遇到不匹配的起点时停止。
- 自行导入其他数据库时，在单个事务内先按 `removed_pageids`、`removed_file_titles`、`removed_linked_urls` 移除消失的对象。再按 `pageid` 写入 `pages.jsonl`，按 `title` 写入 `files.jsonl`，按 `url` 写入 `linked_files.jsonl`。文件改名可能同时涉及旧标题移除和新标题写入。用最新清单对应的文件替换旧原件，删除已没有引用的旧路径。移动有时还会在原名下产生新重定向页。
- 增量 `current.xml.gz` 只含本轮新增或需要替换的页面，每页恰好一个修订。`changes.jsonl` 是需要按日期和页面编号替换的日报记录，遇到编号为零的记录再按标题区分。同一天有多次同步时不可简单累加次数。
- 补丁内附 `SHA256SUMS.txt`。仅使用来源可信且校验通过的补丁。相同文件名生成的新补丁只包含该次运行的变化。若另一台机器错过了补丁，可以直接在那台机器进行在线同步。

### 完整性与恢复

使用 [RecentChanges](https://www.mediawiki.org/wiki/API:RecentChanges) 按时间和记录号分页。核对上一条近期记录，避免时间边界重复或漏项。对有关标题仅请求当前导出和当前 `imageinfo`。再次读取近期记录，发现采集期间仍有变动时重试。引用未变且已知不可用的站内直链沿用原报告。

[近期更改会按站点设置定期清理](https://www.mediawiki.org/wiki/Manual:$wgRCMaxAge)。无法确认覆盖范围时停止并返回退出码 3。用 `--reconcile` 比较各名字空间的 `allpages`、`allimages` 清单，只补取变化的正文和原件。已经过期的逐日活动不能从当前清单恢复。缺口会单独标注，新增确认的差异以核对日列出。

源码按 UTF-8 字节数与 SHA-1 核验。全站 XML 通过附带的 MediaWiki 0.11 Schema 校验。脚本在临时目录重建模板、站内链接、全文检索和离线页面，独立核对 SQLite、离线页面与媒体清单，最后才替换受管文件。已修改的本地受管文件会阻止覆盖，请把个人笔记另存。遇到网络限制或文件无法验证时，请稍后重试。

同一天没有新记录时，默认不改写快照。跨日运行时会补记没有变化的日期。网页、XML、JSONL 和 SQLite 都属于同一份最新数据的不同格式。同步进度保存在数据目录的 `sync.json` 中，请勿手动修改。

开发验证可运行 `uv run --with mwparserfromhell==0.7.3 --with pillow==13.0.0 --with lxml==6.2.1 python -B -m unittest test_sync`。测试使用本地构造的数据，不写入实际快照。
