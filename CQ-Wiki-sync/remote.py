"""Read-only collection. A gap requires an explicit current inventory comparison."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
from collections import defaultdict

from PIL import Image

from catalog import enrich, filemap, getxml, join_xml, parse_export, parts, verify_one
from changes import merge_log
from common import (
    API,
    BASE,
    Missing,
    cq_media_urls,
    emit,
    lines,
    log,
    read,
    require,
    sha,
    valid_url,
)

RC = {"list": "recentchanges", "rctype": "edit|new|log", "rcprop": "ids|title|timestamp|loginfo"}
IMG_KEYS = (
    "name",
    "title",
    "size",
    "width",
    "height",
    "sha1",
    "url",
    "timestamp",
    "mime",
    "mediatype",
)
IMAGE_PROPS = "url|sha1|size|mime|timestamp|mediatype"


class HistoryGap(Exception):
    pass


class Busy(Exception):
    pass


def stamp(event):
    return {"timestamp": event["timestamp"], "rcid": event["rcid"]}


def query_batches(client, params):
    cursor = {}
    seen = set()
    while True:
        data = client.query(**params, **cursor)
        if (
            "query" not in data
            and params.get("generator") == "allpages"
            and data.get("batchcomplete")
        ):
            data["query"] = {"pages": []}
        require("query" in data and "curtimestamp" in data, "API 没有返回结果或服务器时间")
        yield data
        cursor = data.get("continue")
        if not cursor:
            require(data.get("batchcomplete") is True, "API 分页结果不完整")
            return
        key = json.dumps(cursor, sort_keys=True)
        require(key not in seen, "接口重复返回相同的分页位置")
        seen.add(key)


def previous_marker(client, when):
    data = client.query(**RC, rcdir="older", rcstart=when, rclimit=1)
    rows = data["query"]["recentchanges"]
    if not rows:
        return None
    require(rows[0]["timestamp"] <= when, "更改时间超出起点")
    return stamp(rows[0])


def scan(client, state, allow_gap=False):
    previous = state["through_utc"]
    anchor = state.get("anchor")
    cold = state.get("format") is None
    if not anchor and not state.get("known_empty"):
        anchor = previous_marker(client, previous)
    if not anchor and not allow_gap and not state.get("known_empty"):
        raise HistoryGap("近期更改已无法覆盖上次核验时间。")
    start = anchor["timestamp"] if anchor else previous
    query = {
        **RC,
        "rcdir": "newer",
        "rcstart": start,
        "rclimit": 500,
        "meta": "siteinfo",
        "siprop": "statistics",
    }
    if allow_gap:
        query["siprop"] += "|namespaces|namespacealiases|general"
    entries = {}
    through = None
    for data in query_batches(client, query):
        if through is None:
            through = data["curtimestamp"]
            require(through >= previous, "服务器时间早于本地进度")
            info = data["query"]
        for e in data["query"]["recentchanges"]:
            require(e.get("timestamp") and e.get("rcid"), "缺少近期更改标识")
            if e["timestamp"] > through:
                continue
            if e["rcid"] in entries:
                require(entries[e["rcid"]] == e, "近期更改编号冲突")
            entries[e["rcid"]] = e
    events = sorted(entries.values(), key=lambda e: (e["timestamp"], e["rcid"]))
    gap = (not anchor and not state.get("known_empty")) or (
        bool(anchor) and not any(stamp(e) == anchor for e in events)
    )
    if gap and not allow_gap:
        raise HistoryGap("上次记录已超出站点的近期更改保留范围。")
    # The very first snapshot was verified through an inclusive timestamp.
    # Subsequent scans overlap the last record so that later events at the same second survive.
    if cold or gap or not anchor:
        fresh = [
            e
            for e in events
            if e["timestamp"] > previous
            or (
                e["timestamp"] == previous
                and not cold
                and e["rcid"] > (anchor or {}).get("rcid", 0)
            )
        ]
    else:
        fresh = [
            e for e in events if (e["timestamp"], e["rcid"]) > (anchor["timestamp"], anchor["rcid"])
        ]
    if not allow_gap and any((e.get("actionhidden") or not e.get("title")) for e in fresh):
        raise HistoryGap("有不可见的操作标题，需要核对当前清单。")
    result = {
        "from_utc": previous,
        "through_utc": through,
        "anchor": stamp(events[-1]) if events else (None if gap else anchor),
        "mode": "reconcile" if allow_gap else "incremental",
        "gap": gap,
        "events": len(fresh),
        "statistics": {k: info["statistics"][k] for k in ("pages", "articles", "images")},
    }
    if allow_gap:
        ns = {k: v for k, v in info["namespaces"].items() if int(k) >= 0}
        result.update(
            namespaces={k: v["name"] for k, v in ns.items()},
            canonical_namespaces={k: v.get("canonical", "") for k, v in ns.items()},
            namespacealiases=info["namespacealiases"],
            generator=info["general"]["generator"],
        )
    return result, fresh


def current_state(root):
    site = read(root / "site.json")
    require(
        site["base"] == BASE and site["api"] == API and site["has_media_files"],
        "需要 CQ-Wiki-current 整站完整目录",
    )
    statepath = root / "sync.json"
    if not statepath.is_file():
        return {"origin_utc": site["verified_at_utc"], "through_utc": site["verified_at_utc"]}
    st = read(statepath)
    require(
        st["format"] == 1 and st["through_utc"] == site["verified_at_utc"], "本地进度与快照不符"
    )
    return st


def load_base(root):
    site = read(root / "site.json")
    pages = {a["pageid"]: a for a in lines(root / "pages.jsonl")}
    files = {a["title"]: a for a in lines(root / "files.jsonl")}
    require(
        len(pages) == site["pages"] and len(files) == site["uploaded_files"],
        "上次页面或文件清单不完整",
    )
    return site, pages, files


def img_fields(a):
    return {k: a.get(k) for k in IMG_KEYS}


def page_key(x):
    return (x["ns"], x["title"], x["revid"], x["size"], bool(x["redirect"]))


def info_key(x):
    return (x["ns"], x["title"], x["lastrevid"], x["length"], bool(x.get("redirect")))


def touched(events, pages):
    titles = set()
    for e in events:
        if e.get("ns", 0) < 0 or not e.get("title"):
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
        titles.add(e["title"])
        if e.get("pageid") in pages:
            titles.add(pages[e["pageid"]]["title"])
        if e.get("logtype") == "move":
            params = e.get("logparams") or {}
            target = params.get("target_title") or params.get("4::target")
            if not target:
                raise HistoryGap("移动日志缺少目标标题。")
            titles.add(target)
    return titles


def inventory(client, report, pages, files):
    live = {}
    imgs = {}
    for ns in sorted(map(int, report["namespaces"])):
        for d in query_batches(
            client, {"generator": "allpages", "gapnamespace": ns, "gaplimit": 500, "prop": "info"}
        ):
            for p in d["query"].get("pages", []):
                require(p["pageid"] not in live and p["ns"] == ns, "全站清单有重复项，请重试")
                live[p["pageid"]] = p
        log("核对名字空间", ns, "累计", len(live), "页")
    for d in query_batches(client, {"list": "allimages", "ailimit": 500, "aiprop": IMAGE_PROPS}):
        for a in d["query"]["allimages"]:
            require(a["title"] not in imgs, "文件清单有重复项")
            imgs[a["title"]] = img_fields(a)
    require(
        len(live) >= len(pages) * 0.90 and len(imgs) >= len(files) * 0.90,
        "当前清单大幅缩小，无法安全确认移除项。",
    )
    diff = set()
    for pid, x in live.items():
        if pid not in pages or info_key(x) != page_key(pages[pid]):
            diff.add(x["title"])
    for pid, p in pages.items():
        if pid not in live or page_key(p) != info_key(live[pid]):
            diff.add(p["title"])
    changed = {
        title
        for title in set(files) | set(imgs)
        if (img_fields(files[title]) if title in files else None) != imgs.get(title)
    }
    # A media-only change has its own current image manifest, even without a description page.
    diff.update(changed)
    return diff, live, imgs


def title_batches(titles):
    from urllib.parse import quote

    group = []
    for t in sorted(titles):
        require(t and "|" not in t and "\n" not in t and "\r" not in t, "非法页面标题")
        if group and (len(group) >= 35 or len(quote("|".join(group + [t]))) > 4600):
            yield group
            group = []
        group.append(t)
    if group:
        yield group


def fresh_exports(client, titles, existing_files, through, full=False):
    fresh = {}
    fragments = {}
    header = None
    images = {}
    missing = []
    for group in title_batches(titles):
        d = client.query(
            titles="|".join(group), prop="info|imageinfo", iiprop=IMAGE_PROPS, iilimit=1, export=1
        )
        result = d["query"]["pages"]
        # MediaWiki can emit iicontinue for earlier upload versions. Never follow it.
        if d.get("continue"):
            require(set(d["continue"]) <= {"iicontinue", "continue"}, "本批页面返回不完整")
        require(
            len(result) == len(group) and {p["title"] for p in result} == set(group),
            "页面查询没有精确返回请求的标题",
        )
        lookup = {}
        for p in result:
            require(not p.get("invalid") and not p.get("known"), "标题无效或非公开")
            if p.get("missing"):
                missing.append(p["title"])
            else:
                require(p.get("pageid") and p.get("lastrevid"), "缺少页面修订信息")
                lookup[p["pageid"]] = p
            if p.get("ns") != 6 or full:
                continue
            info = p.get("imageinfo", [])
            if info and not p.get("redirect"):
                require(
                    len(info) == 1 and p.get("imagerepository") == "local",
                    "文件不是可核对的当前站内上传",
                )
                a = info[0].copy()
                if a["timestamp"] > through:
                    raise Busy("采集期间有文件更新")
                a.update(title=p["title"], name=p["title"].split(":", 1)[1].replace(" ", "_"))
                images[p["title"]] = img_fields(a)
            elif p["title"] in existing_files and not full:
                # Never discard a previous upload because imageinfo was omitted.
                name = existing_files[p["title"]]["name"]
                confirm = client.query(list="allimages", aifrom=name, ailimit=1, aiprop=IMAGE_PROPS)
                listing = confirm["query"]["allimages"]
                require(not listing or listing[0]["name"] != name, "原件仍在清单，暂不移除")
        if lookup:
            xml = getxml(d)
            items = parse_export(xml, lookup)
            head, chunks = parts(xml)
            require(set(chunks) == set(lookup), "本批导出有缺页")
            header = head
            for p in items:
                if p["timestamp"] > through:
                    raise Busy("采集期间出现了新修订")
                require(p["pageid"] not in fresh, "重复的页面编号")
                fresh[p["pageid"]] = enrich(p)
            fragments.update(chunks)
    return fresh, images, header, fragments, missing


def combine(pages, files, titles, updates, pictures):
    revised = {i: p for i, p in pages.items() if p["title"] not in titles}
    revised.update(updates)
    bytitle = {p["title"]: p for p in revised.values()}
    require(len(revised) == len(bytitle), "标题冲突")
    merged = {k: img_fields(a) for k, a in files.items() if k not in titles}
    merged.update(pictures)
    names = filemap(sorted(merged.values(), key=lambda x: x["name"]), bytitle)
    return revised, {a["title"]: a for a in names}


def confirm_removed(client, removed):
    for n in range(0, len(removed), 40):
        ids = set(removed[n : n + 40])
        d = client.query(prop="info", pageids="|".join(str(i) for i in sorted(ids)))
        absent = {
            int(p["pageid"]) for p in d["query"]["pages"] if p.get("missing") and p.get("pageid")
        }
        require(absent == ids, "有页面可能改名或暂时不可见，已停止。请用 --reconcile 核实。")


def media_ops(files, current):
    result = {}
    for title in sorted(set(files) | set(current)):
        a, b = files.get(title), current.get(title)
        if a == b:
            continue
        f = b or a
        pid = f.get("pageid")
        if not pid:
            continue
        op = "add" if not a else "remove" if not b else "replace"
        detail = {"op": op, "name": f["name"]}
        if b:
            detail.update(path=b["path"], size=b["size"], sha1=b["sha1"], mime=b["mime"])
        if pid in result and result[pid]["op"] in ("add", "remove") and op in ("add", "remove"):
            detail = detail if b else result[pid]
            detail["op"] = "rename"
        result[pid] = detail
    return result


def source_bytes(root, idx, item, client):
    h = item["sha1"]
    if h in idx:
        b = (root / idx[h]["path"]).read_bytes()
    else:
        b = client.request(item["url"])
    error = verify_one(b, item, decode=True, full=True)
    require(not error, "原件验证失败 " + item["name"] + " " + error)
    return b


def save_blob(patch, record, b):
    path = patch / record["path"]
    require(path.resolve().is_relative_to(patch.resolve()) and not path.exists(), "文件路径冲突")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b)


def referenced(root, patch, client, before, after, media):
    known = {a["url"]: a for a in media.values()}
    hashes = {a["sha1"]: a for a in media.values()}
    prior = {a["url"]: a for a in lines(root / "linked_files.jsonl")}
    refs = defaultdict(list)
    for i in sorted(after):
        for url in set(cq_media_urls(after[i]["content"])):
            refs[url].append(i)
    rows = []
    for url, ids in sorted(refs.items()):
        require(valid_url(url, False), "站内媒体地址异常")
        r = {"url": url, "pageids": ids}
        name = url.rsplit("/", 1)[-1]
        h = format(int(name.split(".")[0], 36), "040x")
        a = known.get(url) or hashes.get(h)
        previous = prior.get(url)
        if a:
            r.update(
                status="upload", file=a["name"], path=a["path"], sha1=a["sha1"], size=a["size"]
            )
        elif (
            previous
            and previous["status"] == "supplement"
            or (
                previous
                and previous["status"] == "unavailable"
                and previous["pageids"] == ids
                and not any(before.get(i) != after[i] for i in ids)
            )
        ):
            r = {**previous, "pageids": ids}
        else:
            try:
                data = client.request(url)
            except Missing as exc:
                r.update(
                    status="unavailable", server_response=str(exc), path=None, sha1=None, size=None
                )
            else:
                require(hashlib.sha1(data).hexdigest() == h, "直链文件哈希不符")
                if name.lower().endswith(".pdf"):
                    w = height = None
                    mime = "application/pdf"
                else:
                    with Image.open(io.BytesIO(data)) as im:
                        im.load()
                        w, height = im.size
                        mime = Image.MIME[im.format]
                r.update(
                    status="supplement",
                    path="linked/" + name,
                    sha1=h,
                    sha256=sha(data),
                    size=len(data),
                    mime=mime,
                    width=w,
                    height=height,
                )
                require(not verify_one(data, r, True, full=True), "无法验证直链媒体")
                save_blob(patch, r, data)
        rows.append(r)
    return rows


def validate_tail(events, pages, files, titles):
    latest = {}
    uploads = {}
    for e in events:
        if e.get("title") not in titles:
            continue
        if e["type"] in ("edit", "new"):
            latest[e["title"]] = e
        if e["type"] == "log":
            kind = e.get("logtype")
            if kind in {"delete", "move", "merge", "import"}:
                latest.pop(e["title"], None)
                uploads.pop(e["title"], None)
            if kind == "upload":
                uploads[e["title"]] = e
    for title, e in latest.items():
        p = pages.get(e.get("pageid"))
        if not p or p["revid"] != e["revid"]:
            raise Busy("近期更改与导出的最新修订号不符，可能正在编辑")
    for title, e in uploads.items():
        h = (e.get("logparams") or {}).get("img_sha1")
        if not h:
            continue
        if len(h) != 40:
            h = format(int(h, 36), "040x")
        if not files.get(title) or files[title]["sha1"] != h:
            raise Busy("上传日志与文件当前版本不符")


def collect(root, patch, client, report, events, state):
    site, pages, files = load_base(root)
    full = report["mode"] == "reconcile"
    if full:
        titles, live, pictures = inventory(client, report, pages, files)
    else:
        titles = touched(events, pages)
    fresh, imgs, header, frags, _missing = fresh_exports(
        client, titles, files, report["through_utc"], full
    )
    if full:
        imgs = {t: pictures[t] for t in titles if t in pictures}
    after, media = combine(pages, files, titles, fresh, imgs)
    if full:
        if {i: info_key(p) for i, p in live.items()} != {i: page_key(p) for i, p in after.items()}:
            raise Busy("清单与最新导出不一致")
        require({t: img_fields(a) for t, a in media.items()} == pictures, "当前原件清单不一致")
    else:
        # The site's totals have a known fixed offset. Its *change* is a useful secondary warning.
        for key, delta in [("pages", len(after) - len(pages)), ("images", len(media) - len(files))]:
            if report["statistics"][key] - site["site_statistics"][key] != delta:
                raise HistoryGap("站点统计变化与实际增量不符，请重新核对全站清单。")
    validate_tail(events, after, media, titles)
    removed = sorted(set(pages) - set(after))
    remove_files = sorted(set(files) - set(media))
    require(
        len(removed) <= max(50, len(pages) // 20)
        and len(remove_files) <= max(50, len(files) // 20),
        "移除项过多，需人工核对",
    )
    confirm_removed(client, removed)
    updates = sorted(i for i in fresh if pages.get(i) != after[i])
    changes = [a for title, a in media.items() if files.get(title) != a]
    existing = {a["sha1"]: a for a in files.values()}
    for a in changes:
        require(valid_url(a["url"], False), "原件地址不受支持")
        b = source_bytes(root, existing, a, client)
        save_blob(patch, a, b)
    refs = referenced(root, patch, client, pages, after, media)
    require(header or not updates, "增量 XML 缺少头部")
    if not header:
        with gzip.open(root / "current.xml.gz", "rt", encoding="utf-8") as f:
            begin = f.read(128 * 1024)
            header = begin[: begin.index("</siteinfo>") + len("</siteinfo>")]
    emit(patch / "pages.jsonl", (after[i] for i in updates))
    emit(patch / "files.jsonl", changes)
    prior_refs = {a["url"]: a for a in lines(root / "linked_files.jsonl")}
    emit(patch / "linked_files.jsonl", (a for a in refs if prior_refs.get(a["url"]) != a))
    (patch / "current.xml.gz").write_bytes(join_xml(header, {i: frags[i] for i in updates}))
    ops = media_ops(files, media)
    changes_ids = set(updates) | set(removed) | set(ops)
    # A final read from the overlapping anchor catches edits made during collection.
    tail = {
        "format": 1,
        "through_utc": report["through_utc"],
        "anchor": report["anchor"],
        "known_empty": not report["anchor"],
    }
    again, later = scan(client, tail, allow_gap=False)
    if later or again["statistics"] != report["statistics"]:
        raise Busy("同步期间站点出现新的编辑或上传")
    report["through_utc"] = again["through_utc"]
    report.update(
        removed_pageids=removed,
        removed_file_titles=remove_files,
        removed_linked_urls=sorted(set(prior_refs) - {r["url"] for r in refs}),
        upsert_pages=len(updates),
        upsert_files=len(changes),
        new_pages=len(set(after) - set(pages)),
        new_files=len(set(media) - set(files)),
        pages_after=len(after),
        files_after=len(media),
    )
    prev = list(lines(root / "changes.jsonl")) if (root / "changes.jsonl").is_file() else []
    daily = merge_log(prev, events, pages, after, ops, report["through_utc"], sorted(changes_ids))
    existing_log = {(r["date"], r["pageid"], r["title"]): r for r in prev}
    emit(
        patch / "changes.jsonl",
        (r for r in daily if r != existing_log.get((r["date"], r["pageid"], r["title"]))),
    )
    log(
        "变更核对完成",
        len(updates),
        "页，",
        len(changes),
        "份原件，移除",
        len(removed),
        "页和",
        len(remove_files),
        "份原件。",
    )
    return report
