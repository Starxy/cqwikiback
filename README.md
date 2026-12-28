# CQ Wiki 快照

本仓库保存[克鲁赛德战记 BWIKI](https://wiki.biligame.com/cq/) 的公开页面、站内上传原件、可获取的补充图片和离线检索数据。页面和图片权利归原作者及相关权利人所有。仅采集公开的当前版本，Git 历史记录每次备份的结果。

## 使用快照

```sh
git clone --depth 1 https://github.com/Starxy/cqwikiback.git
cd cqwikiback
```

- 在本地浏览器打开 `CQ-Wiki-current/index.html` 查正文、模板参数和图片，打开 `CQ-Wiki-current/changes.html` 查每日变化。
- [快照说明](CQ-Wiki-current/README.md)列出最新核对时间、覆盖范围和 SQLite 查询示例。原图保存在 `media/` 和 `linked/` 中，路径相对 `CQ-Wiki-current/`。
- [变动清单](CQ-Wiki-current/CHANGELOG.md)按北京时间分日。程序可读取 `changes.jsonl`。每个页面仅保留本次同步时的最新修订。
- [data/](data/) 收录从 SQLite 导出的标题、勇士、技能、装备及副本五张 TSV 表，字段与 MaaCQSquire 使用的索引一致。

## 自动更新

[Sync CQ Wiki](https://github.com/Starxy/cqwikiback/actions/workflows/sync.yml) 计划于每天北京时间 **18:00**（UTC 10:00）运行，也可在 Actions 页面选择 **Run workflow** 手动触发。GitHub 排队可能导致启动时间推迟。

工作流从 `main` 读取上次的 `sync.json`，查询近期编辑和上传记录，按需更新正文、原件、离线页面、SQLite、XML 与索引。若近期记录不足以覆盖上次进度，工具返回退出码 3，工作流自动核对全站清单。其他错误直接中止。核验通过后才会向 `main` 提交变更。没有新记录时保留原快照及核对时间，最近一次检查结果见 Actions 日志。

## 本地验证

安装 [uv](https://docs.astral.sh/uv/) 后在仓库根目录运行。首次执行会下载脚本所需依赖。

```sh
uv run --script CQ-Wiki-sync/sync.py --verify
uv run CQ-Wiki-sync/export_wiki.py --check
```

手动更新时，先运行 `uv run --script CQ-Wiki-sync/sync.py --skip-unchanged`，再运行 `uv run CQ-Wiki-sync/export_wiki.py` 并执行上述验证。增量包、全站核对和中断恢复见[同步工具说明](CQ-Wiki-sync/README.md)。
