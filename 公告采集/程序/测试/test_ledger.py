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

    def test_trash_requires_explicit_selection(self):
        self.add("3", "可删公示", status="archived", folder="261201 测试站 可删公示")
        L.refresh(self.conn, f)
        self.set_cell(1, L.USER_COLS[1], "否")
        self.preflight()
        folder = self.root / "评奖和项目" / "261201 测试站 可删公示"
        with self.assertRaises(ValueError):
            L.trash(self.conn, [])
        self.assertTrue(folder.is_dir(), "未指定编号时不能删除任何东西")
        moved = L.trash(self.conn, ["all"])
        self.assertEqual(len(moved), 1)
        self.assertFalse(folder.exists())

    def test_resolve_accepts_ledger_number(self):
        key = self.add("10", "台账号公示", status="archived", folder="261201 测试站 台账号公示")
        L.refresh(self.conn, f)
        rows = c.resolve(self.conn, ["1"])
        self.assertEqual([row["id"] for row in rows], [key])

    def test_resolve_rejects_manual_ledger_number(self):
        manual = self.root / "评奖和项目" / "261027 国新院线下公示"
        manual.mkdir(parents=True)
        L.refresh(self.conn, f)
        no = self.conn.execute("SELECT no FROM ledger WHERE key LIKE 'd:%'").fetchone()[0]
        with self.assertRaises(ValueError):
            c.resolve(self.conn, [str(no)])

    def test_ensure_minor_dirs_creates_categories_on_first_run(self):
        L.ensure_minor_dirs()
        for category in L.CATEGORIES:
            self.assertTrue((self.root / category).is_dir())
            self.assertTrue((self.root / category / "次要").is_dir())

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

    def test_refresh_rows_include_offline_history(self):
        """新增与下线同时发生时，报告里的台账行数仍应包含保留下来的历史行。"""
        self.add("20", "仍在线公示", status="archived", folder="261201 测试站 仍在线公示")
        offline = self.add("21", "已下线公示", status="archived", folder="261201 测试站 已下线公示")
        self.assertEqual(L.refresh(self.conn, f)["rows"], 2)
        self.conn.execute("UPDATE locations SET active=0 WHERE notice_id=?", (offline,))
        self.conn.commit()
        result = L.refresh(self.conn, f)
        self.assertEqual(result["rows"], 2)
        self.assertEqual(len(self.read_sheet()), 2)
        saved = c.load_state(self.conn, "last_ledger")
        self.assertEqual(saved["refresh"]["rows"], 2)
        self.assertEqual(saved["pending_delete"], [])

    # ---------------- xlsx 辅助

    def test_sheet_layout_and_colors(self):
        """列序、冻结到“标题”、是绿否红、下拉只给两列，且重复刷新不叠加规则。"""
        self.add("9", "布局公示", status="archived", folder="261201 测试站 布局公示")
        L.refresh(self.conn, f)
        L.refresh(self.conn, f)          # 幂等：再刷一次不应重复加验证/条件格式
        ws = self.sheet()
        self.assertEqual([cell.value for cell in ws[1]][:8],
                         ["台账编号", "日期", "来源", "标题", "是否次要", "是否保留", "备注", "原网页"])
        self.assertEqual(ws.freeze_panes, "E2")
        self.assertEqual(len(ws.data_validations.dataValidation), 2)
        self.assertEqual(sorted(str(dv.sqref) for dv in ws.data_validations.dataValidation),
                         ["E2:E5000", "F2:F5000"])
        formulas = [rule.formula[0] for cf in ws.conditional_formatting
                    for rule in cf.rules]
        self.assertTrue(any('EXACT($E2,"是")' in x for x in formulas))
        self.assertTrue(any('EXACT($F2,"否")' in x for x in formulas))
        self.assertTrue(any('LEFT($K2,1)="是"' in x for x in formulas))
        self.assertTrue(ws.protection.sheet, "默认应锁住机器列")

    def test_lock_sheet_option_off(self):
        c.write_json(self.home / "配置" / "采集选项.json", {"lock_sheet": False})
        self.add("10", "解锁公示", status="archived", folder="261201 测试站 解锁公示")
        L.refresh(self.conn, f)
        self.assertFalse(self.sheet().protection.sheet)

    def test_old_layout_is_not_misread(self):
        """列序变过以后，旧表不能被按列号读串（曾把原网页当成是否次要）。"""
        self.add("11", "旧表公示", status="archived", folder="261201 测试站 旧表公示")
        L.refresh(self.conn, f)
        import openpyxl
        path = L.xlsx_path()
        wb = openpyxl.load_workbook(path)
        ws = wb[L.SHEET]
        old = ["台账编号", "日期", "来源", "标题", "原网页", "是否次要", "是否保留", "备注",
               "分类", "归档路径", "已保存", "附件", "首次发现", "最近检查",
               "下线次数", "最近下线", "最近上线"]
        for index, name in enumerate(old, 1):
            ws.cell(row=1, column=index, value=name)
        ws.cell(row=2, column=5, value="https://example.org/x.htm")
        ws.cell(row=2, column=6, value="否")
        ws.cell(row=2, column=7, value="是")
        wb.save(path)
        result = L.read_user_columns(self.conn)
        self.assertFalse(result["read"])
        self.assertTrue(result["warnings"])
        record = self.conn.execute("SELECT keep,minor,note FROM ledger").fetchone()
        self.assertEqual(record["keep"], "是")
        self.assertIn(record["note"], (None, ""))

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
