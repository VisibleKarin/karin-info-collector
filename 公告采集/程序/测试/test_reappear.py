"""下线后又上线：事件留痕、另存副本、附件签名进指纹。"""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import 采集 as c
import 流程 as f
RULES = f.rules()


class ReappearTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home_patch = patch.object(c, "HOME", self.root)
        self.home_patch.start()
        self.site = {"id": "demo", "name": "测试站", "enabled": True,
                     "list_urls": ["https://example.org/news.htm"], "list_selector": ".items",
                     "title_selector": None, "content_selectors": [".v_news_content"],
                     "title_suffixes": ["-测试站"]}
        c.write_json(self.root / "配置" / "网站配置.json", {"sites": [self.site], "max_pages_per_site": 20, "detail_workers": 1})
        c.write_json(self.root / "配置" / "筛选规则.json", RULES)
        self.conn = c.connect(":memory:")

    def tearDown(self):
        self.conn.close()
        self.home_patch.stop()
        self.temp.cleanup()

    def listing(self, *codes):
        items = "".join(f'<li><a href="/info/1/{code}.htm">公告{code}</a><span>2026-12-01</span></li>' for code in codes)
        return f'<div class="items">{items}</div>'.encode()

    def scan(self, page):
        def fake_get(url, **kwargs):
            return page, {}, url
        with patch.object(c, "get", side_effect=fake_get), contextlib.redirect_stdout(io.StringIO()):
            return c.scan(self.conn, index_only=True)

    def notice(self, code):
        return self.conn.execute("SELECT * FROM notices WHERE url=?", (f"https://example.org/info/1/{code}.htm",)).fetchone()

    def test_offline_then_online_creates_events_and_flags_copy(self):
        self.scan(self.listing("1", "2"))
        first = self.notice("1")
        self.conn.execute("UPDATE notices SET status='archived', archive_dir=? WHERE id=?", (str(self.root / "档案一"), first["id"]))
        self.conn.commit()
        # 第二轮到第四轮：公告1 从列表消失（下线）。
        self.scan(self.listing("2"))
        offline = self.conn.execute("SELECT event FROM notice_events WHERE notice_id=? ORDER BY id", (first["id"],)).fetchall()
        self.assertEqual([r["event"] for r in offline], ["offline"])
        # 第三轮：公告1 又出现（重新上线）。
        third = self.scan(self.listing("1", "2"))
        events = [r["event"] for r in self.conn.execute("SELECT event FROM notice_events WHERE notice_id=? ORDER BY id", (first["id"],))]
        self.assertEqual(events, ["offline", "online"])
        row = self.notice("1")
        self.assertEqual(row["reappear_pending"], 1)
        self.assertEqual(row["reappear_count"], 1)
        self.assertEqual(len(third["scan"]["reactivated"]), 1)
        self.assertTrue(third["scan"]["reactivated"][0]["copy"])
        # 事件表里带了标题，便于回溯。
        detail = self.conn.execute("SELECT detail FROM notice_events WHERE notice_id=? AND event='online'", (first["id"],)).fetchone()[0]
        self.assertIn("公告1", detail)

    def test_reappear_archive_goes_to_separate_folder(self):
        self.scan(self.listing("1"))
        row = self.notice("1")
        self.conn.execute("UPDATE notices SET status='archived', reappear_pending=1, reappear_count=1, archive_dir=? WHERE id=?", (str(self.root / "评奖和项目" / "原档案"), row["id"]))
        self.conn.commit()
        row = self.notice("1")
        original = f.destination(dict(row), self.conn)
        row_plain = dict(row); row_plain["reappear_pending"] = 0
        plain = f.destination(row_plain, self.conn)
        self.assertNotEqual(original, plain)
        self.assertIn("（重新上线", original.name)
        self.assertNotIn("（重新上线", plain.name)
        self.assertEqual(plain.name, "261201 测试站 公告1")

    def test_reappear_group_gets_collected_even_if_archived(self):
        self.scan(self.listing("1"))
        row = self.notice("1")
        self.conn.execute("UPDATE notices SET status='archived', reappear_pending=1, archive_dir=? WHERE id=?", (str(self.root / "原档案"), row["id"]))
        self.conn.commit()
        rows = f.groups(self.conn)
        self.assertEqual(len(rows), 1)
        # 归档组本身不会被重复采集；只有带重新上线标记的才进入候选。
        chosen = [gid for gid, members in rows.items() if f.group_status(members) == "archived" and any(f.flag(r, "reappear_pending") for r in members)]
        self.assertEqual(len(chosen), 1)

    def test_attachment_signature_changes_fingerprint(self):
        page = '<html><title>公告-测试站</title><form><div class="v_news_content">正文</div><a href="/system/_content/download.jsp?id=1">名单.pdf</a></form></html>'
        url = "https://example.org/info/1/1.htm"
        target = "https://example.org/system/_content/download.jsp?id=1"
        with patch.object(c, "attachment_signature", side_effect=[{"url": target, "length": "100", "last_modified": "Mon, 01 Dec 2026 00:00:00 GMT"}]):
            first = c.parse_detail(page.encode(), url, self.site)
        with patch.object(c, "attachment_signature", side_effect=[{"url": target, "length": "200", "last_modified": "Mon, 01 Dec 2026 00:00:00 GMT"}]):
            second = c.parse_detail(page.encode(), url, self.site)
        # 正文一字未改，正文指纹必须保持不变，否则全部历史档案会被误判成“内容更新”。
        self.assertEqual(first["fingerprint"], second["fingerprint"])
        self.assertNotEqual(first["attachment_fingerprint"], second["attachment_fingerprint"])
        # 同样内容、同样头 → 指纹必须稳定，否则每轮都误报“内容更新”。
        with patch.object(c, "attachment_signature", side_effect=[{"url": target, "length": "100", "last_modified": "Mon, 01 Dec 2026 00:00:00 GMT"}]):
            again = c.parse_detail(page.encode(), url, self.site)
        self.assertEqual(first["fingerprint"], again["fingerprint"])
        self.assertEqual(first["attachment_fingerprint"], again["attachment_fingerprint"])
        # 探测失败时沿用上一轮记录，不能因为网络抖动就把公告判成更新。
        with patch.object(c, "attachment_signature", return_value=None):
            fallback = c.parse_detail(page.encode(), url, self.site, previous_signatures=first["attachment_signatures"])
        self.assertEqual(first["attachment_fingerprint"], fallback["attachment_fingerprint"])

    def test_attachment_change_marks_pending_update(self):
        url = "https://example.org/info/1/1.htm"
        key = c.digest(url)[:12]
        self.conn.execute("INSERT INTO notices(id,url,title,published,status,first_seen,last_seen,archived_fingerprint,archived_attachment_fingerprint,archive_dir) VALUES(?,?,?,'2026-12-01','archived',?,?,?,?,?)",
                          (key, url, "公告", c.now(), c.now(), "body-hash", "att-old", str(self.root / "档案")))
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM notices WHERE id=?", (key,)).fetchone()
        # 正文没变、附件基线变了 → 标成待更新。
        c.update_detail(self.conn, row, {"title": "公告", "body_text": "正文", "fingerprint": "body-hash",
                                         "attachment_fingerprint": "att-new", "attachments": [], "links": [], "images": [],
                                         "attachment_signatures": [], "body_dates": [], "body_text_is_placeholder": False})
        self.assertEqual(self.conn.execute("SELECT status FROM notices WHERE id=?", (key,)).fetchone()[0], "pending_update")


if __name__ == "__main__":
    unittest.main()
