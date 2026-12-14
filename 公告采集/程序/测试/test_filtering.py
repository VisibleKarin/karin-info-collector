import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import 采集 as c
import 流程 as f

ORIGINAL_RULES=f.rules()


class FilteringTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);self.home=self.root/'公告采集';self.home.mkdir()
        self.patch=patch.object(c,'HOME',self.home);self.patch.start()
        c.write_json(self.home/'配置'/'筛选规则.json',ORIGINAL_RULES)
        c.write_json(self.home/'配置'/'网站配置.json',{'sites':[{'id':'yqgdxy','name':'仪器','enabled':True}]})
        self.conn=c.connect(':memory:');f.init(self.conn)

    def tearDown(self):
        self.conn.close();self.patch.stop();self.temp.cleanup()

    def add(self,key,url,title,attachment='https://example.org/a.pdf',status='pending'):
        detail={'body_text':'完全相同的正文','attachments':[{'url':attachment,'text':'附件.pdf','kind':'attachment'}],'links':[],'images':[]}
        self.conn.execute('INSERT INTO notices(id,url,title,published,status,first_seen,last_seen,details_json,fingerprint,group_id) VALUES(?,?,?,\'2026-11-17\',?,?,?,?,?,?)',(key,url,title,status,c.now(),c.now(),json.dumps(detail,ensure_ascii=False),key,key))
        self.conn.execute('INSERT INTO locations(notice_id,site_id,page_url,position,active) VALUES(?,\'yqgdxy\',\'https://example.org/list.htm\',1,1)',(key,));self.conn.commit()

    def test_precise_categories_and_generic_words(self):
        for title,category,action in [('研究生复试安排','招生和升学','collect'),('研究生奖学金推荐','评奖和项目','collect'),('优质课程教学业绩备案公示','评奖和项目','collect'),('采购科研项目仪器公告','其它','ignore'),('科研项目立项比价备案','其它','ignore'),('工会货物比价/竞价备案表','其它','ignore'),('教职工年度考核通知','其它','collect'),('项目说明公示','其它','collect'),('硕士双学位研究生项目说明','招生和升学','collect')]:
            self.assertEqual(f.classify(title)[:2],(category,action))

    def test_alias_group_keeps_different_attachment_urls(self):
        self.add('aaaaaaaaaaaa','https://example.org/info/1093/1.htm','奖学金公示')
        self.add('bbbbbbbbbbbb','https://example.org/info/1096/2.htm','奖学金公示','https://example.org/b.pdf')
        f.regroup(self.conn);members=list(f.groups(self.conn).values())
        self.assertEqual(len(members),1);self.assertEqual(len(f.union_detail(members[0])['attachments']),2)

    def test_ignore_propagates_and_survives_rules(self):
        self.add('aaaaaaaaaaaa','https://example.org/info/1093/1.htm','奖学金公示',status='ignored')
        self.add('bbbbbbbbbbbb','https://example.org/info/1096/2.htm','奖学金公示')
        f.regroup(self.conn);f.apply_rules(self.conn)
        self.assertEqual(f.groups(self.conn),{})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM notices WHERE status='ignored'").fetchone()[0],2)

    def test_manual_check_import_and_unchecked_not_ignored(self):
        self.add('aaaaaaaaaaaa','https://example.org/info/1093/1.htm','档案地址通知')
        self.add('bbbbbbbbbbbb','https://example.org/info/1093/2.htm','普通讲座通知')
        (self.home/'最新待选清单.md').write_text('## aaaaaaaaaaaa · 档案地址通知 √\n## [ ] bbbbbbbbbbbb · 普通讲座通知\n',encoding='utf-8')
        self.assertEqual(len(f.import_checks(self.conn)),1)
        f.regroup(self.conn);f.apply_rules(self.conn)
        self.assertEqual(self.conn.execute('SELECT status FROM notices WHERE id=\'aaaaaaaaaaaa\'').fetchone()[0],'selected')
        self.assertEqual(self.conn.execute('SELECT status FROM notices WHERE id=\'bbbbbbbbbbbb\'').fetchone()[0],'selected')

    def test_real_markdown_checkboxes_import(self):
        self.add('aaaaaaaaaaaa','https://example.org/info/1093/1.htm','普通事项')
        self.add('bbbbbbbbbbbb','https://example.org/info/1093/2.htm','普通讲座通知')
        (self.home/'最新待选清单.md').write_text('- [x] aaaaaaaaaaaa · 普通事项\n- [ ] bbbbbbbbbbbb · 普通讲座通知\n',encoding='utf-8')
        self.assertEqual([x['id'] for x in f.import_checks(self.conn)],['aaaaaaaaaaaa'])

    def test_flat_move_preserves_original_files_and_validates_paths(self):
        source=self.root/'旧文件夹';nested=source/'采集_20261117';nested.mkdir(parents=True)
        (nested/'附件.pdf').write_bytes(b'example')
        target=self.root/'评奖和项目'/'261117 仪器学院官网 示例';ledger=[]
        f.move_files(source,target,ledger)
        self.assertEqual((target/'附件.pdf').read_bytes(),b'example');self.assertFalse(source.exists());self.assertEqual(len(ledger),1)
        with self.assertRaises(ValueError):f.root_checked(self.root.parent/'outside')


if __name__=='__main__':unittest.main()
