# /// script
# requires-python = ">=3.12,<3.15"
# dependencies = ["mwparserfromhell==0.7.3", "lxml==6.2.1", "pillow==13.0.0"]
# ///
"""CQ BWIKI current-only updater. See README.md for recovery and usage."""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
from assemble import (
    assemble,
    check_files,
    check_pages,
    verify_database,
    verify_references,
    verify_view,
)
from catalog import verify_xml
from common import BASE, HERE, Fetch, lines, log, pretty, read, require
from remote import Busy, HistoryGap, collect, current_state, load_base, scan
from storage import (
    apply_archive,
    check_recovery,
    identity,
    install,
    lock,
    verify_base,
    write_patch,
    zip_to,
)


def parse(argv=None):
    p = argparse.ArgumentParser(
        description="CQ Wiki 增量更新。默认读取公开近期更改，更新同级 CQ-Wiki-current 目录。"
    )
    p.add_argument(
        "--root", type=Path, default=HERE.parent / "CQ-Wiki-current", help="已解压的整站数据目录"
    )
    m = p.add_mutually_exclusive_group()
    m.add_argument("--check", action="store_true", help="仅在线检查近期更改，不写入数据目录")
    m.add_argument(
        "--skip-unchanged", action="store_true", help="无新记录时保留现有快照，跨日也不改写"
    )
    m.add_argument("--verify", action="store_true", help="离线校验文件、XML、数据库和检索数据")
    m.add_argument("--apply", type=Path, metavar="PATCH.zip", help="离线应用匹配的增量包")
    m.add_argument(
        "--reconcile",
        action="store_true",
        help="比较当前全量清单，只取回有变化的内容，用于进度过期等情况",
    )
    m.add_argument("--recover", action="store_true", help="恢复意外中断的本地安装")
    p.add_argument(
        "--delta", type=Path, metavar="OUT.zip", help="另存此次变更的最新页面、XML、原件与操作清单"
    )
    p.add_argument("--zip", action="store_true", help="重新生成同级完整 ZIP 与 SHA-256")
    p.add_argument("--debug", action="store_true", help="输出错误详情")
    args = p.parse_args(argv)
    if args.delta and (args.apply or args.check or args.verify or args.recover):
        p.error("--delta 只能与在线更新配合使用")
    if args.zip and (args.check or args.recover):
        p.error("--zip 与 --check 或 --recover 不可并用")
    return args


def preview(report, events):
    from collections import Counter

    days = Counter()
    log(
        "北京时间",
        pretty(report["from_utc"]),
        "至",
        pretty(report["through_utc"]),
        "共",
        len(events),
        "条近期记录。",
    )
    for r in events:
        day = pretty(r["timestamp"])[:10]
        days[(day, r.get("title", "未公开标题"))] += 1
    for (day, title), n in days.items():
        log(" ", day, title, n, "次")


def verify(root):
    sums = verify_base(root, True)
    meta, pages, files = load_base(root)
    src = [pages[i] for i in sorted(pages)]
    media = sorted(files.values(), key=lambda a: a["name"])
    check_pages(src)
    check_files(media, src)
    verify_references(src, media, list(lines(root / "linked_files.jsonl")))
    verify_xml(root / "current.xml.gz", src)
    verify_database(root, src, media, meta)
    if (root / "sync.json").exists():
        current_state(root)
        verify_view(root, src, media)
    log("本地校验通过，共", len(sums), "个文件，", len(src), "页，", len(media), "份上传原件。")


def attempt(root, args, client=None):
    st = current_state(root)
    sums = verify_base(root)
    if not args.apply:
        report, events = scan(client, st, allow_gap=args.reconcile)
        preview(report, events)
        if not args.reconcile and not events:
            site = read(root / "site.json")
            if any(
                report["statistics"][k] != site["site_statistics"][k] for k in ["pages", "images"]
            ):
                raise HistoryGap("统计有变化但未找到对应记录。")
            if (
                args.check
                or args.skip_unchanged
                or pretty(report["through_utc"])[:10] == pretty(st["through_utc"])[:10]
            ):
                log("未发现变更，保留现有数据和上次写入进度。")
                return False
            log("未出现新变更，补记跨日的查询覆盖范围。")
        if args.check:
            return False
    base = identity(root)
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=".cq-sync-") as tmp:
        patch = Path(tmp) / "patch"
        patch.mkdir()
        if args.apply:
            report = apply_archive(args.apply, patch)
            require(report["base_url"] == BASE, "增量包站点不匹配")
            if report["target_id"] == base:
                log("此增量已应用，不重复写入。")
                return False
            require(report["base_id"] == base, "起始版本不同。为避免回退，请改用在线增量更新。")
        else:
            report = collect(root, patch, client, report, events, st)
        dest = Path(tmp) / "latest"
        dest.mkdir()
        result = assemble(root, patch, dest, report, sums)
        target = identity(dest)
        if args.apply:
            require(report["target_id"] == target, "应用后结果与目标版本标识不符")
        else:
            report.update(
                format="cq-current-delta/1", base_url=BASE, base_id=base, target_id=target
            )
            write_patch(patch, report)
            if args.delta:
                require(not args.delta.resolve().is_relative_to(root), "增量包必须写在整站目录外")
                require(args.delta.resolve() != root.with_suffix(".zip"), "请勿与整站 ZIP 同名")
                zip_to(patch, args.delta)
        require(identity(root) == base, "数据在处理期间发生变化")
        install(root, dest, sums, result)
        log(
            "已同步至北京时间", pretty(report["through_utc"]), "。最新清单见", root / "changes.html"
        )
        return True


def main(args):
    require(
        args.root.is_dir() and not args.root.is_symlink() and not args.root.is_junction(),
        "找不到整站目录，请解压完整包或传入 --root 目录",
    )
    root = args.root.resolve()
    require(root != root.parent and root != HERE, "请指定 CQ-Wiki-current 目录")
    with lock(root):
        check_recovery(root, args.recover)
        if args.recover:
            return
        if args.verify:
            verify(root)
        else:
            client = None if args.apply else Fetch()
            for i in range(3):
                try:
                    attempt(root, args, client)
                    break
                except Busy as exc:
                    if i == 2:
                        raise
                    log(str(exc), "。重新查询最新进度。")
        if args.zip:
            zip_to(root, root.parent / (root.name + ".zip"), full=True)


if __name__ == "__main__":
    options = parse()
    try:
        main(options)
    except HistoryGap as e:
        if options.debug:
            raise
        log("未推进同步进度。", str(e), "请运行 uv run sync.py --reconcile 核对当前清单。")
        sys.exit(3)
    except KeyboardInterrupt:
        log("已中断。")
        sys.exit(130)
    except Exception as e:
        if options.debug:
            raise
        log("操作未全部完成。", type(e).__name__, str(e))
        sys.exit(1)
