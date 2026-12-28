"""Create the same data formats as the first current-only download."""

from __future__ import annotations

import base64
import gzip
import hashlib
import re
import sqlite3
import unicodedata
from collections import Counter
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import mwparserfromhell as mw
from lxml import etree
from PIL import Image

from common import (
    API,
    BASE,
    HERE,
    digest,
    dump,
    emit,
    local,
    log,
    pack,
    require,
    sha,
)


def encode_name(title):
    return quote(title.replace(" ", "_"), safe="/:")


def extension(a):
    return {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/gif": ".gif",
        "application/pdf": ".pdf",
        "image/webp": ".webp",
        "image/bmp": ".bmp",
    }[a["mime"]]


def safe_filename(name):
    trans = str.maketrans(dict(zip('<>:"/\\|?*', "＜＞：＂／＼｜？＊")))
    return "".join(c if ord(c) >= 32 else "_" for c in name.translate(trans)).strip().rstrip(". ")


def filemap(images, bytitle):
    seen = set()
    out = []
    for x in images:
        a = x.copy()
        p = bytitle.get(a["title"])
        if not p:
            p = bytitle.get(a["title"].replace("_", " "))
        pid = p["pageid"] if p else None
        suffix = extension(a)
        original = safe_filename(a["name"])
        if not original.lower().endswith(suffix):
            original = Path(original).stem + suffix
        fid = (
            str(pid)
            if pid is not None
            else "f" + hashlib.sha256(a["title"].encode("utf-8")).hexdigest()[:12]
        )
        rel = "media/" + a["sha1"][:2] + "/" + fid + "-" + original
        key = unicodedata.normalize("NFC", rel).casefold()
        if key in seen or len(rel) > 182 or ".." in PurePosixPath(rel).parts:
            raise ValueError(rel)
        seen.add(key)
        a["path"] = rel
        a["pageid"] = pid
        a["page_url"] = BASE + encode_name(a["title"])
        out.append(a)
    return out


def extract(p):
    if p["model"] != "wikitext" or not p["content"]:
        return [], []
    w = mw.parse(p["content"])
    if str(w) != p["content"]:
        raise ValueError("source parser roundtrip failed: " + p["title"])
    calls = []
    for item in w.filter_templates():
        args = [[str(a.name).strip(), str(a.value), int(a.showkey)] for a in item.params]
        calls.append([str(item.name).strip(), args])
    links = [
        [str(item.title).strip(), str(item.text) if item.text is not None else None]
        for item in w.filter_wikilinks()
    ]
    return calls, links


def tables(db):
    db.executescript("""
      pragma journal_mode=MEMORY;
      pragma synchronous=OFF;
      pragma temp_store=memory;
      pragma foreign_keys=ON;
      create table metadata(key text primary key, value_json text not null);
      create table namespaces(id integer primary key,name text, page_count integer);
      create table pages(
        pageid integer primary key, ns integer not null references namespaces(id),title text unique not null,
        revid integer not null unique,timestamp text not null,sha1 text not null,size integer not null,
        model text not null,format text not null,redirect integer not null,redirect_target text,
        url text not null,source_url text not null,content text not null);
      create table files(
        name text primary key,title text not null unique,pageid integer unique references pages(pageid),
        mime text not null,mediatype text, size integer not null,width integer,height integer,
        sha1 text not null,timestamp text not null,url text not null,path text unique not null);
      create table templates(
        pageid integer not null references pages(pageid),call_no integer not null,name text not null,
        primary key(pageid,call_no)) without rowid;
      create table parameters(
        pageid integer not null,call_no integer not null,position integer not null, name text not null,
        value text not null, named integer not null, primary key(pageid,call_no,position),
        foreign key(pageid,call_no) references templates(pageid,call_no)) without rowid;
      create table links(
        pageid integer not null references pages(pageid),position integer not null,
        target text not null, label text, target_pageid integer references pages(pageid),
        primary key(pageid,position)) without rowid;
    """)


def indexes(db):
    db.executescript("""
      create index pages_namespace on pages(ns,redirect);
      create index pages_modified on pages(timestamp);
      create index files_hash on files(sha1);
      create index templates_lookup on templates(name);
      create index parameters_key on parameters(name);
      create index links_incoming on links(target_pageid);
      create view file_pages as
        select p.pageid,p.title,p.revid,p.redirect,p.redirect_target,
          case when a.path is not null then 'direct' when b.path is not null then 'redirect'
               when p.size=0 then 'empty_page' else 'description_only' end as status,
          coalesce(a.pageid,b.pageid) as file_pageid,
          coalesce(a.name,b.name) as file_name,
          coalesce(a.path,b.path) as path, coalesce(a.sha1,b.sha1) as sha1,
          coalesce(a.url,b.url) as url
        from pages p left join files a on a.pageid=p.pageid
        left join files b on p.redirect=1 and p.redirect_target=b.title
        where p.ns=6;
      create view template_fields as select p.pageid,p.title,t.call_no,t.name as template,a.position,a.name as field,a.value,a.named
        from pages p join templates t using (pageid) join parameters a using (pageid,call_no);
      create virtual table page_search using fts5(title,content, content='pages',content_rowid='pageid',tokenize='trigram',detail='full');
      insert into page_search(page_search) values('rebuild');
      insert into page_search(page_search) values('optimize');
      insert into page_search(page_search,rank) values('integrity-check',1);
    """)


def prefix_map(meta):
    names = {int(n): v for n, v in meta["namespaces"].items()}
    mapping = {}
    for k in ["namespaces", "canonical_namespaces"]:
        for ns, name in meta[k].items():
            if name and int(ns) >= 0:
                mapping[name.replace("_", " ").casefold()] = names[int(ns)]
    for row in meta["namespacealiases"]:
        if row["id"] in names:
            mapping[row["alias"].replace("_", " ").casefold()] = names[row["id"]]
    if 6 in names:
        for n in ("media", "媒体文件", "媒体"):
            mapping[n] = names[6]
    return mapping


def resolve(raw, bytitle, prefixes, source):
    title = " ".join(raw.split("#", 1)[0].lstrip(":").replace("_", " ").split())
    if not title:
        return source["pageid"] if raw.strip().startswith("#") else None
    found = bytitle.get(title)
    if found:
        return found
    if title.startswith("/"):
        return bytitle.get(source["title"] + title)
    prefix = ""
    if ":" in title:
        left, right = title.split(":", 1)
        k = left.strip().casefold()
        if k in prefixes:
            prefix = prefixes[k] + ":"
            title = right.strip()
    if not title:
        return None
    return bytitle.get(prefix + title) or bytitle.get(prefix + title[0].upper() + title[1:])


def pack_view_data(obj):
    return base64.b64encode(
        gzip.compress(pack(obj).encode("utf-8"), compresslevel=7, mtime=0)
    ).decode("ascii")


def render(dir, meta, media, slim):
    view = (HERE / "view.html").read_text(encoding="utf-8")
    bits = pack_view_data(slim)
    merged = (
        view.replace("%%SCENE%%", (HERE / "scene.svg").read_text(encoding="utf-8"))
        .replace("%%LOCAL%%", "true" if media else "false")
        .replace("%%META%%", pack(meta).replace("<", "\\u003c"))
        .replace("%%DATA%%", bits)
    )
    require("%%DATA%%" not in merged, "未填入页面数据")
    (dir / "index.html").write_text(merged, encoding="utf-8", newline="\n")


def getxml(d):
    doc = d.get("query", {}).get("export", d.get("export", ""))
    if isinstance(doc, dict):
        doc = doc.get("*", "")
    if not doc or "<mediawiki" not in doc:
        raise ValueError("No XML available: " + str(list(d.get("query", {}))))
    return doc


def parse_export(doc, lookup):
    require("<!DOCTYPE" not in doc and "<!ENTITY" not in doc, "不支持带 DTD 的 XML")
    root = etree.fromstring(
        doc.encode("utf-8"),
        parser=etree.XMLParser(load_dtd=False, resolve_entities=False, no_network=True),
    )
    items = []
    for p in root.findall("{*}page"):
        pageid = int(p.findtext("{*}id"))
        meta = lookup[pageid]
        revs = p.findall("{*}revision")
        if len(revs) != 1:
            raise ValueError(f"unexpected {len(revs)} revisions in {pageid}")
        rev = revs[0]
        rid = int(rev.findtext("{*}id"))
        title = p.findtext("{*}title")
        ns = int(p.findtext("{*}ns"))
        if (
            rid != meta["lastrevid"]
            or title.replace("_", " ") != meta["title"].replace("_", " ")
            or ns != meta["ns"]
        ):
            raise ValueError(
                "metadata mismatch: "
                + str((pageid, rid, title, ns, meta["lastrevid"], meta["title"]))
            )
        tx = rev.find("{*}text")
        if tx is None or "deleted" in tx.attrib:
            raise ValueError("not public: " + str(pageid))
        content = tx.text or ""
        b = content.encode("utf-8")
        sha = hashlib.sha1(b).hexdigest()
        expsha = rev.findtext("{*}sha1") or tx.attrib.get("sha1")
        if expsha and not re.fullmatch(r"[a-f0-9]{40}", expsha):
            expsha = format(int(expsha, 36), "040x")
        size = int(tx.attrib.get("bytes", meta["length"]))
        if not expsha or sha != expsha or len(b) != size or size != meta["length"]:
            raise ValueError("integrity error " + str((pageid, len(b), size, expsha, sha)))
        red = p.find("{*}redirect")
        r = {
            "pageid": pageid,
            "ns": ns,
            "title": meta["title"],
            "revid": rid,
            "timestamp": rev.findtext("{*}timestamp"),
            "sha1": sha,
            "size": size,
            "redirect": bool(meta.get("redirect")),
            "model": rev.findtext("{*}model") or meta.get("contentmodel"),
            "format": rev.findtext("{*}format", "text/plain"),
            "content": content,
        }
        if r["redirect"]:
            m = re.match(r"^\s*#[^[]*\[\[([^|\]]+)", content, re.IGNORECASE)
            r["redirect_target"] = (
                red.attrib["title"] if red is not None else m.group(1).strip() if m else None
            )
        items.append(r)
    if len(items) != len(lookup):
        raise ValueError(f"export count {len(items)} differs from info {len(lookup)}")
    return items


def verify_one(bytes_, meta, decode=False, orientations=None, full=False):
    signatures = {
        "image/png": (b"\x89PNG\r\n\x1a\n",),
        "image/jpeg": (b"\xff\xd8\xff",),
        "image/gif": (b"GIF87a", b"GIF89a"),
        "application/pdf": (b"%PDF-",),
        "image/webp": (b"RIFF",),
        "image/bmp": (b"BM",),
    }
    if len(bytes_) != meta["size"] or hashlib.sha1(bytes_).hexdigest() != meta["sha1"]:
        return "size/hash"
    if not bytes_.startswith(signatures[meta["mime"]]):
        return "header " + bytes_[:10].hex()
    if decode and meta["mime"] != "application/pdf":
        import io

        try:
            with Image.open(io.BytesIO(bytes_)) as im:
                expected = (meta["width"], meta["height"])
                if im.size != expected:
                    orientation = im.getexif().get(274) if im.format == "JPEG" else None
                    if orientation in {5, 6, 7, 8} and im.size[::-1] == expected:
                        if orientations is not None:
                            orientations.append(
                                {
                                    "name": meta["name"],
                                    "orientation": orientation,
                                    "encoded_size": list(im.size),
                                    "display_size": list(expected),
                                }
                            )
                    else:
                        return "dimension " + str((im.size, expected, orientation))
                im.verify()
            if full:
                with Image.open(io.BytesIO(bytes_)) as im:
                    for k in range(getattr(im, "n_frames", 1)):
                        if k:
                            im.seek(k)
                        im.load()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            return "preview check: " + str(exc)[:120]
    return ""


class OfficialSchemas(etree.Resolver):
    def resolve(self, url, public_id, context):
        if url == "http://www.w3.org/2001/xml.xsd":
            return self.resolve_filename(str(HERE / "xml.xsd"), context)
        return None


def build_catalog(dest, src, files, meta, linked):
    # Rebuild all derived tables: no stale aliases, FTS tokens or abandoned SQLite pages.
    filedb = dest / "cqwiki.sqlite3"
    if filedb.exists():
        raise FileExistsError(filedb)
    db = sqlite3.connect(filedb)
    tables(db)
    bytitle = {p["title"]: p["pageid"] for p in src}
    prefixes = prefix_map(meta)
    byfile = {a["pageid"]: a for a in files if a["pageid"] is not None}
    db.executemany(
        "insert into namespaces values(?,?,?)",
        [
            (int(n), name or "主名字空间", meta["namespace_counts"].get(int(n), 0))
            for n, name in meta["namespaces"].items()
            if int(n) >= 0
        ],
    )
    emit(dest / "pages.jsonl", src)
    emit(dest / "files.jsonl", files)
    for table, rows in [("pages", src), ("files", files)]:
        keys = [c[1] for c in db.execute("pragma table_info(" + table + ")")]
        db.executemany(
            "insert into " + table + " values (" + ",".join(["?"] * len(keys)) + ")",
            [[row.get(key) for key in keys] for row in rows],
        )
    db.commit()
    log("indexed pages and uploads", len(src), len(files))
    slim = []
    totals = Counter()
    with (dest / "templates.jsonl").open("w", encoding="utf-8", newline="\n") as data:
        for p in src:
            pid = p["pageid"]
            calls, links = extract(p)
            for i, (name, args) in enumerate(calls, 1):
                db.execute("insert into templates values (?,?,?)", (pid, i, name))
                db.executemany(
                    "insert into parameters values (?,?,?,?,?,?)",
                    [(pid, i, j, k, v, showkey) for j, (k, v, showkey) in enumerate(args, 1)],
                )
                totals["template_calls"] += 1
                totals["template_parameters"] += len(args)
                data.write(
                    pack(
                        {
                            "pageid": pid,
                            "title": p["title"],
                            "call_no": i,
                            "name": name,
                            "parameters": [
                                {"name": k, "value": v, "named": bool(showkey)}
                                for k, v, showkey in args
                            ],
                        }
                    )
                    + "\n"
                )
            targets = []
            for j, (title, label) in enumerate(links, 1):
                target = resolve(title, bytitle, prefixes, p)
                db.execute("insert into links values(?,?,?,?,?)", (pid, j, title, label, target))
                totals["wikilinks"] += 1
                if target:
                    totals["wikilinks_resolved"] += 1
                    if target != pid and target not in targets:
                        targets.append(target)
            mt = byfile.get(pid)
            if calls:
                totals["pages_with_calls"] += 1
            slim.append(
                [
                    pid,
                    p["ns"],
                    p["title"],
                    p["revid"],
                    p["timestamp"],
                    p["model"],
                    p["redirect_target"]
                    if p.get("redirect_target")
                    else (1 if p.get("redirect") else ""),
                    p["content"],
                    p["size"],
                    [
                        mt["path"],
                        mt["url"],
                        mt["size"],
                        mt["width"],
                        mt["height"],
                        mt["mime"],
                        mt["name"],
                    ]
                    if mt
                    else None,
                    calls,
                    targets,
                ]
            )
    meta.update(dict(totals))

    meta["has_media_files"] = True
    meta["parser"] = "mwparserfromhell " + mw.__version__
    meta["scope"] = "每个公开页面只保留当前修订，每个原件只保留当前上传版本。"
    meta["check"] = "以近期更改和最新导出核对变更。源码与当前原件均核对大小和 SHA-1。"
    rows = linked
    db.executescript("""
        create table media_references(
            pageid integer not null references pages(pageid),
            url text not null, status text not null, path text, sha1 text, size integer,
            primary key(pageid,url)) without rowid;
        create index media_references_url on media_references(url);
    """)
    with (dest / "linked_files.jsonl").open("w", encoding="utf-8", newline="\n") as w:
        for r in rows:
            w.write(pack(r) + "\n")
            for pid in r["pageids"]:
                db.execute(
                    "insert into media_references values(?,?,?,?,?,?)",
                    (pid, r["url"], r["status"], r["path"], r["sha1"], r["size"]),
                )
    counts = Counter(r["status"] for r in rows)
    meta["direct_cq_media_urls"] = {"unique": len(rows), **dict(counts)}

    db.executemany("insert into metadata values(?,?)", [(k, pack(v)) for k, v in meta.items()])
    db.commit()
    log("structured template data", dict(totals))
    indexes(db)
    db.commit()
    # Reclaim the free pages left by FTS5 before publishing the database to Git.
    db.execute("VACUUM")
    require(db.execute("pragma integrity_check").fetchone() == ("ok",), "SQLite integrity check")
    require(db.execute("pragma foreign_key_check").fetchall() == [], "SQLite foreign keys")
    db.close()

    dump(dest / "site.json", meta)
    render(dest, meta, True, slim)


def enrich(p):
    p["url"] = BASE + encode_name(p["title"])
    p["source_url"] = (
        API
        + "?action=query&format=json&formatversion=2&prop=revisions&rvslots=main&rvprop=ids%7Ctimestamp%7Ccontent&pageids="
        + str(p["pageid"])
    )
    return p


def update_meta(previous, src, files, report):
    meta = previous.copy()
    meta["verified_from_utc"] = report["from_utc"]
    meta["verified_at_utc"] = report["through_utc"]
    meta["verified_at_china"] = local(report["through_utc"])
    meta["site_statistics"] = report["statistics"]
    meta["sync_mode"] = report["mode"]
    for k in ("namespaces", "namespacealiases", "canonical_namespaces", "generator"):
        if k in report:
            meta[k] = report[k]
    media_title = {a["title"] for a in files}
    meta.update(
        pages=len(src),
        uploaded_files=len(files),
        unique_file_sha1=len({a["sha1"] for a in files}),
        media_bytes=sum(a["size"] for a in files),
        namespace_counts=dict(Counter(p["ns"] for p in src)),
        models=dict(Counter(p["model"] for p in src)),
        mime_counts=dict(Counter(x["mime"] for x in files)),
        source_bytes=sum(p["size"] for p in src),
        empty_sources=sum(p["size"] == 0 for p in src),
        file_pages_without_upload=sum(
            1 for p in src if p["ns"] == 6 and p["title"] not in media_title
        ),
        uploads_without_page=sum(a["pageid"] is None for a in files),
        main_redirects=sum(bool(p["redirect"]) and p["ns"] == 0 for p in src),
        redirects=sum(bool(p["redirect"]) for p in src),
    )
    return meta


def parts(xml):
    require("<!ENTITY" not in xml and "<!DOCTYPE" not in xml, "XML 包含 DTD")
    end = xml.index("</siteinfo>") + len("</siteinfo>")
    head = xml[:end]
    chunks = {}
    for frag in re.findall(r"<page(?:\s[^>]*)?>.*?</page\s*>", xml[end:], re.DOTALL):
        m = re.search(r"<id>([0-9]+)</id>", frag)
        require(m is not None, "缺少 pageid")
        pid = int(m[1])
        require(pid not in chunks, "导出包含重复页面")
        chunks[pid] = frag
    return head, chunks


def join_xml(head, chunks):
    return gzip.compress(
        (
            head + "\n" + "\n".join("  " + chunks[i] for i in sorted(chunks)) + "\n</mediawiki>\n"
        ).encode("utf-8"),
        compresslevel=7,
        mtime=0,
    )


def verify_xml(path, src):
    raw = path.read_bytes()
    xml = gzip.decompress(raw)
    require(b"<!ENTITY" not in xml and b"<!DOCTYPE" not in xml, "XML 包含 DTD")
    parser = etree.XMLParser(
        load_dtd=False, no_network=True, resolve_entities=False, huge_tree=False
    )
    parser.resolvers.add(OfficialSchemas())
    schema = etree.XMLSchema(etree.parse(str(HERE / "export-0.11.xsd"), parser=parser))
    root = etree.fromstring(xml, parser=parser)
    schema.assertValid(root)
    nodes = root.findall("{*}page")
    require(len(nodes) == len(src), "XML 与页面数不符")
    for n, p in zip(nodes, src, strict=True):
        rv = n.findall("{*}revision")
        require(len(rv) == 1, "XML 出现多个修订")
        r = rv[0]
        tx = r.find("{*}text")
        require(tx is not None and "deleted" not in tx.attrib, "非公开页面")
        expected = r.findtext("{*}sha1") or tx.attrib.get("sha1")
        if expected and len(expected) != 40:
            expected = format(int(expected, 36), "040x")
        require(
            (
                n.findtext("{*}title"),
                int(n.findtext("{*}id")),
                int(n.findtext("{*}ns")),
                int(r.findtext("{*}id")),
                r.findtext("{*}timestamp"),
                tx.text or "",
                expected,
            )
            == (
                p["title"],
                p["pageid"],
                p["ns"],
                p["revid"],
                p["timestamp"],
                p["content"],
                p["sha1"],
            ),
            "XML 不匹配 " + str(p["pageid"]),
        )
    return {
        "schema": "https://www.mediawiki.org/xml/export-0.11.xsd",
        "schema_sha256": digest(HERE / "export-0.11.xsd"),
        "valid": True,
        "xml_gzip_sha256": sha(raw),
        "validation_messages": 0,
        "page_count": len(nodes),
        "single_revision_pages": len(nodes),
    }


def merge_xml(root, dest, patch, src, removed, updated):
    head, old = parts(gzip.decompress((root / "current.xml.gz").read_bytes()).decode("utf-8"))
    head2, repl = parts(gzip.decompress((patch / "current.xml.gz").read_bytes()).decode("utf-8"))
    require(set(repl) == set(updated), "增量 XML 与 JSONL 涉及的页面不同")
    for pid in removed:
        old.pop(pid)
    old.update(repl)
    require(set(old) == {p["pageid"] for p in src}, "XML 更新不完整")
    (dest / "current.xml.gz").write_bytes(join_xml(head2 or head, old))
    return verify_xml(dest / "current.xml.gz", src)
