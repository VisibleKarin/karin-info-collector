"""网站选择必须约束整条流程；所有采集与输入均使用隔离数据。"""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import 采集 as c
import 流程 as f
import 自动结果 as output
from 运行支持 import temporary_work
from test_standalone import png

RULES=f.rules()


class SiteSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.home=self.root/'公告采集';self.home.mkdir()
        self.home_patch=patch.object(c,'HOME',self.home);self.home_patch.start()
        self.sites=[{'id':key,'name':name,'enabled':True,'list_urls':[f'https://{host}/news.htm'],
                     'list_selector':'.items','title_selector':None,'content_selectors':['.v_news_content'],'title_suffixes':[]}
                    for key,name,host in [('xszx','学生中心','selected.example.org'),('yqgdxy','仪器学院','unselected.example.org')]]
        self.disabled=dict(self.sites[0],id='disabled',name='停用网站',enabled=False)
        c.write_json(c.config_path('网站配置.json'),{'sites':[*self.sites,self.disabled],'max_pages_per_site':20,'detail_workers':1})
        c.write_json(c.config_path('筛选规则.json'),RULES)

    def tearDown(self):
        self.home_patch.stop();self.temp.cleanup()

    def test_parse_multiple_numbers_ids_chinese_comma_and_default(self):
        self.assertEqual(f.parse_sites('',self.sites),['xszx','yqgdxy'])
        self.assertEqual(f.parse_sites('2，1,2',self.sites),['xszx','yqgdxy'])
        self.assertEqual(f.parse_sites('yqgdxy',self.sites),['yqgdxy'])

    def test_invalid_selection_never_silently_expands_scope(self):
        for value in ['0','3','-1','1,typo','disabled',',,,']:
            with self.subTest(value=value),self.assertRaises(ValueError):f.parse_sites(value,self.sites)

    def test_interactive_invalid_retries_and_menu_hides_disabled_site(self):
        stream=io.StringIO()
        with patch.object(sys.stdin,'isatty',return_value=True),patch('builtins.input',side_effect=['3','1，2']) as ask,redirect_stdout(stream):
            chosen=f.choose_sites()
        self.assertEqual(chosen,['xszx','yqgdxy']);self.assertEqual(ask.call_count,2)
        self.assertIn('1. 学生中心官网',stream.getvalue());self.assertIn('2. 仪器学院官网',stream.getvalue())
        self.assertNotIn('停用网站',stream.getvalue());self.assertIn('不是可选网站',stream.getvalue())

    def test_enter_or_eof_defaults_to_all(self):
        for effect in [[''],EOFError()]:
            with self.subTest(effect=effect),patch.object(sys.stdin,'isatty',return_value=True),patch('builtins.input',side_effect=effect),redirect_stdout(io.StringIO()):
                self.assertEqual(f.choose_sites(),['xszx','yqgdxy'])

    def test_noninteractive_input_never_blocks(self):
        with patch.object(sys.stdin,'isatty',return_value=False),patch('builtins.input') as ask,redirect_stdout(io.StringIO()):
            self.assertEqual(f.choose_sites(),['xszx','yqgdxy'])
        ask.assert_not_called()

    def test_explicit_cli_scope_and_all_do_not_prompt_and_restore_scope(self):
        for flags,expected in [(['--sites','2'],['yqgdxy']),(['--all'],['xszx','yqgdxy'])]:
            with self.subTest(flags=flags),patch.object(sys,'argv',['流程.py','run',*flags]),patch('builtins.input') as ask,patch.object(f,'execute',side_effect=lambda args:c.enabled_ids()),redirect_stdout(io.StringIO()):
                self.assertEqual(f.main(),expected)
            ask.assert_not_called();self.assertIsNone(c._selected_site_ids)

    def test_no_enabled_sites_and_bad_cli_start_no_work(self):
        with patch.object(sys,'argv',['流程.py','run','--sites','3']),patch.object(f,'execute') as execute,redirect_stdout(io.StringIO()),patch('sys.stderr',new=io.StringIO()):
            self.assertEqual(f.main(),1)
        execute.assert_not_called()
        c.write_json(c.config_path('网站配置.json'),{'sites':[self.disabled]})
        with self.assertRaises(ValueError):f.choose_sites(all_sites=True)

    def test_exception_restores_scope(self):
        with self.assertRaises(RuntimeError):
            with c.site_scope(['xszx']):
                self.assertEqual(c.enabled_ids(),['xszx']);raise RuntimeError('模拟失败')
        self.assertIsNone(c._selected_site_ids)

    def test_selected_full_pipeline_skips_other_pending_and_ignored_notices(self):
        # 未选择的网站原来就有待补采项目，不能被这次运行顺带处理。
        with closing(c.connect()) as db:
            f.init(db)
            for number,status in enumerate(['selected','ignored'],1):
                key=str(number)*12;url=f'https://unselected.example.org/info/1/{number}.htm'
                detail=c.parse_detail(f'<title>未选择公示{number}</title><div class="v_news_content">未选择正文</div>'.encode(),url,self.sites[1])
                db.execute('INSERT INTO notices(id,url,title,published,status,first_seen,last_seen,details_json,fingerprint) VALUES(?,?,?,?,?,?,?,?,?)',
                           (key,url,f'未选择公示{number}','2026-12-01',status,c.now(),c.now(),json.dumps(detail),detail['fingerprint']))
                db.execute('INSERT INTO locations(notice_id,site_id,page_url,position,active) VALUES(?,?,?,?,1)',(key,'yqgdxy',self.sites[1]['list_urls'][0],number))
            db.commit();f.regroup(db)
            import 台账 as ledger
            ledger.ensure_schema(db)          # 固定列结构，避免后续补列影响快照
            before=[tuple(row) for row in db.execute('SELECT * FROM notices ORDER BY id')]
            locations=[tuple(row) for row in db.execute('SELECT * FROM locations ORDER BY notice_id')]
        url='https://selected.example.org/info/1/100.htm'
        listing='<div class="items"><li><a href="/info/1/100.htm">普通事项通知</a><span>2026-12-02</span></li></div><div class="p_pages"><a href="news/1.htm">下一页</a></div>'.encode()
        last=listing.partition(b'<div class="p_pages">')[0]
        detail='<title>普通事项通知</title><div class="v_news_content">需要完整保存的正文<a href="/file.txt">附件.txt</a></div>'.encode()
        mapping={'https://selected.example.org/news.htm':listing,'https://selected.example.org/news/1.htm':last,url:detail,'https://selected.example.org/file.txt':b'attachment'}
        visited=[]
        def get(url,**kwargs):
            visited.append(url);return mapping[url],{},url
        def screenshot(jobs):
            for job in jobs:
                self.assertEqual(job['url'],url);Path(job['path']).write_bytes(png())
            return [{'id':job['id'],'path':job['path'],'full_page':True} for job in jobs]
        stream=io.StringIO()
        with patch.object(sys,'argv',['流程.py','run','--sites','1']),patch.object(c,'get',side_effect=get),patch.object(c,'reachable',return_value=[{'id':'xszx','name':'学生中心','url':'https://selected.example.org/news.htm','ok':True,'status':200}]),patch.object(c,'screenshot',side_effect=screenshot),patch('运行支持.discover_runtime',return_value={}),redirect_stdout(stream),temporary_work(c):
            code=f.main()
            with closing(c.connect()) as db:diagnostic=c.load_state(db,'latest_result')
            self.assertEqual(code,0,stream.getvalue()+'\n'+json.dumps(diagnostic,ensure_ascii=False))
        self.assertTrue(visited);self.assertTrue(all('selected.example.org'==c.urlsplit(url).netloc for url in visited))
        self.assertIn('https://selected.example.org/news/1.htm',visited)
        self.assertIsNone(c._selected_site_ids)
        with closing(c.connect()) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM notices WHERE id IN (?,?) ORDER BY id",('1'*12,'2'*12))],before)
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM locations WHERE site_id='yqgdxy' ORDER BY notice_id")],locations)
            result=c.load_state(db,'latest_result')
            self.assertEqual(result['pending_count'],0);self.assertEqual(len(result['collected']),1)
            self.assertEqual([site['id'] for site in result['selected_sites']],['xszx'])
            self.assertEqual([site['id'] for site in result['site_inventory']],['xszx'])
            self.assertEqual(result['scan']['sites'][0]['pages'],2)
            with temporary_work(c):output.refresh_report(db,f)
            self.assertEqual(c.load_state(db,'latest_result')['pending_count'],0)
        report=(self.home/'最新运行结果.md').read_text(encoding='utf-8')
        self.assertIn('本次未检查：仪器学院官网',report);self.assertNotIn('未选择公示',report)
        for phrase in ['先备份','正在保存第1/1组','正在下载附件','后台打开网页截图','最后核对截图','报告已更新']:
            self.assertIn(phrase,stream.getvalue())
        self.assertEqual({path.name for path in (self.home/'数据').iterdir()},{'状态.sqlite3','上次运行备份.zip'})


if __name__=='__main__':unittest.main()
