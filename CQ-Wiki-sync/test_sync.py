"""Offline tests, including retention gaps, same-second inserts, moves and rollback."""

import hashlib
import json
import os
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import assemble
import catalog
import changes
import remote
import storage
import sync
from common import digest, pack

T = "2026-12-23T16:00:00Z"
E = "2026-12-23T16:01:00Z"


def event(i, t=T, title="测试"):
    return {
        "type": "edit",
        "rcid": i,
        "pageid": 123,
        "ns": 0,
        "timestamp": t,
        "title": title,
        "revid": i,
    }


def item(i, text="", title="测试"):
    return {
        "pageid": 123,
        "ns": 0,
        "title": title,
        "revid": i,
        "timestamp": T,
        "model": "wikitext",
        "content": text,
        "size": len(text.encode()),
        "sha1": hashlib.sha1(text.encode()).hexdigest(),
        "redirect": False,
    }


def batch(records, next_=False):
    d = {
        "curtimestamp": E,
        "query": {"recentchanges": records, "statistics": {"pages": 2, "articles": 1, "images": 1}},
    }
    if next_:
        d["continue"] = {"rccontinue": "next", "continue": "-||"}
    else:
        d["batchcomplete"] = True
    return d


class Client:
    def __init__(self, *responses):
        self.values = iter(responses)
        self.calls = []

    def query(self, **args):
        self.calls.append(args)
        return next(self.values)


class MarkerTests(unittest.TestCase):
    def setUp(self):
        self.state = {"format": 1, "through_utc": T, "anchor": remote.stamp(event(10))}

    def test_inclusive_overlap(self):
        c = Client(batch([event(10), event(11)], True), batch([event(11), event(12, E)]))
        report, rows = remote.scan(c, self.state)
        self.assertEqual([e["rcid"] for e in rows], [11, 12])
        self.assertEqual(c.calls[1]["rccontinue"], "next")
        self.assertEqual(report["anchor"], remote.stamp(event(12, E)))

    def test_same_second_replay(self):
        self.assertEqual(remote.scan(Client(batch([event(9), event(10)])), self.state)[1], [])

    def test_scheduled_run_preserves_snapshot_across_idle_days(self):
        response = batch([event(10)])
        response["curtimestamp"] = "2026-12-26T10:00:00Z"
        site = {"site_statistics": {"pages": 2, "images": 1}}
        args = sync.parse(["--skip-unchanged"])
        with (
            patch.object(sync, "current_state", return_value=self.state),
            patch.object(sync, "verify_base"),
            patch.object(sync, "read", return_value=site),
        ):
            self.assertFalse(sync.attempt(Path(), args, Client(response)))
            # An unexplained change in site totals still requires reconciliation.
            response["query"]["statistics"]["images"] += 1
            with self.assertRaises(remote.HistoryGap):
                sync.attempt(Path(), args, Client(response))

    def test_missing_anchor(self):
        with self.assertRaises(remote.HistoryGap):
            remote.scan(Client(batch([event(12)])), self.state)

    def test_empty_history_does_not_mean_no_change(self):
        with self.assertRaises(remote.HistoryGap):
            remote.scan(Client(batch([])), {"through_utc": T})

    def test_repeat_cursor(self):
        with self.assertRaises(ValueError):
            remote.scan(Client(batch([event(10)], True), batch([event(10)], True)), self.state)

    def test_move(self):
        move = {
            "logtype": "move",
            "type": "log",
            "title": "旧标题",
            "logparams": {"target_title": "新标题"},
            "pageid": 123,
        }
        self.assertEqual(
            remote.touched([move], {123: item(2, title="旧标题")}), {"旧标题", "新标题"}
        )
        new, _media = remote.combine(
            {123: item(2, title="旧标题")},
            {},
            {"旧标题", "新标题"},
            {123: item(3, title="新标题")},
            {},
        )
        self.assertEqual(len(new), 1)
        self.assertEqual(new[123]["title"], "新标题")
        move["logparams"] = {}
        with self.assertRaises(remote.HistoryGap):
            remote.touched([move], {})

    def test_unconfirmed_delete_stops(self):
        remote.confirm_removed(
            Client({"query": {"pages": [{"pageid": 123, "missing": True}]}}), [123]
        )
        with self.assertRaises(ValueError):
            remote.confirm_removed(Client({"query": {"pages": [{"pageid": 123}]}}), [123])

    def test_reupload_without_page_edit(self):
        a = {
            "title": "文件:A.png",
            "name": "A.png",
            "pageid": 123,
            "sha1": "a" * 40,
            "path": "media/aa/123-A.png",
            "size": 45,
            "mime": "image/png",
        }
        b = {**a, "sha1": "b" * 40, "path": "media/bb/123-A.png"}
        ops = remote.media_ops({a["title"]: a}, {b["title"]: b})
        self.assertEqual(ops[123]["op"], "replace")
        self.assertEqual(ops[123]["sha1"], b["sha1"])
        self.assertEqual(remote.media_ops({a["title"]: a}, {})[123]["op"], "remove")

    def test_edit_while_fetching(self):
        with self.assertRaises(remote.Busy):
            remote.validate_tail([event(1)], {123: item(2)}, {}, {"测试"})

    def test_partial_response(self):
        c = Client({"query": {"pages": []}})
        with self.assertRaises(ValueError):
            remote.fresh_exports(c, {"测试"}, {}, T)


class DailyTests(unittest.TestCase):
    def test_beijing_boundaries(self):
        events = [event(1, "2026-12-23T15:59:59Z"), event(2), event(3, E)]
        before = item(0, "{{勇士测评|竞技评分=8}}")
        after = item(3, "{{勇士测评|竞技评分=6}}")
        rows = changes.merge_log([], events, {123: before}, {123: after}, {}, E)
        self.assertEqual([r["date"] for r in rows], ["2026-12-23", "2026-12-24"])
        self.assertEqual([r["events"] for r in rows], [1, 2])
        self.assertEqual(rows[0]["scope"], "activity")
        self.assertEqual(rows[1]["scores"]["竞技评分"], ["8", "6"])
        self.assertEqual(rows[1]["scope"], "interval")
        self.assertNotIn("{{", pack(rows))

    def test_multiple_runs_one_day(self):
        p = item(1, "{{测评|竞技评分=7}}")
        q = item(2, "{{测评|竞技评分=8}}")
        r = item(3, "{{测评|竞技评分=9}}")
        entries = changes.merge_log([], [event(2)], {123: p}, {123: q}, {}, E)
        rows = changes.merge_log(entries, [event(3, E)], {123: q}, {123: r}, {}, E)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["scores"]["竞技评分"], ["7", "9"])
        self.assertEqual(rows[0]["events"], 2)
        self.assertEqual(rows[0]["last_revid"], 3)
        self.assertEqual(rows[0]["actions"], {"edit": 2})

    def test_delete_log_no_pid(self):
        delete = dict(event(5), pageid=0, type="log", logtype="delete", logaction="delete")
        row = changes.merge_log([], [delete], {123: item(1)}, {}, {}, E)[0]
        self.assertEqual(row["pageid"], 123)
        self.assertIsNone(row["last_revid"])
        self.assertIn("移除", row["summary"])

    def test_new_page_then_removed(self):
        self.assertEqual(assemble.merge({123: item(1)}, {}, [123]), {})
        with self.assertRaises(ValueError):
            assemble.merge({123: item(1)}, {123: item(2)}, [123])

    def test_xml_reject_duplicate(self):
        with self.assertRaises(ValueError):
            catalog.parts("<siteinfo></siteinfo>" + "<page><id>1</id></page>" * 2)

    def test_no_source_history(self):
        p = item(3, "任意源码")
        a = changes.merge_log([], [event(3)], {}, {123: p}, {}, E)
        self.assertNotIn(p["content"], pack(a))
        self.assertEqual(a[0]["last_revid"], 3)


class CommitTests(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name) / "Current"
        self.stage = Path(sandbox.name) / "built"
        self.before = self.fixtures(
            self.root, {"site.json": b"old", "pages.jsonl": b"a", "media/dd/12-original.png": b"p"}
        )
        self.after = self.fixtures(
            self.stage, {"site.json": b"new", "pages.jsonl": b"b", "media/ab/33-next.png": b"q"}
        )
        (self.root / "personal.txt").write_bytes(b"notes")

    def fixtures(self, folder, items):
        for k, b in items.items():
            dest = folder / k
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b)
        checks = {k: digest(folder / k) for k in items}
        storage.write_sums(folder, checks)
        return checks

    def test_busy_rollback(self):
        def fail_at_site(a, b):
            if Path(a) == self.stage / "site.json":
                raise PermissionError("test")
            os.replace(a, b)

        with self.assertRaises(PermissionError):
            storage.install(self.root, self.stage, self.before, self.after, replace=fail_at_site)
        self.assertEqual(storage.parse_sums(self.root), self.before)
        self.assertTrue(all(digest(self.root / n) == h for n, h in self.before.items()))
        self.assertFalse((self.root / "media/ab/33-next.png").exists())
        self.assertEqual((self.root / "personal.txt").read_bytes(), b"notes")

    def test_removes_only_managed_paths(self):
        storage.install(self.root, self.stage, self.before, self.after)
        self.assertFalse((self.root / "media/dd/12-original.png").exists())
        self.assertEqual((self.root / "personal.txt").read_bytes(), b"notes")
        self.assertEqual(storage.parse_sums(self.root), self.after)

    def test_preserve_changed_file(self):
        (self.root / "pages.jsonl").write_bytes(b"user changes")
        with self.assertRaises(ValueError):
            storage.install(self.root, self.stage, self.before, self.after)
        self.assertEqual((self.root / "pages.jsonl").read_bytes(), b"user changes")

    def test_recovery_journal(self):
        folder = self.root.parent / ".Current.rollback-test"
        folder.mkdir()
        (self.root / "site.json").replace(folder / "site.json")
        (self.stage / "site.json").replace(self.root / "site.json")
        before = {**self.before, storage.SUMS: digest(self.root / storage.SUMS)}
        after = {**self.after, storage.SUMS: digest(self.stage / storage.SUMS)}
        keys = set(before) | set(after)
        (folder / "plan.json").write_text(
            json.dumps(
                {
                    "before": {k: before.get(k) for k in keys},
                    "after": {k: after.get(k) for k in keys},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            storage.check_recovery(self.root, False)
        with patch.object(storage, "verify_base") as verify:
            storage.check_recovery(self.root, True)
            verify.assert_called_once()
        self.assertEqual((self.root / "site.json").read_bytes(), b"old")
        self.assertFalse(folder.exists())

    def test_bad_path_rejected(self):
        zpath = self.stage / "bad.zip"
        with zipfile.ZipFile(zpath, "w") as z:
            for k in storage.PATCH | {storage.SUMS, "../bad.txt"}:
                z.writestr(k, b"")
        with self.assertRaises(ValueError):
            storage.apply_archive(zpath, self.stage / "tmp")
        self.assertFalse((self.stage / "bad.txt").exists())


class ReconcileTests(unittest.TestCase):
    def test_compare_only_changed_pages(self):
        data1 = {
            "query": {
                "pages": [{"pageid": 123, "title": "测试", "ns": 0, "lastrevid": 3, "length": 0}]
            },
            "curtimestamp": T,
            "batchcomplete": True,
        }
        info = {"namespaces": {"0": "", "1": "讨论"}}
        empty = {"curtimestamp": E, "batchcomplete": True}
        media = {"curtimestamp": E, "query": {"allimages": []}, "batchcomplete": True}
        c = Client(data1, empty, media)
        titles, by_id, _ = remote.inventory(c, info, {123: item(2)}, {})
        self.assertEqual(titles, {"测试"})
        self.assertEqual(by_id[123]["lastrevid"], 3)
        c = Client(data1, empty, media)
        self.assertEqual(remote.inventory(c, info, {123: item(3)}, {})[0], set())

    def test_expired_marker_reconcile(self):
        stale = {"format": 1, "through_utc": T, "anchor": remote.stamp(event(10))}
        result = batch([event(12, E)])
        result["query"].update(
            namespaces={"0": {"name": "", "canonical": ""}},
            general={"generator": "Example"},
            namespacealiases=[],
        )
        report, events = remote.scan(Client(result), stale, allow_gap=True)
        self.assertTrue(report["gap"])
        self.assertEqual(len(events), 1)
        self.assertEqual(report["mode"], "reconcile")

    def test_empty_tail_after_reconciliation(self):
        st = {"format": 1, "through_utc": T, "anchor": None, "known_empty": True}
        _, events = remote.scan(Client(batch([])), st)
        self.assertEqual(events, [])

    def test_prose_sections(self):
        a = item(1, "=技能=\n历史文字\n=装备=\n不变")
        b = item(2, "=技能=\n新的说明\n=装备=\n不变\n==玩法==\n新")
        r = changes.merge_log([], [event(2)], {123: a}, {123: b}, {}, E)[0]
        self.assertEqual(r["sections"], {"added": ["玩法"], "changed": ["技能"]})
        self.assertIn("调整小节「技能」", r["summary"])
        self.assertNotIn("历史文字", pack(r))

    def test_tampered_patch(self):
        with TemporaryDirectory() as temp:
            base = Path(temp)
            src = base / "patch"
            src.mkdir()
            for name in storage.PATCH:
                (src / name).write_bytes(b"{}")
            storage.write_patch(src, {"format": "cq-current-delta/1"})
            (src / "pages.jsonl").write_bytes(b"bad data")
            zpath = base / "bad.zip"
            with zipfile.ZipFile(zpath, "w") as z:
                for p in src.iterdir():
                    z.write(p, p.name)
            with self.assertRaisesRegex(ValueError, "校验失败"):
                storage.apply_archive(zpath, base / "dest")


if __name__ == "__main__":
    unittest.main()
