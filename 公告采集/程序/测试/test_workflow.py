"""Use a temporary database; never change the user's real choices."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import 采集 as c
import 流程 as f
RULES = f.rules()


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home_patch = patch.object(c, "HOME", self.root)
        self.home_patch.start()
        self.site = {"id":"demo", "name":"测试站", "enabled":True,
                     "list_urls":["https://example.org/news.htm"], "list_selector":".items",
                     "title_selector":None, "content_selectors":[".v_news_content"],
                     "title_suffixes":["-测试站"]}
        c.write_json(self.root / "配置" / "网站配置.json", {"sites":[self.site], "max_pages_per_site":20, "detail_workers":1})
        c.write_json(self.root/"配置"/"筛选规则.json", RULES)
        self.conn = c.connect(":memory:")

    def tearDown(self):
        self.conn.close()
        self.home_patch.stop()
        self.temp.cleanup()

    def add(self, url="https://example.org/info/1/1.htm", status="pending"):
        key = c.digest(url)[:12]
        self.conn.execute("INSERT INTO notices(id,url,title,published,status,first_seen,last_seen) VALUES(?,?,?,'2026-11-17',?,?,?)", (key,url,"公告",status,c.now(),c.now()))
        self.conn.execute("INSERT INTO locations(notice_id,site_id,page_url,position,active) VALUES(?,'demo','https://example.org/news.htm',1,1)", (key,))
        self.conn.commit()
        return self.conn.execute("SELECT * FROM notices WHERE id=?",(key,)).fetchone()

    def detail(self, content="内容", counter="1"):
        return f'<html><title>公告-测试站</title><form><div class="v_news_content">{content}</div><a href="/system/_content/download.jsp?id=1">文件.pdf</a><span>已下载{counter}次</span></form></html>'.encode()

    def test_unordered_and_paginated_scan_and_ignore_persistence(self):
        first = b'<div class="items"><li><a href="/info/1/1.htm">old pinned</a><span>2025-01-01</span></li></div><span class="p_pages"><a href="news/1.htm">next</a></span>'
        second = b'<div class="items"><li><a href="/info/1/2.htm">new behind</a><span>2026-11-17</span></li><li><a href="/info/1/3.htm">tie</a><span>2026-11-17</span></li></div>'
        mapping = {"https://example.org/news.htm":first,"https://example.org/news/1.htm":second}
        calls = []
        def fake_get(url, **kwargs):
            calls.append(url)
            return mapping[url], {}, url
        with patch.object(c,"get",side_effect=fake_get), contextlib.redirect_stdout(io.StringIO()):
            report = c.scan(self.conn,index_only=True)
        self.assertEqual(report["pending_count"],3)
        self.assertEqual(len(report["latest"][0]["items"]),2)
        self.assertIn("https://example.org/news/1.htm",calls)
        ignored = self.conn.execute("SELECT * FROM notices WHERE url LIKE '%/2.htm'").fetchone()
        c.decide(self.conn,"ignore",[ignored])
        self.assertNotIn(ignored["id"],[r["id"] for r in c.visible_rows(self.conn)])
        self.assertNotIn(ignored["id"],[r["id"] for r in c.latest_items(self.conn)[0]["items"]])
        c.update_detail(self.conn,self.conn.execute("SELECT * FROM notices WHERE id=?",(ignored["id"],)).fetchone(),c.parse_detail(self.detail("changed"),ignored["url"],self.site))
        self.assertEqual(self.conn.execute("SELECT status FROM notices WHERE id=?",(ignored["id"],)).fetchone()[0],"ignored")
        mapping["https://example.org/news/1.htm"] = second.replace(b'</div>', b'<li><a href="/info/1/4.htm">late insertion with old date</a><span>2020-01-01</span></li></div>')
        with patch.object(c,"get",side_effect=fake_get), contextlib.redirect_stdout(io.StringIO()):
            rerun = c.scan(self.conn,index_only=True)
        self.assertEqual(rerun["scan"]["sites"][0]["new"],1)
        self.assertNotIn(ignored["id"],[r["id"] for r in c.visible_rows(self.conn)])
        self.assertIn(c.digest('https://example.org/info/1/4.htm')[:12],[r["id"] for r in c.visible_rows(self.conn)])
        with self.assertRaises(ValueError):
            c.decide(self.conn,"select",[self.conn.execute("SELECT * FROM notices WHERE id=?",(ignored["id"],)).fetchone()])
        c.decide(self.conn,"restore",[ignored])
        self.assertIn(ignored["id"],[r["id"] for r in c.visible_rows(self.conn)])

    def test_attachment_cloud_plaintext_and_outside_navigation(self):
        raw = self.detail('<a href="https://bhpan.buaa.edu.cn/link/abc">申请材料</a> https://pan.baidu.com/s/abc <a href="https://example.org/help">说明</a>')
        data = c.parse_detail(raw,"https://example.org/info/1/1.htm",self.site)
        self.assertEqual(len(data["attachments"]),1)
        self.assertEqual(sum(x["kind"]=="cloud" for x in data["links"]),2)
        self.assertEqual(sum(x["kind"]=="link" for x in data["links"]),1)
        self.assertEqual(data["title"],"公告")

    def test_download_counter_does_not_trigger_update(self):
        a = c.parse_detail(self.detail(counter="1"),"https://example.org/a",self.site)
        b = c.parse_detail(self.detail(counter="22"),"https://example.org/a",self.site)
        self.assertEqual(a["fingerprint"],b["fingerprint"])

    def test_changed_selected_notice_requires_review(self):
        row = self.add()
        c.update_detail(self.conn,row,c.parse_detail(self.detail(),row["url"],self.site))
        row = self.conn.execute("SELECT * FROM notices").fetchone()
        c.decide(self.conn,"select",[row])
        row = self.conn.execute("SELECT * FROM notices").fetchone()
        c.update_detail(self.conn,row,c.parse_detail(self.detail("changed"),row["url"],self.site))
        self.assertEqual(self.conn.execute("SELECT status FROM notices").fetchone()[0],"pending")

    def test_disabled_site_hidden_without_deleting_history(self):
        self.add()
        self.site["enabled"] = False
        c.write_json(self.root/"配置"/"网站配置.json",{"sites":[self.site]})
        self.assertEqual(c.visible_rows(self.conn),[])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM notices").fetchone()[0],1)

    def test_withdrawn_membership_not_latest(self):
        row = self.add()
        self.conn.execute("UPDATE locations SET active=0")
        self.assertEqual(c.latest_items(self.conn)[0]["items"],[])

    def test_cloud_never_requested(self):
        with self.assertRaises(ValueError), patch.object(c,"build_opener") as opener:
            c.get("https://bhpan.buaa.edu.cn/link/abc")
        opener.assert_not_called()

    def test_cloud_redirect_never_followed(self):
        from urllib.request import Request
        with self.assertRaises(ValueError):
            c.ArchiveRedirectHandler().redirect_request(Request("https://example.org/file.pdf"),None,302,"",{},"https://pan.baidu.com/s/abc")

    def test_false_attachment_html_is_not_saved(self):
        link={"kind":"attachment","text":"file.pdf","url":"https://example.org/file.pdf"}
        with patch.object(c,"get",return_value=(b'<html>login</html>',{"Content-Type":"text/html"},link["url"])), self.assertRaises(ValueError):
            c.download_attachment(link,"https://example.org",self.root)
        self.assertFalse((self.root/"file.pdf").exists())

    def test_unread_not_allowed_for_collection(self):
        row = self.add()
        with self.assertRaises(ValueError):
            c.decide(self.conn,"select",[row])
        with self.assertRaises(ValueError):
            c.collect(self.conn,[row])


if __name__ == "__main__":
    unittest.main()
