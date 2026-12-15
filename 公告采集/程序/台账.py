"""公告台账（xlsx）：把每个公告组和手工目录汇总成一张可编辑的表。

分工固定：
- 台账里只有「是否次要 / 是否保留 / 备注」三列由用户填写，程序只读不写；
- 其余列全部由程序每轮重算后覆盖；
- 用户手工新增的行、未知列和格式都保留。

删除永不自动执行：命中「是否保留=否」的只标记为待确认，
由 `流程.py trash 台账编号...` 或显式的 `trash all` 执行（移动进 数据/回收站/）。
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

import 采集 as c

COLUMNS = [
    ("台账编号", 9), ("日期", 11), ("来源", 18), ("标题", 52),
    ("是否次要", 9), ("是否保留", 9), ("备注", 26), ("原网页", 40),
    ("分类", 12), ("归档路径", 44), ("已保存", 13), ("附件", 7),
    ("首次发现", 19), ("最近检查", 19), ("下线次数", 9), ("最近下线", 11), ("最近上线", 11),
]
# 台账编号留在 A 列：行与状态库靠它对应，trash/待删除清单也按编号操作，删掉会断掉对应关系。
USER_COLS = (5, 6, 7)          # E/F/G，1 起算，允许编辑
BOOL_COLS = (5, 6)             # E/F 只认是/否，带下拉与红绿
FREEZE = "E2"                  # 冻结到“标题”列右侧
HEADERS = [name for name, _ in COLUMNS]
CATEGORIES = ("招生和升学", "评奖和项目", "其它")
MINOR = "次要"
XLSX_NAME = "公告台账.xlsx"
TRASH_NAME = "回收站"
SHEET = "台账"


def xlsx_path():
    return c.HOME.parent / XLSX_NAME


def trash_root():
    return c.data_path(TRASH_NAME)


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS ledger(
        key TEXT PRIMARY KEY, no INTEGER UNIQUE, anchor TEXT,
        keep TEXT, minor TEXT, note TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.commit()
    columns = {r[1] for r in conn.execute("PRAGMA table_info(notices)")}
    if "archive_missing" not in columns:
        conn.execute("ALTER TABLE notices ADD COLUMN archive_missing INTEGER NOT NULL DEFAULT 0")
    if "pending_delete" not in columns:
        conn.execute("ALTER TABLE notices ADD COLUMN pending_delete INTEGER NOT NULL DEFAULT 0")
    conn.commit()


def ensure_minor_dirs():
    """三个分类目录及各自的“次要”在首次运行前就建好，空目录也算存在。"""
    for category in CATEGORIES:
        base = c.HOME.parent / category
        base.mkdir(parents=True, exist_ok=True)
        (base / MINOR).mkdir(exist_ok=True)


def next_number(conn):
    row = conn.execute("SELECT MAX(no) FROM ledger").fetchone()
    return (row[0] or 0) + 1


def ledger_row(conn, key):
    return conn.execute("SELECT * FROM ledger WHERE key=?", (key,)).fetchone()


def upsert_key(conn, key, anchor=None):
    row = ledger_row(conn, key)
    if row:
        if anchor and not row["anchor"]:
            conn.execute("UPDATE ledger SET anchor=?,updated_at=? WHERE key=?", (anchor, c.now(), key))
        return row["no"]
    no = next_number(conn)
    conn.execute("INSERT INTO ledger(key,no,anchor,created_at,updated_at) VALUES(?,?,?,?,?)",
                 (key, no, anchor, c.now(), c.now()))
    conn.commit()
    return no


def migrate_keys(conn, workflow):
    """分组重算后 group_id 可能变化，用台账里记着的锚点公告找回原来的编号。"""
    current = {gid: rows for gid, rows in workflow.groups(conn, True).items()}
    known = {row[0] for row in conn.execute("SELECT key FROM ledger")}
    for row in conn.execute("SELECT key,no,anchor FROM ledger WHERE key LIKE 'g:%'").fetchall():
        if row["key"] in {f"g:{gid}" for gid in current}:
            continue
        anchor = row["anchor"]
        found = None
        if anchor:
            notice = conn.execute("SELECT id,group_id FROM notices WHERE id=?", (anchor,)).fetchone()
            if notice and notice["group_id"] in current:
                found = f"g:{notice['group_id']}"
        if not found:
            continue
        target = found
        if target in known:
            # 两条台账撞到同一组：保留编号小的，另一条留作历史行不再匹配。
            continue
        conn.execute("UPDATE ledger SET key=?,updated_at=? WHERE key=?", (target, c.now(), row["key"]))
        known.discard(row["key"]); known.add(target)
    conn.commit()


# ---------------------------------------------------------------- xlsx 读写

def _openpyxl():
    try:
        import openpyxl  # noqa: F401
        return openpyxl
    except ImportError:
        return None


def load_book(path=None):
    openpyxl = _openpyxl()
    if not openpyxl:
        raise RuntimeError("缺少 openpyxl，无法读写公告台账；请安装到 程序/依赖")
    path = path or xlsx_path()
    if path.exists():
        return openpyxl.load_workbook(path)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET
    return wb, True


def _style_sheet(ws):
    """表头、列宽、冻结、下拉与红绿条件格式。每轮刷新都重算，旧版列序也能就地迁移。"""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.utils import get_column_letter

    for index, (name, width) in enumerate(COLUMNS, 1):
        letter = get_column_letter(index)
        ws.column_dimensions[letter].width = width
        cell = ws.cell(row=1, column=index, value=name)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.fill = PatternFill("solid", fgColor="DDEBF7")
    ws.row_dimensions[1].height = 22
    ws.freeze_panes = FREEZE

    # 下拉只给“是/否”两列；备注是自由文本。清掉旧的再建，避免重复叠加。
    ws.data_validations.dataValidation.clear()
    for index in BOOL_COLS:
        letter = get_column_letter(index)
        validation = DataValidation(type="list", formula1='"是,否"', allow_blank=True,
                                    showErrorMessage=True, errorTitle="只能填是或否",
                                    error="这一列只填“是”或“否”；留空表示按默认规则。")
        ws.add_data_validation(validation)
        validation.add(f"{letter}2:{letter}5000")   # 只加范围，不预先创建单元格

    _color_rules(ws)

    lock = c.options().get("lock_sheet", True)
    ws.protection.sheet = bool(lock)        # 锁住机器列，只放开 E/F/G；无密码，可随时手工撤销
    ws.protection.formatCells = bool(lock)
    ws.protection.formatColumns = False


def _color_rules(ws):
    """是否次要、是否保留、已保存：是=绿，否=红（已保存含“是（手工）/否（待采集）”等）。"""
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    ws.conditional_formatting._cf_rules.clear()
    green = PatternFill("solid", start_color="C6EFCE", end_color="C6EFCE")
    red = PatternFill("solid", start_color="FFC7CE", end_color="FFC7CE")
    for index in BOOL_COLS:
        letter = get_column_letter(index)
        rng = f"{letter}2:{letter}5000"
        ws.conditional_formatting.add(rng, FormulaRule(formula=[f'EXACT(${letter}2,"是")'],
                                                       fill=green, font=Font(color="006100")))
        ws.conditional_formatting.add(rng, FormulaRule(formula=[f'EXACT(${letter}2,"否")'],
                                                       fill=red, font=Font(color="9C0006")))
    saved = get_column_letter(_col("已保存"))
    rng = f"{saved}2:{saved}5000"
    ws.conditional_formatting.add(rng, FormulaRule(formula=[f'LEFT(${saved}2,1)="是"'],
                                                   fill=green, font=Font(color="006100")))
    ws.conditional_formatting.add(rng, FormulaRule(formula=[f'LEFT(${saved}2,1)="否"'],
                                                   fill=red, font=Font(color="9C0006")))
    ws.conditional_formatting.add(rng, FormulaRule(formula=[f'LEFT(${saved}2,3)="待删除"'],
                                                   fill=red, font=Font(color="9C0006")))


def _col(name):
    """按表头名取列号，1 起算；改列序时只改 COLUMNS。"""
    return HEADERS.index(name) + 1

def _unlock_user_cells(ws, last_row):
    from openpyxl.styles import Protection
    for row in range(2, last_row + 1):
        for index in USER_COLS:
            ws.cell(row=row, column=index).protection = Protection(locked=False)


def _header_map(ws):
    """按表头名定位各列；表头与本版列序不一致（旧版表格）时返回 None。

    只按列号读会读串：旧表“原网页”在 E 列，会被当成“是否次要”，
    所以列序变了就整轮跳过读表，等 refresh 重写表头后再按名字读。
    """
    header = []
    for index in range(1, len(COLUMNS) + 1):
        value = ws.cell(row=1, column=index).value
        header.append(str(value).strip() if value is not None else "")
    if header != HEADERS:
        return None
    return {name: index + 1 for index, name in enumerate(HEADERS)}


def read_user_columns(conn, path=None):
    """按表头名读取用户填写的三列，只把变化写进库；格式问题原样报出来，不猜。"""
    openpyxl = _openpyxl()
    path = path or xlsx_path()
    if not openpyxl or not path.exists():
        return {"read": False, "changes": 0, "warnings": []}
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb[SHEET] if SHEET in wb.sheetnames else wb.active
    cols = _header_map(ws)
    if cols is None:
        return {"read": False, "changes": 0,
                "warnings": ["台账列序与本版不一致，本轮先按新版重写表格，不改动你填的内容"]}
    changes, warnings = 0, []
    for row in ws.iter_rows(min_row=2):
        number = row[cols["台账编号"] - 1].value
        if number in (None, ""):
            continue
        try:
            number = int(number)
        except (TypeError, ValueError):
            warnings.append(f"第{row[cols['台账编号'] - 1].row}行台账编号无法识别：{number!r}")
            continue
        record = conn.execute("SELECT * FROM ledger WHERE no=?", (number,)).fetchone()
        if not record:
            continue
        for name, field in zip(("是否次要", "是否保留", "备注"), ("minor", "keep", "note")):
            value = row[cols[name] - 1].value
            if value is None:
                continue
            text = str(value).strip()
            if field == "note":
                if text == (record["note"] or ""):
                    continue
                conn.execute("UPDATE ledger SET note=?,updated_at=? WHERE no=?", (text, c.now(), number))
                changes += 1
                continue
            if text not in ("是", "否"):
                warnings.append(f"第{row[cols[name] - 1].row}行「{name}」填了“{text}”，只认是或否，本次忽略")
                continue
            if text == (record[field] or ""):
                continue
            conn.execute(f"UPDATE ledger SET {field}=?,updated_at=? WHERE no=?", (text, c.now(), number))
            changes += 1
    conn.commit()
    return {"read": True, "changes": changes, "warnings": warnings}


def _find_dirs(name, extra_minor=True):
    """按文件夹名在三个分类目录（含次要）里找目录。"""
    hits = []
    for category in CATEGORIES:
        base = c.HOME.parent / category
        for path in [base / name, base / MINOR / name]:
            if path.is_dir():
                hits.append(path)
    return hits


def _move_dir(source, target, conn):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise ValueError("目标目录已存在：" + str(target))
    shutil.move(str(source), str(target))
    conn.execute("UPDATE notices SET archive_dir=? WHERE archive_dir=?", (str(target), str(source)))
    conn.commit()
    return target


# ---------------------------------------------------------------- 前置操作

def preflight(conn, workflow):
    """每次运行的前置步骤：读表、同步编号、移动次要、恢复、发现漂移。

    幂等：同一份表格连跑两次，第二次不应再产生任何动作。
    """
    ensure_schema(conn)
    ensure_minor_dirs()
    migrate_keys(conn, workflow)
    read_result = read_user_columns(conn)
    summary = {"read": read_result, "moved_in": [], "moved_out": [],
               "restored": [], "reactivated": [], "missing": [], "pending_delete": []}
    groups = workflow.groups(conn, True)
    now = c.now()
    for gid, rows in groups.items():
        upsert_key(conn, f"g:{gid}", anchor=rows[0]["id"])
    # 默认值一次性写实：规则排除的落成“否”，其余落成“是”；写实后一律以表里的值为准。
    for record in conn.execute("SELECT * FROM ledger WHERE keep IS NULL OR minor IS NULL").fetchall():
        rows = _group_rows(conn, record)
        if not rows:
            continue
        conn.execute("UPDATE ledger SET keep=?,minor=?,updated_at=? WHERE key=?",
                     (record["keep"] or _default_keep(record, rows), record["minor"] or "否", now, record["key"]))
    conn.commit()

    # 1) 保留=否（含默认否）：只置墓碑和待确认，绝不删文件。
    for record in conn.execute("SELECT * FROM ledger").fetchall():
        rows = _group_rows(conn, record)
        if not rows:
            continue
        effective = record["keep"] or _default_keep(record, rows)
        if effective != "否":
            continue
        for row in rows:
            path = Path(row["archive_dir"]) if row["archive_dir"] else None
            if row["status"] != "ignored" or row["manual_selected"]:
                conn.execute("UPDATE notices SET status='ignored',manual_selected=0,decision_source='ledger_no',decision_note='台账：不保留' WHERE id=?", (row["id"],))
                conn.execute("INSERT INTO decisions(notice_id,action,at,note) VALUES(?,?,?,?)", (row["id"], "ignore", now, "台账：不保留"))
            if path and path.is_dir() and not _in_trash(path):
                conn.execute("UPDATE notices SET pending_delete=1 WHERE id=?", (row["id"],))
                if not any(item["no"] == record["no"] for item in summary["pending_delete"]):
                    summary["pending_delete"].append({"no": record["no"], "title": row["title"]})
        conn.commit()

    # 2) 保留=是（仅明确填写）：解除我们下的墓碑；回收站里的搬回来，真没了的重置采集。
    for record in conn.execute("SELECT * FROM ledger WHERE keep='是'").fetchall():
        rows = _group_rows(conn, record)
        has_archive = any(r["status"] in ("archived", "pending_update") for r in rows)
        for row in rows:
            path = Path(row["archive_dir"]) if row["archive_dir"] else None
            if row["status"] == "ignored" and not has_archive:
                conn.execute("UPDATE notices SET status='pending',manual_selected=1,decision_source='manual_check',decision_note='台账：保留',pending_delete=0 WHERE id=?", (row["id"],))
            if row["pending_delete"]:
                conn.execute("UPDATE notices SET pending_delete=0 WHERE id=?", (row["id"],))
            if path and _in_trash(path):
                if _restore_from_trash(conn, row, path):
                    summary["restored"].append(row["title"])
                continue
            if path and not path.is_dir():
                conn.execute("UPDATE notices SET status='pending',manual_selected=1,decision_source='manual_check',decision_note='台账：保留（存档缺失，重新采集）',archive_dir=NULL,archived_fingerprint=NULL,archived_attachment_fingerprint=NULL,archive_missing=1 WHERE id=?", (row["id"],))
                summary["reactivated"].append({"no": record["no"], "title": row["title"]})
        conn.commit()

    # 3) 次要：只移动整条公告目录，可逆。
    for record in conn.execute("SELECT * FROM ledger WHERE minor IS NOT NULL").fetchall():
        want = record["minor"] == "是"
        for row in _group_rows(conn, record):
            path = row["archive_dir"]
            if not path:
                continue
            folder = Path(path)
            if not folder.is_dir():
                continue
            inside = folder.parent.name == MINOR
            if want and not inside:
                target = folder.parent / MINOR / folder.name
                try:
                    _move_dir(folder, target, conn)
                    summary["moved_in"].append(folder.name)
                except Exception as exc:
                    summary.setdefault("errors", []).append(f"移入次要失败：{folder.name}（{exc}）")
            elif not want and inside:
                target = folder.parent.parent / folder.name
                try:
                    _move_dir(folder, target, conn)
                    summary["moved_out"].append(folder.name)
                except Exception as exc:
                    summary.setdefault("errors", []).append(f"移出次要失败：{folder.name}（{exc}）")
    conn.commit()

    # 4) 漂移：目录被挪走或改名，按名字重找；找不到只标记，不重建。
    for row in conn.execute("SELECT id,archive_dir,title FROM notices WHERE status='archived' AND archive_dir IS NOT NULL").fetchall():
        path = Path(row["archive_dir"])
        if path.is_dir():
            conn.execute("UPDATE notices SET archive_missing=0 WHERE id=?", (row["id"],))
            continue
        hits = _find_dirs(path.name)
        if hits:
            conn.execute("UPDATE notices SET archive_dir=?,archive_missing=0 WHERE id=?", (str(hits[0]), row["id"]))
        else:
            conn.execute("UPDATE notices SET archive_missing=1 WHERE id=?", (row["id"],))
            summary["missing"].append(row["title"])
    conn.commit()
    return summary


def _group_rows(conn, record):
    key = record["key"]
    if key.startswith("g:"):
        return conn.execute("SELECT * FROM notices WHERE group_id=?", (key[2:],)).fetchall()
    return []


def _in_trash(path):
    try:
        Path(path).resolve().relative_to(trash_root().resolve())
        return True
    except ValueError:
        return False


def _restore_from_trash(conn, row, path):
    """把回收站里的整条目录搬回分类目录（回分类根，次要由第 3 步再处理）。"""
    try:
        parts = Path(path).resolve().relative_to(trash_root().resolve()).parts
    except ValueError:
        return False
    if len(parts) < 3 or parts[1] not in CATEGORIES:
        return False
    category = parts[1]
    target = c.HOME.parent / category / Path(path).name
    if target.exists():
        target = target.with_name(f"{target.name}（恢复 {c.now()[:19].replace(':', '')}）")
    _move_dir(Path(path), target, conn)
    conn.execute("UPDATE notices SET status='archived',archive_dir=?,archive_missing=0,pending_delete=0 WHERE id=?",
                 (str(target), row["id"]))
    conn.commit()
    return True


# ---------------------------------------------------------------- 重新生成

def _notice_facts(conn, rows, now):
    ids = [r["id"] for r in rows]
    marks = ",".join("?" * len(ids))
    events = conn.execute(f"SELECT event,at FROM notice_events WHERE notice_id IN ({marks}) ORDER BY at", ids).fetchall() if ids else []
    offline = [e["at"] for e in events if e["event"] == "offline"]
    online = [e["at"] for e in events if e["event"] == "online"]
    detail = json.loads(rows[0]["details_json"]) if rows[0]["details_json"] else {}
    return {
        "offline_count": len(offline),
        "last_offline": offline[-1][:10] if offline else "",
        "last_online": online[-1][:10] if online else "",
        "attachments": len(detail.get("attachments") or []),
        "first_seen": min((r["first_seen"] or "") for r in rows)[:10],
    }


def _status_text(conn, rows):
    leader = rows[0]
    path = next((r["archive_dir"] for r in rows if r["archive_dir"]), None)
    exists = bool(path) and Path(path).is_dir()
    if any(r["pending_delete"] for r in rows) and exists:
        return "待删除（待你确认）"
    if leader["status"] == "archived":
        return "是" if exists else "缺失"
    if leader["status"] == "ignored":
        return "否"
    if leader["status"] in ("pending_update",):
        return "否（待更新）"
    if leader["status"] == "dead":
        return "否（已失效）"
    if leader["status"] == "selected":
        return "否（采集中）"
    return "否（待采集）"


def _manual_dirs(conn):
    referenced = {str(Path(r[0])) for r in conn.execute("SELECT archive_dir FROM notices WHERE archive_dir IS NOT NULL").fetchall()}
    found = []
    for category in CATEGORIES:
        base = c.HOME.parent / category
        if not base.exists():
            continue
        candidates = [p for p in base.iterdir() if p.is_dir() and p.name != MINOR]
        minor_base = base / MINOR
        if minor_base.exists():
            candidates += [p for p in minor_base.iterdir() if p.is_dir()]
        for path in candidates:
            if str(path) in referenced:
                continue
            found.append((category, path))
    return found


def refresh(conn, workflow, result=None):
    """重算全部机器列并写回 xlsx；用户列、未知行和其他工作表原样保留。"""
    openpyxl = _openpyxl()
    if not openpyxl:
        return {"written": False, "reason": "缺少 openpyxl"}
    ensure_schema(conn)
    loaded = load_book()
    wb, created = loaded if isinstance(loaded, tuple) else (loaded, False)
    if SHEET not in wb.sheetnames:
        wb.create_sheet(SHEET, 0)
    ws = wb[SHEET]
    _style_sheet(ws)            # 表头/列宽/冻结/下拉/条件格式每轮重算，旧列序就地迁移

    now = c.now()
    existing = {}
    for row in ws.iter_rows(min_row=2, max_col=1):
        value = row[0].value
        if value not in (None, ""):
            try:
                existing[int(value)] = row[0].row
            except (TypeError, ValueError):
                pass

    data = []
    for gid, rows in workflow.groups(conn, True).items():
        key = f"g:{gid}"
        no = upsert_key(conn, key, anchor=rows[0]["id"])
        item = workflow.item_of(rows)
        facts = _notice_facts(conn, rows, now)
        record = ledger_row(conn, key)
        # 默认值一次性写实：规则排除的落成“否”，其余落成“是”，以后以表里的值为准。
        keep = record["keep"] or _default_keep(record, rows)
        minor = record["minor"] or "否"
        if record["keep"] is None or record["minor"] is None:
            conn.execute("UPDATE ledger SET keep=?,minor=?,updated_at=? WHERE key=?", (keep, minor, now, key))
        data.append({
            "no": no, "key": key,
            "date": item["date"] or "", "source": _source_label(workflow, conn, rows),
            "title": item["title"], "url": item["sources"][0]["url"],
            "minor": minor, "keep": keep, "note": record["note"] or "",
            "category": item["category"],
            "path": next((r["archive_dir"] for r in rows if r["archive_dir"]), "") or "",
            "status": _status_text(conn, rows), "attachments": facts["attachments"],
            "first_seen": facts["first_seen"], "checked": now[:16].replace("T", " "),
            "offline_count": facts["offline_count"], "last_offline": facts["last_offline"],
            "last_online": facts["last_online"],
        })
    conn.commit()

    used = {entry["no"] for entry in data}
    for category, path in _manual_dirs(conn):
        key = f"d:{path.name}"
        no = upsert_key(conn, key)
        if no in used:                    # 目录名重复时退回用路径区分
            key = f"d2:{path}"
            no = upsert_key(conn, key)
        used.add(no)
        record = ledger_row(conn, key)
        digits = re.match(r"^(\d{6})\s*(.*)$", path.name)
        date = f"20{digits.group(1)[:2]}-{digits.group(1)[2:4]}-{digits.group(1)[4:6]}" if digits else ""
        title = digits.group(2) if digits else path.name
        minor = record["minor"] or ("是" if path.parent.name == MINOR else "否")
        keep = record["keep"] or "是"
        if record["keep"] is None or record["minor"] is None:
            conn.execute("UPDATE ledger SET keep=?,minor=?,updated_at=? WHERE key=?", (keep, minor, now, key))
        files = [p for p in path.rglob("*") if p.is_file()]
        data.append({
            "no": no, "key": key, "date": date, "source": "", "title": title, "url": "",
            "minor": minor, "keep": keep, "note": record["note"] or "",
            "category": category, "path": str(path),
            "status": "是（手工）", "attachments": len(files), "first_seen": "",
            "checked": now[:16].replace("T", " "), "offline_count": 0, "last_offline": "", "last_online": "",
        })
    conn.commit()

    data.sort(key=lambda entry: entry["no"])
    next_row = max(existing.values(), default=1) + 1
    for entry in data:
        row_index = existing.get(entry["no"])
        if not row_index:
            row_index = next_row
            next_row += 1
            existing[entry["no"]] = row_index
        values = [entry["no"], entry["date"], entry["source"], entry["title"],
                  entry["minor"], entry["keep"], entry["note"], entry["url"],
                  entry["category"], entry["path"], entry["status"], entry["attachments"],
                  entry["first_seen"], entry["checked"],
                  entry["offline_count"], entry["last_offline"], entry["last_online"]]
        for offset, value in enumerate(values):
            ws.cell(row=row_index, column=offset + 1, value=value)
        _paint(ws, row_index, entry["status"], entry["keep"])
        _unlock_user_cells(ws, row_index)
    _unlock_user_cells(ws, max(ws.max_row, 1))

    _write_events_sheet(wb, conn)
    _write_trash_sheet(wb, conn)
    _write_help_sheet(wb, conn)
    try:
        wb.save(xlsx_path())
    except PermissionError:
        return {"written": False, "reason": "公告台账.xlsx 正被其他程序占用（可能开着 Excel），关掉后重跑即可"}
    # groups() 只含仍在线的公告；台账还会保留下线历史行，报告数量不能只数本轮 data。
    total_rows = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
    refresh_state = {"written": True, "rows": total_rows, "at": now}
    c.save_state(conn, "last_ledger", {"refresh": refresh_state, "pending_delete": pending(conn)})
    return refresh_state


def _default_keep(record, rows):
    if record["keep"]:
        return record["keep"]
    # 规则排除（采购、比价等）整组都是“忽略”，默认不保留；其余默认保留。
    return "否" if all(r["status"] == "ignored" for r in rows) else "是"


def _source_label(workflow, conn, rows):
    labels = []
    for row in rows:
        site = c.site_for_notice(conn, row["id"])
        label = workflow.rules()["source_labels"].get(site["id"], site.get("archive_label", site["name"]))
        if label not in labels:
            labels.append(label)
    return "、".join(labels)


def _paint(ws, row, status, keep):
    """已保存列里条件格式覆盖不到的状态：缺失用黄底提示，其余交给红绿规则。"""
    from openpyxl.styles import PatternFill
    fills = {"缺失": "FFEB9C", "否（已失效）": "D9D9D9"}
    cell = ws.cell(row=row, column=_col("已保存"))
    color = fills.get(status)
    if color:
        cell.fill = PatternFill("solid", fgColor=color)


def _write_events_sheet(wb, conn):
    from openpyxl.styles import Font
    title = "下线与上线"
    if title in wb.sheetnames:
        del wb[title]
    ws = wb.create_sheet(title)
    for index, name in enumerate(["时间", "台账编号", "公告", "站点", "事件"], 1):
        cell = ws.cell(row=1, column=index, value=name)
        cell.font = Font(bold=True)
    rows = conn.execute("""SELECT e.at,e.notice_id,e.site_id,e.event,n.title,n.group_id
                           FROM notice_events e LEFT JOIN notices n ON n.id=e.notice_id
                           ORDER BY e.at DESC LIMIT 500""").fetchall()
    for offset, row in enumerate(rows, 2):
        no = None
        if row["group_id"]:
            found = conn.execute("SELECT no FROM ledger WHERE key=?", (f"g:{row['group_id']}",)).fetchone()
            no = found[0] if found else None
        ws.cell(row=offset, column=1, value=row["at"][:19].replace("T", " "))
        ws.cell(row=offset, column=2, value=no if no is not None else "")
        ws.cell(row=offset, column=3, value=row["title"] or row["notice_id"])
        ws.cell(row=offset, column=4, value=row["site_id"])
        ws.cell(row=offset, column=5, value="下线" if row["event"] == "offline" else "重新上线")
    for index, width in enumerate([19, 9, 52, 10, 10], 1):
        ws.column_dimensions[chr(64 + index)].width = width
    ws.freeze_panes = "A2"


def _write_trash_sheet(wb, conn):
    from openpyxl.styles import Font
    title = "回收站"
    if title in wb.sheetnames:
        del wb[title]
    ws = wb.create_sheet(title)
    for index, name in enumerate(["移入时间", "原分类", "目录名"], 1):
        cell = ws.cell(row=1, column=index, value=name)
        cell.font = Font(bold=True)
    root = trash_root()
    offset = 2
    if root.exists():
        for batch in sorted(root.iterdir(), reverse=True):
            for folder in sorted(batch.rglob("*")) if batch.is_dir() else []:
                if not folder.is_dir() or not (folder.parent.name in CATEGORIES or folder.parent.name == MINOR):
                    continue
                ws.cell(row=offset, column=1, value=batch.name[:15])
                ws.cell(row=offset, column=2, value=folder.parent.name if folder.parent != batch else "")
                ws.cell(row=offset, column=3, value=folder.name)
                offset += 1
    ws.column_dimensions["A"].width = 18
    ws.column_dimensions["B"].width = 12
    ws.column_dimensions["C"].width = 60


def _write_help_sheet(wb, conn):
    from openpyxl.styles import Font
    title = "说明"
    if title in wb.sheetnames:
        del wb[title]
    ws = wb.create_sheet(title)
    lines = [
        ("列", "含义与你能否修改"),
        ("台账编号", "程序分配，唯一且不复用；不要修改。trash 命令和“待删除”清单都按它指认；restore/ignore 也优先用它"),
        ("是否次要 / 是否保留 / 备注", "只有这三列可以填。是否次要、是否保留只填“是”或“否”，留空表示按默认规则；是=绿底，否=红底（已保存另有缺失黄底、已失效灰底）"),
        ("", "是否次要=是：整条公告目录移进所属分类的“次要”文件夹；改回否会移回原位"),
        ("", "是否保留=否：不再采集，并把存档列为“待删除”。删除不会自动执行，需运行 trash 台账编号 或 trash all 确认"),
        ("", "是否保留=是：若此前删过且回收站里还在，会直接恢复；已经没有了则重新采集"),
        ("已保存", "是=已归档（绿底）；否=未采集（红底）；缺失=目录不见了（黄底）；已失效=连续404/410已停止重试（灰底）；待删除=等你确认（红底）"),
        ("下线次数 / 最近下线 / 最近上线", "程序发现公告从列表消失或重新出现时记录，完整流水在“下线与上线”工作表"),
        ("手工目录", "你自己放进三个分类目录的文件夹也会出现在这里，身份用文件夹名，机器列留空"),
        ("", "表头和列宽、冻结（到“标题”）、红绿底色每轮自动重算；机器列锁定，只留三列可编辑"),
        ("", "工作表保护没有密码，审阅→撤销工作表保护即可临时解除；想永久不锁，把 配置/采集选项.json 的 lock_sheet 改成 false"),
        ("", "台账被 Excel 打开时程序不会写入，会提示先关闭文件"),
    ]
    for offset, (left, right) in enumerate(lines, 1):
        ws.cell(row=offset, column=1, value=left).font = Font(bold=(offset == 1))
        ws.cell(row=offset, column=2, value=right)
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 96


# ---------------------------------------------------------------- 删除

def pending(conn):
    ensure_schema(conn)
    rows = []
    for record in conn.execute("SELECT * FROM ledger WHERE keep='否' ORDER BY no").fetchall():
        for row in _group_rows(conn, record):
            if row["pending_delete"]:
                rows.append({"no": record["no"], "title": row["title"], "path": row["archive_dir"], "id": row["id"]})
    return rows


def trash(conn, tokens):
    """把待删除的公告目录移进回收站；这是删除的唯一执行入口。"""
    ensure_schema(conn)
    tokens = [str(token).strip() for token in tokens if str(token).strip()]
    if not tokens:
        raise ValueError("trash 需要台账编号；确认处理全部待删除项请显式写 trash all")
    if any(token.lower() in ("all", "全部") for token in tokens):
        if len(tokens) != 1:
            raise ValueError("trash all 不能和具体台账编号混用")
        wanted = None
    else:
        wanted = set()
        for token in tokens:
            if not token.isdigit():
                raise ValueError(f"台账编号必须是数字：{token}；确认处理全部请写 trash all")
            wanted.add(int(token))
    rows = []
    for record in conn.execute("SELECT * FROM ledger WHERE keep='否' ORDER BY no").fetchall():
        if wanted is not None and record["no"] not in wanted:
            continue
        group_rows = conn.execute("SELECT * FROM notices WHERE group_id=?", (record["key"][2:],)).fetchall() \
            if record["key"].startswith("g:") else []
        for row in group_rows:
            if not row["pending_delete"]:
                continue
            path = Path(row["archive_dir"]) if row["archive_dir"] else None
            if not path or not path.is_dir():
                conn.execute("UPDATE notices SET pending_delete=0,archive_missing=1 WHERE id=?", (row["id"],))
                continue
            batch = trash_root() / datetime.now(c.ZONE).strftime("%Y%m%d_%H%M%S")
            category = path.parent.parent.name if path.parent.name == MINOR else path.parent.name
            target = batch / category / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target = target.with_name(target.name + "_" + row["id"][:6])
            shutil.move(str(path), str(target))
            conn.execute("UPDATE notices SET archive_dir=?,pending_delete=0,status='ignored',decision_source='ledger_no' WHERE id=?",
                         (str(target), row["id"]))
            conn.execute("INSERT INTO decisions(notice_id,action,at,note) VALUES(?,?,?,?)",
                         (row["id"], "trash", c.now(), "台账：不保留，存档移入回收站"))
            rows.append({"no": record["no"], "title": row["title"], "to": str(target)})
    conn.commit()
    return rows
