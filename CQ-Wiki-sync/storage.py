"""Integrity checks, portable deltas and reversible installation of managed files only."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from common import digest, dump, lines, log, pack, read, require, sha, write

BASE_FILES = {
    "README.md",
    "site.json",
    "cqwiki.sqlite3",
    "index.html",
    "verification.json",
    "pages.jsonl",
    "files.jsonl",
    "templates.jsonl",
    "linked_files.jsonl",
    "current.xml.gz",
}
LOG_FILES = {"CHANGELOG.md", "changes.html", "changes.jsonl", "sync.json"}
SUMS = "SHA256SUMS.txt"
PATCH = {
    "manifest.json",
    "pages.jsonl",
    "files.jsonl",
    "linked_files.jsonl",
    "changes.jsonl",
    "current.xml.gz",
}


def blob_name(rel):
    return bool(
        re.fullmatch(
            r'media/[0-9a-f]{2}/(?:\d+|f[a-f0-9]{12})-[^<>:"\\|?*/\x00-\x1f]+\.(?:gif|jpg|png|webp|bmp|pdf)|linked/[a-z0-9]{20,40}\.(?:png|gif|jpg|jpeg|pdf)',
            rel,
            re.IGNORECASE,
        )
    )


def safe(root, rel):
    require(
        isinstance(rel, str) and (rel in BASE_FILES | LOG_FILES | PATCH | {SUMS} or blob_name(rel)),
        f"路径不属于数据集 {rel}",
    )
    path = root
    for part in PurePosixPath(rel).parts:
        require(
            part not in {".", ".."}
            and ":" not in part
            and "\\" not in part
            and part == part.rstrip(". "),
            "非法路径",
        )
        path = path / part
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError("不操作符号链接或目录联接 " + str(path))
    return path


def parse_sums(root):
    result = {}
    with safe(root, SUMS).open(encoding="utf-8") as f:
        for line in f:
            h, name = line.rstrip("\n").split("  ", 1)
            require(re.fullmatch(r"[0-9a-f]{64}", h) and name not in result, "校验清单损坏")
            result[name] = h
    return result


def write_sums(root, checks):
    write(root / SUMS, "\n".join(checks[k] + "  " + k for k in sorted(checks)))


def blob_rows(files, linked):
    for r in files:
        yield r
    for r in linked:
        if r["status"] == "supplement":
            yield r


def asset_map(files, linked):
    result = {}
    for r in blob_rows(files, linked):
        rel = r["path"]
        require(blob_name(rel) and rel not in result, "原件路径无效或重复 " + str(rel))
        result[rel] = r
    return result


def verify_base(root, deep=False):
    sums = parse_sums(root)
    ordinary = BASE_FILES | (LOG_FILES if "sync.json" in sums else set())
    require(ordinary <= set(sums), "基础快照缺文件")
    for k in sorted(ordinary):
        path = safe(root, k)
        require(
            path.is_file() and digest(path) == sums[k],
            f"本地文件有改动或损坏，已停止以保护文件 {k}",
        )
    blobs = asset_map(lines(root / "files.jsonl"), lines(root / "linked_files.jsonl"))
    require(set(sums) == set(blobs) | ordinary, "快照的媒体清单与校验清单不符")
    if deep:
        for name, r in blobs.items():
            data = safe(root, name).read_bytes()
            check_blob(data, r)
            require(sha(data) == sums[name], "媒体 SHA-256 不符 " + name)
    return sums


def check_blob(data, r):
    require(
        len(data) == r["size"] and hashlib.sha1(data).hexdigest() == r["sha1"],
        "媒体大小或 SHA-1 不符 " + r["path"],
    )


def identity(root):
    # Portable across platforms, SQLite builds, zip compression and HTML styling.
    return sha(
        pack(
            [
                read(root / "site.json")["verified_at_utc"],
                *[
                    digest(root / name) if (root / name).is_file() else None
                    for name in (
                        "pages.jsonl",
                        "files.jsonl",
                        "linked_files.jsonl",
                        "changes.jsonl",
                        "sync.json",
                    )
                ],
            ]
        ).encode("utf-8")
    )


def write_patch(patch, manifest):
    dump(patch / "manifest.json", manifest)
    members = {
        p.relative_to(patch).as_posix(): digest(p)
        for p in patch.rglob("*")
        if p.is_file() and p != patch / SUMS
    }
    require(
        set(members) >= PATCH and all(k in PATCH or blob_name(k) for k in members),
        "增量包内容不完整",
    )
    write_sums(patch, members)


def apply_archive(src, patch):
    # Do not use extractall and never trust arbitrary paths from a zip.
    with zipfile.ZipFile(src) as z:
        entries = z.infolist()
        require(
            len(entries) < 60000 and sum(m.file_size for m in entries) < 4 * 1024**3,
            "增量包大小超出限度",
        )
        require(all(m.file_size <= 128 * 1024**2 for m in entries), "单个文件过大")
        names = {m.filename for m in entries}
        require(len(names) == len(entries) and PATCH | {SUMS} <= names, "ZIP 条目缺失或重复")
        for m in entries:
            name = m.filename
            require(name in PATCH | {SUMS} or blob_name(name), "增量包出现非预期路径")
            p = safe(patch, name)
            p.parent.mkdir(exist_ok=True, parents=True)
            with p.open("xb") as dest, z.open(m) as f:
                shutil.copyfileobj(f, dest)
    expected = parse_sums(patch)
    require(set(expected) == names - {SUMS}, "增量包校验清单不符")
    for k, h in expected.items():
        require(h == digest(safe(patch, k)), "增量文件校验失败 " + k)
    m = read(patch / "manifest.json")
    require(m.get("format") == "cq-current-delta/1", "不兼容的增量包")
    return m


def build_zip(root, checks, dest, prefix=""):
    require(not dest.exists(), "输出 ZIP 必须为新临时文件")
    contents = {**checks, SUMS: digest(root / SUMS)}
    with zipfile.ZipFile(dest, "x", zipfile.ZIP_DEFLATED, compresslevel=5, allowZip64=True) as z:
        for name in sorted(contents):
            path = safe(root, name)
            z.write(path, prefix + name)
    with zipfile.ZipFile(dest, "r") as z:
        require(len(z.namelist()) == len(contents), "ZIP 数量不符")
        for name, expected in contents.items():
            with z.open(prefix + name) as f:
                require(
                    hashlib.file_digest(f, "sha256").hexdigest() == expected, "ZIP 校验失败 " + name
                )
    return digest(dest)


def zip_to(root, dest, full=False):
    require(not dest.is_symlink(), "不覆盖符号链接")
    dest = dest.resolve()
    require(
        dest.parent.exists() and not dest.is_relative_to(root.resolve()),
        "请指定数据目录以外的 ZIP 文件",
    )
    require(dest.suffix.lower() == ".zip", "输出文件后缀应为 .zip")
    hashfile = dest.with_suffix(".zip.sha256")
    expected = None
    if dest.exists() or hashfile.exists():
        require(
            dest.is_file() and hashfile.is_file() and not hashfile.is_symlink(),
            "已存在的压缩包没有对应的校验文件，不自动覆盖",
        )
        expected = digest(dest)
        require(
            hashfile.read_text(encoding="utf-8").strip() == expected + "  " + dest.name,
            "现有压缩包校验失败，不自动覆盖",
        )
        with zipfile.ZipFile(dest) as z:
            if full:
                info = json.loads(z.read("CQ-Wiki-current/site.json"))
                require(
                    info.get("base") == "https://wiki.biligame.com/cq/"
                    and info["verified_at_utc"] <= read(root / "site.json")["verified_at_utc"],
                    "已有整站包来源或日期不符",
                )
                if z.read("CQ-Wiki-current/SHA256SUMS.txt") == (root / SUMS).read_bytes():
                    log("完整 ZIP 已与当前目录一致，无需重新打包。")
                    return
            else:
                require(
                    json.loads(z.read("manifest.json")).get("format") == "cq-current-delta/1",
                    "已有文件并非增量包",
                )
    with tempfile.TemporaryDirectory(prefix=".cq-pack-", dir=dest.parent) as tmp:
        new = Path(tmp) / "building.zip"
        h = build_zip(root, parse_sums(root), new, "CQ-Wiki-current/" if full else "")
        checksum = Path(tmp) / "ready.sha256"
        write(checksum, h + "  " + dest.name)
        if expected:
            require(digest(dest) == expected, "ZIP 在生成期间被修改")
        else:
            require(not dest.exists() and not hashfile.exists(), "ZIP 目标已存在")
        if expected:
            os.replace(dest, Path(tmp) / "old.zip")
        try:
            os.replace(new, dest)
            os.replace(checksum, hashfile)
        except BaseException:
            if expected:
                os.replace(Path(tmp) / "old.zip", dest)
            elif dest.is_file() and digest(dest) == h:
                dest.unlink()
            raise
    log("已逐项解压验证", dest.name, dest.stat().st_size, "字节，SHA-256", h)


@contextmanager
def lock(root):
    # Keep the advisory OS lock outside the data and release it on process exit.
    p = root.parent / ("." + root.name + ".sync-lock")
    require(not p.is_symlink(), "同步锁不可为链接")
    with p.open("a+b") as handle:
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise RuntimeError("已有其他同步进程运行中") from e
        yield


def stage_assets(root, stage, patch, old_sums, files, linked):
    """Verify unchanged files where they are. Stage only changed bytes."""
    results = {}
    assets = asset_map(files, linked)
    for name, r in assets.items():
        incoming = patch / name
        if incoming.is_file():
            p = safe(patch, name)
            data = p.read_bytes()
            target = safe(stage, name)
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(data)
        else:
            require(name in old_sums, "增量包缺少原件 " + name)
            data = safe(root, name).read_bytes()
        check_blob(data, r)
        h = sha(data)
        if not incoming.is_file():
            require(h == old_sums[name], "本地原件已修改 " + name)
        results[name] = h
    discarded = {n for n in old_sums if blob_name(n)} - set(results)
    for k in discarded:
        require(digest(safe(root, k)) == old_sums[k], "待替换原件已修改，已停止 " + k)
    return results


def finish_stage(stage, assets):
    sums = dict(assets)
    for k in sorted(BASE_FILES | LOG_FILES):
        sums[k] = digest(safe(stage, k))
    write_sums(stage, sums)
    return sums


def install(root, stage, before, after, replace=os.replace):
    """Replace only checked paths. Restore prior bytes on a busy file or other exception."""
    before = {**before, SUMS: digest(root / SUMS)}
    after = {**after, SUMS: digest(stage / SUMS)}
    require(
        parse_sums(root) == {k: v for k, v in before.items() if k != SUMS}, "同步期间旧清单被更改"
    )
    changes = [n for n in sorted(set(before) | set(after)) if before.get(n) != after.get(n)]
    order = {k: n for n, k in enumerate(("site.json", "sync.json", SUMS), 1)}
    changes.sort(key=lambda k: order.get(k, 0))
    for k in changes:
        current = safe(root, k)
        if k in before:
            require(current.is_file() and digest(current) == before[k], "本地文件被修改 " + k)
        else:
            require(not current.exists(), "目标位置有个人文件 " + k)
        if k in after:
            require(digest(safe(stage, k)) == after[k], "临时目录校验失败 " + k)
    backup = Path(tempfile.mkdtemp(prefix="." + root.name + ".rollback-", dir=root.parent))
    done = []
    try:
        dump(
            backup / "plan.json",
            {
                "before": {k: before.get(k) for k in changes},
                "after": {k: after.get(k) for k in changes},
            },
        )
        for k in changes:
            dest = safe(root, k)
            previous = backup / k
            if k in before:
                previous.parent.mkdir(exist_ok=True, parents=True)
                replace(dest, previous)
            done.append(k)
            if k in after:
                dest.parent.mkdir(exist_ok=True, parents=True)
                replace(stage / k, dest)
        require(
            all(
                (digest(safe(root, k)) == after[k] if k in after else not (root / k).exists())
                for k in changes
            ),
            "提交后文件核验失败",
        )
    except BaseException:
        try:
            for k in reversed(done):
                p = safe(root, k)
                if k in before:
                    os.replace(backup / k, p)
                elif p.exists():
                    require(digest(p) == after[k], "不能确认新增项是否属于本次同步")
                    p.unlink()
        except BaseException as err:
            raise RuntimeError(
                "有文件被占用，原有文件保存在 " + str(backup) + "。关闭占用程序后运行 --recover。"
            ) from err
        shutil.rmtree(backup)
        raise
    shutil.rmtree(backup)


def check_recovery(root, recover):
    folders = [
        p
        for p in root.parent.iterdir()
        if p.name.startswith("." + root.name + ".rollback-") and p.is_dir()
    ]
    if not folders:
        if recover:
            log("没有未完成的安装。")
        return
    require(recover, "检测到中断的安装，请先运行 --recover。")
    require(len(folders) == 1, "有多份中断记录，请先核对目录。")
    temp = folders[0]
    require(
        not temp.is_symlink() and not temp.is_junction() and temp.resolve().parent == root.parent,
        "临时目录路径异常",
    )
    plan = read(temp / "plan.json")
    require(
        "SHA256SUMS.txt" in plan["after"] and set(plan["after"]) == set(plan["before"]),
        "中断记录不完整",
    )

    def actual(p):
        return digest(p) if p.exists() else None

    complete = all(actual(safe(root, n)) == h for n, h in plan["after"].items())
    for n, h in plan["before"].items():
        require(n in BASE_FILES | LOG_FILES | {SUMS} or blob_name(n), "中断记录有未知文件")
        p = safe(root, n)
        v = actual(p)
        backup = safe(temp, n)
        require(v in {None, h, plan["after"][n]}, "文件在中断后已修改 " + n)
        if not complete and h and v != h:
            require(actual(backup) == h, "备份损坏 " + n)
        if backup.exists():
            require(actual(backup) == h, "临时文件已修改 " + n)
    if not complete:
        for k, h in reversed(list(plan["before"].items())):
            p = safe(root, k)
            if actual(p) == h:
                continue
            if h:
                os.replace(temp / k, p)
            elif p.is_file():
                p.unlink()
    verify_base(root, deep=True)
    # Delete only named, hash-checked backup files and the journal, never unrelated data.
    for n in plan["before"]:
        p = safe(temp, n)
        if p.exists():
            p.unlink()
    for subdir in sorted((d for d in temp.rglob("*") if d.is_dir()), key=lambda d: -len(d.parts)):
        subdir.rmdir()
    (temp / "plan.json").unlink()
    temp.rmdir()
    log("中断恢复完成，已核验整站目录。")
