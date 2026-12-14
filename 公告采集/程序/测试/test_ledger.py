"""公告台账：默认值、次要移动、删除确认、回收站恢复、手工目录、幂等。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import 采集 as c
import 流程 as f
import 台账 as L

RULES = f.rules()


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / "公告采集"
        self.home.mkdir()
        self.home_patch = patch.object(c, "HOME", self.home)
        self.home_patch.start()
        self.site = {"id": "demo", "name": "测试站", "enabled": True,
                     "list_urls": ["https://example.org/news.htm"], "list_selector": ".items",
                     "title_selector": None, "content_selectors": [".v_news_content"],
                     "title_suffixes": ["-测试站"]}
        c.write_json(self.home / "配置" / "网站配置.json", {"sites": [self.site], "max_pages_per_site": 20, "detail_workers": 1})
        c.write_json(self.home / "配置" / "筛选规则.json", RULES)
        self.conn = c.connect(":memory:")
        f.init(self.conn)
        L.ensure_schema(self.conn)

    def tearDown(self):
        self.conn.close()
        self.home_patch.stop()
        self.temp.cleanup()

    def add(self, code, title, status="archived", category="评奖和项目", folder=None, source="rule"):
        url = f"https://example.org/info/1/{code}.htm"
        key = c.digest(url)[:12]
        path = None
        if folder:
            path = self.root / category / folder
            path.mkdir(parents=True, exist_ok=True)
            (path / "正文.txt").write_text("正文", encoding="utf-8")
        self.conn.execute("INSERT INTO notices(id,url,title,published,status,first_seen,last_seen,group_id,category,decision_source,archive_dir,details_json,fingerprint) "
                          "VALUES(?,?,?,'2026-12-01',?,?,?,?,?,?,?,?,?)",
                          (key, url, title, status, c.now(), c.now(), key, category, source,
                           str(path) if path else None, json.dumps({"attachments": [{"url": "x"}]}), "fp-" + key))
        self.conn.execute("INSERT INTO locations(notice_id,site_id,page_url,position,active,last_seen_run) VALUES(?,?,?,?,?,?)",
                          (key, "demo", "https://example.org/news.htm", 1, 1, "run-1"))
        self.conn.commit()
        return key

    def preflight(self):
        return L.preflight(self.conn, f)

    def test_rule_ignored_defaults_to_no_keep(self):
        self.add("1", "关于采购服务器的公告", status="ignored", source="rule", folder=None)
        self.preflight()
        record = self.conn.execute("SELECT * FROM ledger").fetchone()
        self.assertEqual(record["keep"], "否")
        self.assertEqual(record["minor"], "否")

    def test_no_keep_flags_but_never_deletes(self):
        self.add("2", "旧公示", status="archived", folder="261201 测试站 旧公示")
        L.refresh(self.conn, f)
        # 用户把“是否保留”改成否
        self.set_cell(1, L.USER_COLS[1], "否")
        pre = self.preflight()
        self.assertEqual(len(pre["pending_delete"]), 1)
        folder = self.root / "评奖和项目" / "261201 测试站 旧公示"
        self.assertTrue(folder.is_dir(), "命不保留也不能自动删文件")
        row = self.conn.execute("SELECT status,manual_selected FROM notices").fetchone()
        self.assertEqual(row["status"], "ignored")
        self.assertEqual(row["manual_selected"], 0, "台账否决要清掉旧的明确勾选")

    def test_trash_then_restore_roundtrip(self):
        self.add("3", "可删公示", status="archived", folder="261201 测试站 可删公示")
        L.refresh(self.conn, f)
        self.set_cell(1, L.USER_COLS[1], "否")
        self.preflight()
        moved = L.trash(self.conn, ["1"])
        self.assertEqual(len(moved), 1)
        self.assertFalse((self.root / "评奖和项目" / "261201 测试站 可删公示").exists())
        self.assertTrue(Path(moved[0]["to"]).is_dir())
        # 改回“是”：回收站里还在，直接恢复，不重新下载
        self.set_cell(1, L.USER_COLS[1], "是")
        pre = self.preflight()
        self.assertEqual(len(pre["restored"]), 1)
        self.assertTrue((self.root / "评奖和项目" / "261201 测试站 可删公示").is_dir())
        self.assertEqual(self.conn.execute("SELECT status FROM notices").fetchone()[0], "archived")

    def test_minor_move_in_and_out(self):
        self.add("4", "次要公示", status="archived", folder="261201 测试站 次要公示")
        L.refresh(self.conn, f)
        self.set_cell(1, L.USER_COLS[0], "是")
        self.preflight()
        folder = self.root / "评奖和项目" / "次要" / "261201 测试站 次要公示"
        self.assertTrue(folder.is_dir())
        self.assertEqual(str(folder), self.conn.execute("SELECT archive_dir FROM notices").fetchone()[0])
        self.set_cell(1, L.USER_COLS[0], "否")
        self.preflight()
        self.assertTrue((self.root / "评奖和项目" / "261201 测试站 次要公示").is_dir())

    def test_manual_folder_appears_with_blank_machine_columns(self):
        manual = self.root / "评奖和项目" / "261027 国新院线下公示"
        manual.mkdir(parents=True)
        (manual / "名单.pdf").write_bytes(b"%PDF-1.4")
        self.add("5", "程序公示", status="archived", folder="261201 测试站 程序公示")
        L.refresh(self.conn, f)
        rows = self.read_sheet()
        manual_rows = [r for r in rows if r["标题"] == "国新院线下公示"]
        self.assertEqual(len(manual_rows), 1)
        self.assertEqual(manual_rows[0]["日期"], "2026-10-27")
        self.assertEqual(manual_rows[0]["已保存"], "是（手工）")
        self.assertEqual(manual_rows[0]["原网页"] or "", "")
        self.assertEqual(manual_rows[0]["附件"], 1)
        self.assertEqual(manual_rows[0]["是否保留"], "是")

    def test_preflight_is_idempotent(self):
        self.add("6", "幂等公示", status="archived", folder="261201 测试站 幂等公示")
        L.refresh(self.conn, f)
        self.set_cell(1, L.USER_COLS[0], "是")
        first = self.preflight()
        self.assertEqual(len(first["moved_in"]), 1)
        second = self.preflight()
        self.assertEqual(len(second["moved_in"]), 0)
        self.assertEqual(len(second["moved_out"]), 0)

    def test_bad_value_is_reported_not_applied(self):
        self.add("7", "格式公示", status="archived", folder="261201 测试站 格式公示")
        L.refresh(self.conn, f)
        self.set_cell(1, L.USER_COLS[1], "不保留")
        pre = self.preflight()
        self.assertTrue(pre["read"]["warnings"])
        self.assertNotEqual(self.conn.execute("SELECT keep FROM ledger").fetchone()[0], "不保留")

    def test_missing_folder_marked_and_recollected(self):
        key = self.add("8", "被删公示", status="archived", folder="261201 测试站 被删公示")
        L.refresh(self.conn, f)
        (self.root / "评奖和项目" / "261201 测试站 被删公示" / "正文.txt").unlink()
        (self.root / "评奖和项目" / "261201 测试站 被删公示").rmdir()
        self.set_cell(1, L.USER_COLS[1], "是")
        pre = self.preflight()
        self.assertEqual(len(pre["reactivated"]), 1)
        row = self.conn.execute("SELECT status,archive_dir,archived_fingerprint,manual_selected FROM notices WHERE id=?", (key,)).fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["archive_dir"])
        self.assertIsNone(row["archived_fingerprint"])
        self.assertEqual(row["manual_selected"], 1, "台账保留等同于用户明确勾选")

    def test_keep_yes_overrides_rule_ignore(self):
        key = self.add("9", "关于采购某设备的公告", status="ignored", source="rule")
        self.conn.execute("UPDATE notices SET filter_action='ignore',filter_reason='采购/比价' WHERE id=?", (key,))
        self.conn.commit()
        L.refresh(self.conn, f)
        self.set_cell(1, L.USER_COLS[1], "是")
        pre = self.preflight()
        self.assertFalse((pre["read"] or {}).get("warnings"))
        f.apply_rules(self.conn)
        row = self.conn.execute("SELECT status,manual_selected FROM notices").fetchone()
        self.assertNotEqual(row["status"], "ignored", "台账说保留，规则不能再把它排除")
        self.assertEqual(row["manual_selected"], 1)

    # ---------------- xlsx 辅助

    def sheet(self):
        import openpyxl
        path = L.xlsx_path()
        return openpyxl.load_workbook(path)[L.SHEET]

    def read_sheet(self):
        ws = self.sheet()
        keys = [cell.value for cell in ws[1]]
        rows = []
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row[0] in (None, ""):
                continue
            rows.append(dict(zip(keys, row)))
        return rows

    def set_cell(self, number, column, value):
        ws = self.sheet()
        for row in ws.iter_rows(min_row=2):
            if row[0].value == number:
                ws.cell(row=row[0].row, column=column, value=value)
                break
        else:
            raise AssertionError(f"台账里没有编号{number}")
        ws.parent.save(L.xlsx_path())


if __name__ == "__main__":
    unittest.main()
