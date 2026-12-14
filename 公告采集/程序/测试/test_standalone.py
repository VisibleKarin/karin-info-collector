"""独立运行的边界测试；所有变更均使用临时目录和数据库。"""
import contextlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import 采集 as c
import 流程 as f
import 自动结果 as output
from 运行支持 import backup, discover_runtime, run_lock, temporary_work

RULES = f.rules()
JIAOWU = next(s for s in c.config()['sites'] if s['id'] == 'jiaowu')


def png():
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 100, 100, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress((b'\x00' + b'\xff' * 300) * 100)) + chunk(b'IEND', b'')


class StandaloneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name); self.home = self.root / '公告采集'; self.home.mkdir()
        self.override = patch.object(c, 'HOME', self.home); self.override.start()
        c.write_json(self.home / '配置' / '网站配置.json', {'sites':[JIAOWU], 'max_pages_per_site':20, 'detail_workers':1})
        c.write_json(self.home / '配置' / '筛选规则.json', RULES)
        self.conn = c.connect(':memory:'); f.init(self.conn)

    def tearDown(self):
        self.conn.close(); self.override.stop(); self.temp.cleanup()

    def add(self, key='aaaaaaaaaaaa', title='教改项目立项公示', status='pending', folder=None, error=None):
        detail = {'body_text':'正文', 'attachments':[], 'links':[], 'images':[]}
        self.conn.execute('INSERT INTO notices(id,url,title,published,status,first_seen,last_seen,details_json,fingerprint,group_id,archive_dir,detail_error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                          (key,'https://jiaowu.buaa.edu.cn/info/1017/'+key+'.htm',title,'2026-12-01',status,c.now(),c.now(),json.dumps(detail),'fingerprint',key,str(folder) if folder else None,error))
        self.conn.execute('INSERT INTO locations(notice_id,site_id,page_url,position,active) VALUES(?,?,?,?,1)', (key,'jiaowu',JIAOWU['list_urls'][1],1)); self.conn.commit(); f.regroup(self.conn)

    def test_jiaowu_both_columns_and_pagination_scope(self):
        for root in JIAOWU['list_urls']:
            stem = root.rsplit('/',1)[1].removesuffix('.htm')
            html = f'<div class="listNr"><div class="n_bt"><ul><li><a href="../info/1016/9265.htm"><h5>通知完整标题</h5><i>2026.12.01</i></a></li></ul></div></div><div class="p_pages"><a href="{stem}/4.htm">下页</a><a href="{stem}/1.htm">尾页</a><a href="other/1.htm">其它栏目</a></div>'
            items, pages = c.parse_listing(html.encode(), root, JIAOWU)
            self.assertEqual(items[0]['title'], '通知完整标题'); self.assertEqual(items[0]['published'], '2026-12-01')
            self.assertEqual(len(pages), 2); self.assertFalse(any('other/' in p for p in pages))

    def test_precise_teaching_awards_and_uncertain_exam(self):
        for title in ['关于公布教学名师奖评选结果的通知','2026年物理竞赛报名通知','优秀本科生毕业设计（论文）评选结果','优秀生产实习（社会课堂）队及指导教师评选结果']:
            self.assertEqual(f.classify(title)[:2], ('评奖和项目','collect'))
        self.assertEqual(f.classify('研究生公共课期末考试安排')[:2], ('其它','collect'))

    def test_pdf_only_vsb_notice_is_downloadable(self):
        raw = b'''<html><title>PDF notice</title><form><div class="v_news_content"><script>var vsb_pdf_image_data=["/__local/page1.jpg"];showVsbpdfIframe("/__local/result.pdf","100%","600");</script></div></form></html>'''
        detail = c.parse_detail(raw, 'https://jiaowu.buaa.edu.cn/info/1017/9199.htm', JIAOWU)
        self.assertEqual(detail['attachments'][0]['url'], 'https://jiaowu.buaa.edu.cn/__local/result.pdf')
        self.assertEqual(len(detail['images']), 1); self.assertTrue(detail['body_text_is_placeholder'])

    def test_plain_url_stops_before_chinese_parenthesis(self):
        raw = '<title>通知</title><div class="v_news_content">系统 http://shgjlm.buaa.edu.cn（账号：学号）</div>'.encode()
        detail = c.parse_detail(raw, 'https://jiaowu.buaa.edu.cn/info/1016/1.htm', JIAOWU)
        self.assertEqual(detail['links'][0]['url'], 'http://shgjlm.buaa.edu.cn')

    def test_different_pdf_only_bodies_are_not_assumed_equal(self):
        self.add(); self.add(key='bbbbbbbbbbbb')
        for key, fingerprint in [('aaaaaaaaaaaa','pdf1'),('bbbbbbbbbbbb','pdf2')]:
            detail={'body_text':'同样的归档说明','body_text_is_placeholder':True,'fingerprint':fingerprint,'attachments':[],'links':[],'images':[]}
            self.conn.execute('UPDATE notices SET details_json=?,fingerprint=? WHERE id=?',(json.dumps(detail),fingerprint,key))
        self.conn.commit();f.regroup(self.conn)
        self.assertEqual(len(f.groups(self.conn)),2)

    def test_backup_preserves_database_and_checkmarks(self):
        self.add(); (self.home/'最新待选清单.md').write_text('- [x] aaaaaaaaaaaa', encoding='utf-8')
        dest = Path(backup(self.home, self.conn, 'demo'))
        import sqlite3
        with zipfile.ZipFile(dest) as archive:
            self.assertIsNone(archive.testzip())
            snapshot = self.root/'备份状态.sqlite3'; snapshot.write_bytes(archive.read('数据/状态.sqlite3'))
            self.assertIn('[x]', archive.read('最新待选清单.md').decode('utf-8'))
        with contextlib.closing(sqlite3.connect(snapshot)) as copy:
            self.assertEqual(copy.execute('SELECT COUNT(*) FROM notices').fetchone()[0],1)
        self.assertEqual(dest,Path(backup(self.home,self.conn,'next')))
        self.assertEqual(len(list((self.home/'数据').glob('*.zip'))),1)

    def test_parallel_process_lock(self):
        with run_lock(self.home):
            with self.assertRaises(RuntimeError):
                with run_lock(self.home): pass
        with run_lock(self.home): pass

    def test_stale_runtime_paths_repaired_without_chat(self):
        c.write_json(self.home/'配置'/'运行环境.json', {'node':'C:/missing-node.exe', 'playwright':'C:/missing-playwright', 'browser_executable':'C:/missing-browser.exe'})
        # 模拟软件更新后的安装目录，避免测试依赖本机软件及 WindowsApps 可见性。
        programs = self.root/'programs'
        dependencies = programs/'WindowsApps'/'OpenAI.CodexPrimaryRuntime.test'/'dependencies'
        node = dependencies/'node'/'bin'/'node.exe'
        playwright = dependencies/'node'/'node_modules'/'playwright'
        browser = programs/'Google'/'Chrome'/'Application'/'chrome.exe'
        for file in [node, playwright/'package.json', browser]:
            file.parent.mkdir(parents=True, exist_ok=True); file.write_text('', encoding='utf-8')
        from subprocess import CompletedProcess
        with patch.dict('os.environ', {'ProgramFiles':str(programs), 'ProgramFiles(x86)':str(programs), 'LOCALAPPDATA':str(programs)}), \
                patch('运行支持.shutil.which', return_value=None), \
                patch('运行支持.subprocess.run', return_value=CompletedProcess([],0,b'ok',b'')) as probe:
            runtime = discover_runtime(self.home)
        probe.assert_called_once()
        self.assertEqual(probe.call_args.args[0][0], str(node))
        self.assertEqual(runtime['playwright'], str(playwright))
        self.assertEqual(json.loads((self.home/'配置'/'运行环境.json').read_text(encoding='utf-8')), runtime)
        self.assertEqual(runtime['python'], sys.executable)
        self.assertTrue(Path(runtime['node']).is_file())
        self.assertTrue((Path(runtime['playwright'])/'package.json').is_file())
        self.assertTrue(Path(runtime['browser_executable']).is_file())

    def test_png_corruption_detected(self):
        raw = png(); self.assertEqual(output.png_size(raw), {'width':100,'height':100})
        with self.assertRaises(ValueError): output.png_size(raw[:-8])
        with self.assertRaises(ValueError): output.png_size(raw[:45] + b'x' + raw[46:])

    def test_verification_failure_reopens_group_and_nonzero_exit(self):
        folder = self.root/'评奖和项目'/'261201 教务部官网 示例'; folder.mkdir(parents=True)
        (folder/'网页全页截图.png').write_bytes(png())
        c.write_json(folder/'采集记录.json', {'complete':True,'files':[{'filename':'丢失.pdf','sha256':'wrong'}],'downloads':[]})
        self.add(status='archived', folder=folder)
        result = output.write_result(self.conn, {}, {'run_id':'verify','scan':{'complete':True,'sites':[],'detail_errors':[]}}, [{'id':'aaaaaaaaaaaa','complete':True,'directory':str(folder)}], 'backup', f)
        self.assertEqual(result['exit_code'], 2); self.assertFalse(result['complete'])
        self.assertEqual(self.conn.execute('SELECT status FROM notices').fetchone()[0], 'selected')
        self.assertTrue((self.home/'最新运行结果.md').exists())

    def test_network_failure_is_not_reported_as_no_attachment(self):
        self.add(error='访问超时')
        output.write_result(self.conn, {}, {'run_id':'failure','scan':{'complete':False,'sites':[],'detail_errors':[{'error':'访问超时'}]}}, [], 'backup', f)
        text = (self.home/'最新运行结果.md').read_text(encoding='utf-8')
        self.assertIn('附件情况待核实', text)
        self.assertNotIn('直接附件0份', text)

    def test_ignored_and_unknown_separate_from_failures(self):
        self.add(title='普通课务通知')
        self.add(key='bbbbbbbbbbbb', title='采购通知', status='ignored')
        result = output.write_result(self.conn, {}, {'run_id':'decisions','scan':{'complete':True,'sites':[],'detail_errors':[]}}, [], 'backup', f)
        self.assertEqual(len(result['classification_pending']),0)
        self.assertEqual(result['new'][0]['category'],'其它')
        self.assertEqual(result['new'][0]['action'],'collect')
        self.assertEqual(result['new_ignored_count'],1); self.assertEqual(len(result['new']),1)

    def test_same_state_second_report_has_no_new_notices(self):
        self.add(); before={r['id']:dict(r) for r in self.conn.execute('SELECT * FROM notices')}
        result = output.write_result(self.conn, before, {'run_id':'repeat','scan':{'complete':True,'sites':[],'detail_errors':[]}}, [], 'backup', f)
        self.assertEqual(result['new'], []); self.assertEqual(result['updated'], [])


    def test_temporary_files_cleaned_after_failure(self):
        with self.assertRaises(RuntimeError):
            with temporary_work(c):
                c.cache_path('网页.html').write_text('临时内容',encoding='utf-8')
                raise RuntimeError('模拟中断')
        self.assertIsNone(c._cache_root)
        self.assertEqual(list((self.home/'数据').iterdir()),[])

    def test_default_other_and_repeated_full_run_leave_one_report(self):
        self.run_full_flow_twice(False)

    def test_full_run_failure_also_cleans_intermediate_files(self):
        self.run_full_flow_twice(True)

    def run_full_flow_twice(self, screenshot_fails):
        url='https://jiaowu.buaa.edu.cn/info/1017/123.htm'
        listing='<div class="listNr"><div class="n_bt"><li><a href="/info/1017/123.htm"><h5>普通课务通知</h5><i>2026.12.01</i></a></li></div></div>'.encode()
        detail='<title>普通课务通知</title><div class="v_news_content">完整课务正文<a href="/files/附件.txt">附件.txt</a><a href="https://bhpan.buaa.edu.cn/link/test">云盘</a></div>'.encode()
        mapping={**{root:listing for root in JIAOWU['list_urls']},url:detail,'https://jiaowu.buaa.edu.cn/files/附件.txt':b'full attachment'}
        def get(url,**kwargs):return mapping[url],{},url
        calls=[]
        def capture(jobs):
            calls.extend(jobs)
            if screenshot_fails:raise RuntimeError('模拟截图失败')
            for job in jobs:Path(job['path']).write_bytes(png())
            return [{'id':job['id'],'path':job['path'],'full_page':True,'width':100,'height':100} for job in jobs]
        for index in range(2):
            with patch.object(sys,'argv',['流程.py','run']), patch.object(c,'get',side_effect=get), patch.object(c,'reachable',return_value=[{'id':'jiaowu','name':'教务部','url':JIAOWU['list_urls'][0],'ok':True,'status':200}]), patch.object(c,'screenshot',side_effect=capture), patch('运行支持.discover_runtime',return_value={}), contextlib.redirect_stdout(io.StringIO()), temporary_work(c):
                code=f.main()
            self.assertEqual(code,2 if screenshot_fails else 0)
            self.assertEqual({p.name for p in self.home.iterdir()},{'配置','数据','最新运行结果.md'})
            self.assertEqual({p.name for p in (self.home/'数据').iterdir()},{'状态.sqlite3','上次运行备份.zip'})
        self.assertEqual(len(calls),2 if screenshot_fails else 1)
        saved=list((self.root/'其它').glob('*/附件.txt'))
        self.assertEqual(len(saved),1);self.assertEqual(saved[0].read_bytes(),b'full attachment')
        self.assertEqual(list((self.root/'其它').glob('*/采集记录_旧版_*.json')),[])
        with contextlib.closing(c.connect()) as db:
            state=c.load_state(db,'latest_result')
            self.assertEqual(state['classification_pending'],[])
            self.assertEqual(state['new'],[])
            self.assertEqual(state['pending_count'],1 if screenshot_fails else 0)


if __name__ == '__main__': unittest.main()
