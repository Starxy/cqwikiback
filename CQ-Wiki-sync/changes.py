"""One summary per Beijing date per page. Never store page bodies here."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from common import BASE, HERE, emit, pack, pretty, read, require, write


def template_fields(p):
    if not p or p["model"] != "wikitext":
        return {}
    import mwparserfromhell

    values = defaultdict(list)
    for t in mwparserfromhell.parse(p["content"]).filter_templates():
        for arg in t.params:
            k = str(arg.name).strip()
            if (
                arg.showkey
                and not k.isdigit()
                and 0 < len(k) <= 36
                and not re.search(r"[\n<>{}|\[\]]", k)
            ):
                values[k].append(str(arg.value).strip())
    return values


def sections(before, after):
    """Report changed Wikitext sections, without retaining any original source."""
    if not (before and after and before["model"] == after["model"] == "wikitext"):
        return {}

    def index(p):
        positions = defaultdict(list)
        name = "开头"
        for line in p["content"].splitlines():
            m = re.match(r"^(={1,6})\s*(.*?)\s*\1\s*$", line)
            if m:
                label = re.sub(r"<[^>]*>", "", m[2])
                label = re.sub(r"\{\{[^{}]*\}\}", "", label).strip()
                name = (
                    label
                    if 0 < len(label) <= 48 and not re.search(r"[|\[\]{}<>]", label)
                    else "未命名小节"
                )
            positions[name].append(line.strip())
        return positions

    old, new = index(before), index(after)
    result = {}
    if set(old) | set(new) == {"开头"}:
        return result
    for key, values in [
        ("added", [k for k in new if k not in old and k != "开头"]),
        ("changed", [k for k in new if k in old and new[k] != old[k]]),
        ("removed", [k for k in old if k not in new and k != "开头"]),
    ]:
        if values:
            result[key] = values[:20]
    return result


def summarize(old, new, media, across=False):
    pid = (new or old)["pageid"]
    if not new:
        return "当前已无此公开页面，已从本地资料库移除。", [], {}
    text = read(HERE / "annotations.json").get(
        str(pid) + "/" + str(old["revid"] if old else 0) + "/" + str(new["revid"])
    )
    first = template_fields(old) if old else {}
    last = template_fields(new) if old else {}
    fields = [k for k in dict.fromkeys([*last, *first]) if first.get(k) != last.get(k)]
    scores = {}
    for k in fields:
        if "评分" in k and len(first.get(k, [])) == len(last.get(k, [])) == 1:
            a, b = first[k][0], last[k][0]
            if re.fullmatch(r"\d+(?:\.\d+)?", a) and re.fullmatch(r"\d+(?:\.\d+)?", b):
                scores[k] = [a, b]
    if not text:
        parts = []
        if not old:
            parts.append(f"新增页面，源码 {new['size']:,} 字节")
        elif old["title"] != new["title"]:
            parts.append("从「" + old["title"] + "」移动至当前标题")
        if old:
            for key, (a, b) in scores.items():
                parts.append(f"{key} {a} → {b}")
            names = [k for k in fields if k not in scores]
            if names:
                parts.append(
                    "修改了"
                    + "、".join(names[:5])
                    + (f"等 {len(names)} 个模板参数" if len(names) > 5 else "")
                )
            titles = sections(old, new)
            for action, word in [("added", "新增"), ("changed", "调整"), ("removed", "移除")]:
                labels = titles.get(action, [])
                if labels:
                    parts.append(
                        word
                        + "小节「"
                        + "」「".join(labels[:3])
                        + "」"
                        + ("等" if len(labels) > 3 else "")
                    )
            if old["sha1"] != new["sha1"] and not (names or scores or titles):
                parts.append(f"更新源码，净变化 {new['size'] - old['size']:+,} 字节")
        if media:
            parts.append(
                {
                    "add": "新增上传原件",
                    "replace": "更新上传原件",
                    "remove": "移除原件",
                    "rename": "文件改名",
                }.get(media["op"], "更新文件记录")
            )
        text = "。".join(parts or ["修订信息有变动，源码内容未变"]) + "。"
    if across:
        text = "跨日合计。" + text
    return text, fields[:40], scores


def describe_event(e):
    if e["type"] == "log":
        return e.get("logtype", "log") + "/" + e.get("logaction", "")
    return e["type"]


def merge_log(previous, events, old, new, media, until, extra_ids=()):
    """Use a stable page ID even for moves. A latest-only fetch cannot give historical daily diffs."""
    by_title = {p["title"]: i for i, p in [*old.items(), *new.items()]}
    groups = defaultdict(list)
    for e in events:
        pid = e.get("pageid") or by_title.get(e.get("title"), 0)
        if not e.get("title") or e.get("ns", 0) < 0:
            continue
        if e["type"] == "log" and e.get("logtype") not in {
            "move",
            "delete",
            "upload",
            "import",
            "merge",
            "contentmodel",
            "create",
            "managetags",
        }:
            continue
        groups[(pretty(e["timestamp"])[:10], pid, "" if pid else e["title"])].append(e)
    dates = defaultdict(set)
    for day, pid, key in groups:
        dates[pid, key].add(day)
    for pid in extra_ids:
        if not dates.get((pid, "")):
            day = pretty(until)[:10]
            groups[day, pid, ""] = []
            dates[pid, ""].add(day)
    rows = {(r["date"], r["pageid"], "" if r["pageid"] else r["title"]): dict(r) for r in previous}
    for key, batch in groups.items():
        day, pid, name = key
        before = old.get(pid)
        after = new.get(pid)
        tail = batch[-1] if batch else {}
        title = tail.get("title") or (after or before)["title"]
        last = day == max(dates[pid, name])
        multi = len(dates[pid, name]) > 1
        if last and after:
            title = after["title"]
        counts = Counter(describe_event(e) for e in batch)
        if not batch:
            counts["reconcile"] = 1
        rec = rows.get(key)
        if rec:
            counts.update(rec["actions"])
        if last and (after or before):
            summary, fields, scores = summarize(before, after, media.get(pid), multi)
        elif last:
            summary, fields, scores = "该标题目前无公开页面。", [], {}
        else:
            summary, fields, scores = (
                "当天有改动。仅下载最新版本，跨日内容差异合并在最后一天。",
                [],
                {},
            )
        if rec:
            if summary != rec["summary"]:
                summary = rec["summary"] + " " + summary
            fields = list(dict.fromkeys(rec["fields"] + fields))
            scores = {
                **rec["scores"],
                **{k: [rec["scores"].get(k, v)[0], v[1]] for k, v in scores.items()},
            }
        first = batch[0]["timestamp"] if batch else until
        end = tail.get("timestamp", until)
        item = {
            "date": day,
            "pageid": pid,
            "ns": tail.get("ns", (after or before or {}).get("ns")),
            "title": title,
            "first_utc": rec["first_utc"] if rec else first,
            "last_utc": end,
            "events": len(batch) + (rec["events"] if rec else 0),
            "actions": dict(counts),
            "summary": summary,
            "fields": fields,
            "scores": scores,
            "last_revid": (after and after["revid"]) if last else tail.get("revid") or None,
            "scope": "reconcile"
            if not batch
            else ("interval" if multi and last else "activity" if not last else "day"),
        }
        changes = sections(before, after) if last else {}
        if rec:
            for k, v in rec.get("sections", {}).items():
                changes[k] = list(dict.fromkeys(v + changes.get(k, [])))[:20]
        if changes:
            item["sections"] = changes
        if last and pid in media:
            item["media"] = media[pid]
        elif rec and "media" in rec:
            item["media"] = rec["media"]
        rows[key] = item
    return sorted(rows.values(), key=lambda r: (r["date"], r["last_utc"], r["pageid"], r["title"]))


def daily(rows, state):
    result = defaultdict(list)
    for r in rows:
        result[r["date"]].append(r)
    start = datetime.fromisoformat(pretty(state["origin_utc"])[:10])
    end = datetime.fromisoformat(pretty(state["through_utc"])[:10])
    require(0 <= (end - start).days < 50000, "invalid sync period")
    while start <= end:
        result[start.date().isoformat()]
        start += timedelta(days=1)
    return dict(sorted(result.items(), reverse=True))


def stats(rows):
    counts = Counter()
    for r in rows:
        counts.update(r["actions"])
    labels = [f"{len(rows)} 个页面"]
    for key, name in [
        ("edit", "次编辑"),
        ("new", "次新建"),
        ("upload", "条上传日志"),
        ("move", "条移动日志"),
        ("delete", "条删除或恢复日志"),
        ("reconcile", "项清单差异"),
    ]:
        n = sum(v for k, v in counts.items() if k.split("/")[0] == key)
        if n:
            labels.append(f"{n} {name}")
    return "，".join(labels)


def gap_days(state):
    return [(pretty(i["from"])[:10], pretty(i["to"])[:10]) for i in state.get("gaps", [])]


def markdown(rows, state):
    out = [
        "# CQ Wiki 每日变更",
        "",
        f"北京时间 {pretty(state['origin_utc'])} 至 {pretty(state['through_utc'])}。按同一天、同一个页面编号合并。正文和原件只保存最新版。",
        "",
    ]
    for day, group in daily(rows, state).items():
        out.extend(["## " + day, ""])
        if any(a <= day <= b for a, b in gap_days(state)):
            out.extend(
                ["本日的近期更改记录不完整。清单补齐的差异列在核对日，不推测原始编辑日期。", ""]
            )
        if not group:
            out.extend(["本次覆盖时段内没有可列出的页面变更。", ""])
            continue
        out.extend(
            [
                stats(group) + "。以下时间为当日最后一次变更。",
                "",
                "| 时间 | 页面 | 次数 | 具体变化 |",
                "| --- | --- | ---: | --- |",
            ]
        )
        for r in reversed(group):

            def escape(s):
                return re.sub(r"([\\|*_\[\]<>])", r"\\\1", s.replace("\n", " "))

            label = escape(r["title"])
            if r["pageid"]:
                label = "[" + label + "](" + BASE + "index.php?curid=" + str(r["pageid"]) + ")"
            out.append(
                "| "
                + pretty(r["last_utc"])[11:]
                + " | "
                + label
                + " | "
                + str(r["events"] or "核对")
                + " | "
                + escape(r["summary"])
                + " |"
            )
        out.append("")
    out += [
        "## 范围",
        "",
        "这是 Wiki 页面和上传文件的变更。攻略评价和评分由 Wiki 编辑者提供。首日从上次整站核验时刻开始。",
        "",
        "跨日多次编辑只取一次最新正文，较早日期列出活动次数，合并差异归到最后一天。日志内的修订号只用作标识。",
        "",
        "[在原站查看近期更改](https://wiki.biligame.com/cq/Special:RecentChanges)",
    ]
    return "\n".join(out)


def write_log(dest, rows, state, src, files):
    emit(dest / "changes.jsonl", rows)
    write(dest / "CHANGELOG.md", markdown(rows, state))
    names = {a["name"]: a for a in files}
    ids = {p["pageid"] for p in src}
    groups = []
    from urllib.parse import quote

    days = gap_days(state)
    for day, entries in daily(rows, state).items():
        visible = []
        for item in reversed(entries):
            r = dict(item)
            title = r["title"].replace(" ", "_")
            name = title.split(":", 1)[-1] if r["ns"] == 6 else title + "_icon.png"
            if title == "戒指资料概览":
                name = "华丽的戒指.png"
            if title.endswith("——竞技场"):
                name = "竞技场_icon.png"
            icon = names.get(name)
            if (
                icon
                and icon["mime"] in {"image/png", "image/gif", "image/jpeg", "image/webp"}
                and icon["size"] <= 512000
            ):
                r["icon"] = quote(icon["path"], safe="/")
            r["clock"] = pretty(r["last_utc"])[11:]
            r["available"] = r["pageid"] in ids
            visible.append(r)
        groups.append(
            {
                "day": day,
                "stats": stats(entries),
                "items": visible,
                "gap": any(a <= day <= b for a, b in days),
            }
        )
    data = pack(
        {
            "start": pretty(state["origin_utc"]),
            "end": pretty(state["through_utc"]),
            "groups": groups,
        }
    )
    template = (HERE / "timeline.html").read_text(encoding="utf-8")
    scene = (HERE / "scene.svg").read_text(encoding="utf-8")
    write(
        dest / "changes.html",
        template.replace("%%SCENE%%", scene).replace(
            "%%JSON%%", data.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        ),
    )
