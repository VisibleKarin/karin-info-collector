"""AI 配套接口：错误归因、栏目探测、status 快照、网络不可用时的快速失败。"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from 运行支持 import temporary_work, _clean_stale_temp

import 采集 as c
import 流程 as f
import 台账 as L
import 自动结果 as R
import 状态 as S

RULES = json.loads((Path(__file__).resolve().parents[1].parent / '配置' / '筛选规则.json').read_text(encoding='utf-8-sig'))


LIST_HTML = '''<html><head><title>通知公告-测试站</title></head><body>
<ul class="news-list">
  <li><a href="/info/1/101.htm">关于奖学金公示的通知</a><span>2026-12-01</span></li>
  <li><a href="/info/1/102.htm">2026年评优结果公示</a><span>2026-11-30</span></li>
  <li><a href="/info/1/103.htm">采购设备公告</a><span>2026-11-28</span></li>
</ul>
<div class="pages"><a href="/news/2.htm">下一页</a></div>
</body></html>'''.encode()


class ErrorTests(unittest.TestCase):
    def test_http_codes_have_hints(self):
        message = c.explain_error(HTTPError('https://x.test/a', 403, 'Forbidden', {}, None))
        self.assertIn('403', message)
        self.assertIn('登录', message)

    def test_timeout_and_dns(self):
        self.assertIn('超时', c.explain_error(URLError(TimeoutError('timed out'))))
        import socket
        self.assertIn('解析失败', c.explain_error(URLError(socket.gaierror(-2, 'Name or service not known'))))

    def test_parse_errors_pass_through(self):
        text = '栏目结构不匹配，缺少 .sub_list'
        self.assertEqual(c.explain_error(ValueError(text)), text)


class ProbeTests(unittest.TestCase):
    def test_probe_finds_selector_and_pagination(self):
        def fake_get(url, **kwargs):
            return LIST_HTML, {}, url
        with patch.object(c, 'get', side_effect=fake_get):
            data = c.probe_page('https://example.edu.cn/news.htm')
        selectors = [item['selector'] for item in data['containers']]
        self.assertIn('ul.news-list', selectors)
        self.assertEqual(data['article_links'], 3)
        self.assertEqual(data['samples'][0]['url'], 'https://example.edu.cn/info/1/101.htm')
        self.assertTrue(any('news/2.htm' in link for link in data['pagination']))
        self.assertIn('2026-12-01', ''.join(data['dates']))


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / '公告采集'
        self.home.mkdir()
        self.patch = patch.object(c, 'HOME', self.home)
        self.patch.start()
        site = {'id': 'demo', 'name': '测试站', 'enabled': True, 'list_urls': ['https://example.org/news.htm'],
                'list_selector': '.items', 'content_selectors': ['.v_news_content']}
        c.write_json(self.home / '配置' / '网站配置.json', {'sites': [site], 'max_pages_per_site': 20, 'detail_workers': 1})
        c.write_json(self.home / '配置' / '筛选规则.json', RULES)
        self.conn = c.connect(':memory:')
        f.init(self.conn)
        L.ensure_schema(self.conn)
        self.conn.execute("INSERT INTO notices(id,url,title,published,status,first_seen,last_seen,group_id,category)"
                          " VALUES('a'*12,'https://example.org/info/1/1.htm','测试公示','2026-12-01','archived','x','x','a'*12,'评奖和项目')")
        self.conn.execute("INSERT INTO locations(notice_id,site_id,page_url,position,active) VALUES('a'*12,'demo','https://example.org/news.htm',1,1)")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.patch.stop()
        self.temp.cleanup()

    def test_status_snapshot_is_stable(self):
        data = S.build(self.conn, f, 'test-version')
        self.assertEqual(data['groups']['total'], 1)
        self.assertEqual(data['groups']['archived'], 1)
        self.assertEqual(data['sites'][0]['id'], 'demo')
        self.assertIn('pending_delete', data)
        rendered = S.render(data)
        self.assertIn('测试站', rendered)
        json.dumps(data, ensure_ascii=False)   # 必须可序列化给 AI

    def test_status_works_before_ledger_schema(self):
        """全新数据库没有 archive_missing/pending_delete 列时，status 也不能崩。"""
        conn = c.connect(':memory:')
        try:
            f.init(conn)
            data = S.build(conn, f, 'fresh')
            self.assertEqual(data['missing_archive'], 0)
            self.assertEqual(data['groups']['total'], 0)
            self.assertEqual(data['groups'].get('dead'), 0)
        finally:
            conn.close()

    def test_refresh_report_reloads_ledger_state(self):
        """单独执行 ledger 后再 report，行数不能继续沿用旧快照。"""
        c.save_state(self.conn, 'latest_result', {
            'selected_sites': [{'id': 'demo', 'name': '测试站'}],
            'scan': {'complete': True}, 'ledger': {'refresh': {'rows': 0}}})
        c.save_state(self.conn, 'last_ledger', {'refresh': {'rows': 1, 'written': True}})
        with patch.object(R, 'render_report', side_effect=lambda conn, result, workflow: result):
            result = R.refresh_report(self.conn, f)
        self.assertEqual(result['ledger']['refresh']['rows'], 1)


class DeadLinkTests(unittest.TestCase):
    """正文页连续 404/410：计次、标失效、报告单列、restore 清零。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name) / '公告采集'
        self.home.mkdir()
        self.patch = patch.object(c, 'HOME', self.home)
        self.patch.start()
        site = {'id': 'demo', 'name': '测试站', 'enabled': True, 'list_urls': ['https://example.org/news.htm'],
                'list_selector': '.items', 'content_selectors': ['.v_news_content']}
        c.write_json(self.home / '配置' / '网站配置.json', {'sites': [site], 'max_pages_per_site': 20, 'detail_workers': 1})
        c.write_json(self.home / '配置' / '筛选规则.json', RULES)
        self.conn = c.connect(':memory:')
        f.init(self.conn)
        L.ensure_schema(self.conn)
        self.conn.execute("INSERT INTO notices(id,url,title,published,status,first_seen,last_seen,group_id,category,error_count)"
                          " VALUES(?,?,?,?,?,?,?,?,?,?)",
                          ('b' * 12, 'https://example.org/info/1/dead.htm', '已删除的公示', '2026-12-01',
                           'pending', 'x', 'x', 'b' * 12, '招生和升学', 0))
        self.conn.execute("INSERT INTO locations(notice_id,site_id,page_url,position,active) VALUES(?,?,?,?,?)",
                          ('b' * 12, 'demo', 'https://example.org/news.htm', 1, 1))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.patch.stop()
        self.temp.cleanup()

    def error(self, code=404, error_class=HTTPError):
        if error_class is HTTPError:
            return HTTPError('https://example.org/info/1/dead.htm', code, 'Not Found', {}, None)
        return error_class('timed out')

    def fail_rounds(self, rounds):
        result = None
        for _ in range(rounds):
            row = dict(self.conn.execute("SELECT * FROM notices WHERE id=?", ('b' * 12,)).fetchone())
            result = c.record_detail_error(self.conn, row, self.error())
        return result

    def test_retry_state_only_counts_404_and_410(self):
        self.assertEqual(c.retry_state(self.error(404), 0), (1, False))
        self.assertEqual(c.retry_state(self.error(410), 2), (3, True))
        self.assertEqual(c.retry_state(self.error(500), 2), (0, False))
        self.assertEqual(c.retry_state(self.error(error_class=TimeoutError), 2), (0, False))

    def test_three_rounds_mark_dead_and_restore_resets(self):
        self.assertFalse(self.fail_rounds(2)['dead'])
        row = self.conn.execute("SELECT * FROM notices WHERE id=?", ('b' * 12,)).fetchone()
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(row['error_count'], 2)
        self.assertTrue(self.fail_rounds(1)['dead'])
        row = self.conn.execute("SELECT * FROM notices WHERE id=?", ('b' * 12,)).fetchone()
        self.assertEqual(row['status'], 'dead')
        self.assertEqual(row['error_count'], c.DEAD_AFTER_ROUNDS)
        self.assertIn('已标记失效', row['detail_error'])
        self.assertEqual(f.group_status([row]), 'dead')
        self.assertEqual(S.build(self.conn, f, 'x')['groups']['dead'], 1)
        c.decide(self.conn, 'restore', [row])
        row = self.conn.execute("SELECT * FROM notices WHERE id=?", ('b' * 12,)).fetchone()
        self.assertEqual(row['status'], 'pending')
        self.assertEqual(row['error_count'], 0)
        self.assertIsNone(row['detail_error'])

    def test_report_lists_dead_without_failing_run(self):
        self.fail_rounds(c.DEAD_AFTER_ROUNDS)
        result = R.write_result(self.conn, {'b' * 12: {'fingerprint': None}},
                                {'run_id': 'r1', 'scan': {'complete': True, 'sites': [], 'detail_errors': []}},
                                [], '', f)
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['dead_count'], 1)
        self.assertEqual(result['pending_count'], 0)
        report = (self.home / '最新运行结果.md').read_text(encoding='utf-8')
        self.assertIn('已失效', report)
        self.assertIn('已删除的公示', report)
        self.assertIn('restore', report)


class TempCleanupTests(unittest.TestCase):
    def test_only_stale_temp_dirs_are_removed(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / '公告采集'
            home.mkdir()
            with patch.object(c, 'HOME', home):
                base = c.data_path()
                old = base / '临时_old'
                old.mkdir()
                (old / 'page.html').write_text('x', encoding='utf-8')
                os.utime(old, (0, 0))
                fresh = base / '临时_new'
                fresh.mkdir()
                _clean_stale_temp(base)
                self.assertFalse(old.exists())
                self.assertTrue(fresh.exists())


class NetworkDownTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / '公告采集'
        self.home.mkdir()
        self.patch = patch.object(c, 'HOME', self.home)
        self.patch.start()
        site = {'id': 'demo', 'name': '测试站', 'enabled': True, 'list_urls': ['https://example.org/news.htm'],
                'list_selector': '.items', 'content_selectors': ['.v_news_content']}
        c.write_json(self.home / '配置' / '网站配置.json', {'sites': [site], 'max_pages_per_site': 20, 'detail_workers': 1})
        c.write_json(self.home / '配置' / '筛选规则.json', RULES)

    def tearDown(self):
        self.patch.stop()
        self.temp.cleanup()

    def test_all_unreachable_skips_scan_and_returns_2(self):
        stream = io.StringIO()
        with patch.object(c, 'reachable', return_value=[{'id': 'demo', 'name': '测试站', 'url': 'https://example.org/news.htm',
                                                          'ok': False, 'error': '域名解析失败（DNS 或网络不可用）'}]), \
             patch.object(c, 'scan', side_effect=AssertionError('网络不通时不应逐页扫描')), \
             patch('运行支持.discover_runtime', return_value={}), \
             patch.object(sys, 'argv', ['流程.py', 'run', '--all']), \
             redirect_stdout(stream), temporary_work(c):
            code = f.main()
        self.assertEqual(code, 2)
        report = (self.home / '最新运行结果.md').read_text(encoding='utf-8')
        self.assertIn('网络不可用', report)
        self.assertIn('域名解析失败', report)
        with closing(c.connect()) as db:
            self.assertIn('网络不可用', json.loads(db.execute("SELECT value FROM app_state WHERE key='latest_result'").fetchone()[0])['fatal_error'])


if __name__ == '__main__':
    unittest.main()
