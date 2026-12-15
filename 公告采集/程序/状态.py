"""给 AI 和人看的现状快照：一条命令拿到版本、网站、计数、台账和最近一次运行。
只读，不联网，不改数据库结构。
"""
from __future__ import annotations

from collections import Counter
import sys

import 采集 as c


def _ledger_table(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ledger'").fetchone())


def build(conn, workflow, version):
    groups = workflow.groups(conn, True)
    statuses = Counter(workflow.group_status(rows) for rows in groups.values())
    notices = Counter(row[0] for row in conn.execute("SELECT status FROM notices"))
    # 这两列由 台账.ensure_schema 补；全新数据库、还没跑过 run/ledger 时并不存在。
    # status 承诺只读，因此按列是否存在降级查询，不能假设列已迁移。
    notice_columns = {row[1] for row in conn.execute("PRAGMA table_info(notices)")}
    missing_where = 'archive_missing=1' if 'archive_missing' in notice_columns else '0'
    pending_where = 'pending_delete=1' if 'pending_delete' in notice_columns else '0'
    sites = []
    last = c.load_state(conn, 'latest_result') or {}
    scanned = {site['id']: site for site in (last.get('scan') or {}).get('sites', [])}
    for site in c.config()['sites']:
        record = scanned.get(site['id']) or {}
        sites.append({
            'id': site['id'], 'name': site['name'], 'enabled': site.get('enabled', True),
            'columns': len(site.get('list_urls') or []),
            'last_pages': record.get('pages'), 'last_notices': record.get('notices'),
            'last_complete': record.get('complete'), 'last_errors': len(record.get('errors') or []),
        })
    ledger = {'rows': 0, 'minor': 0, 'keep_no': 0}
    pending_delete = []
    if _ledger_table(conn):
        ledger['rows'] = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        ledger['minor'] = conn.execute("SELECT COUNT(*) FROM ledger WHERE minor='是'").fetchone()[0]
        ledger['keep_no'] = conn.execute("SELECT COUNT(*) FROM ledger WHERE keep='否'").fetchone()[0]
        for row in conn.execute(f"SELECT id,title,archive_dir FROM notices WHERE {pending_where} ORDER BY title").fetchall():
            ledger_no = None
            group = conn.execute("SELECT group_id FROM notices WHERE id=?", (row['id'],)).fetchone()
            if group and _ledger_table(conn):
                found = conn.execute("SELECT no FROM ledger WHERE key=?", (f"g:{group['group_id']}",)).fetchone()
                ledger_no = found[0] if found else None
            pending_delete.append({'no': ledger_no, 'title': row['title'], 'path': row['archive_dir']})
    trash = {'batches': 0, 'folders': 0}
    root = c.data_path('回收站')
    if root.exists():
        batches = [p for p in root.iterdir() if p.is_dir()]
        trash['batches'] = len(batches)
        trash['folders'] = sum(1 for batch in batches for p in batch.rglob('*') if p.is_dir() and (p.parent.name in ('招生和升学', '评奖和项目', '其它')))
    return {
        'version': version,
        'python': sys.version.split()[0],
        'home': str(c.HOME),
        'sites': sites,
        'groups': {'total': len(groups), 'archived': statuses.get('archived', 0), 'ignored': statuses.get('ignored', 0),
                   'dead': statuses.get('dead', 0),
                   'pending': sum(statuses.get(key, 0) for key in ('pending', 'selected', 'pending_update'))},
        'notices': {'total': sum(notices.values()), 'by_status': dict(notices)},
        'missing_archive': conn.execute(f"SELECT COUNT(*) FROM notices WHERE {missing_where}").fetchone()[0],
        'ledger': ledger,
        'pending_delete': pending_delete,
        'trash': trash,
        'last_run': {'run_id': last.get('run_id'), 'at': last.get('generated_at'), 'complete': last.get('complete'),
                     'new': len(last.get('new') or []), 'updated': len(last.get('updated') or []),
                     'access_errors': len(last.get('access_errors') or []),
                     'capture_errors': len(last.get('capture_errors') or []),
                     'validation_errors': len(last.get('validation_errors') or [])},
    }


def render(data):
    lines = [f"公示采集 {data['version']}（Python {data['python']}）",
             f"目录：{data['home']}",
             f"公告组：{data['groups']['total']}（已归档 {data['groups']['archived']}｜忽略 {data['groups']['ignored']}｜已失效 {data['groups'].get('dead', 0)}｜待处理 {data['groups']['pending']}）",
             f"存档缺失：{data['missing_archive']} 组；待确认删除：{len(data['pending_delete'])} 组",
             f"公告台账：{data['ledger']['rows']} 行（次要 {data['ledger']['minor']}｜不保留 {data['ledger']['keep_no']}）",
             f"回收站：{data['trash']['batches']} 批次 / {data['trash']['folders']} 个目录", '',
             '网站：']
    for site in data['sites']:
        state = '启用' if site['enabled'] else '停用'
        last = '未检查' if site['last_pages'] is None else f"上次{site['last_pages']}页/{site['last_notices']}条"
        if site['last_pages'] is not None and not site['last_complete']:
            last += f"，{site['last_errors']}个失败"
        lines.append(f"- {site['name']}（{state}，{site['columns']}个栏目；{last}）")
    last = data['last_run']
    if last.get('run_id'):
        lines += ['', f"最近运行：{last['at']}（{'完成' if last['complete'] else '未完整'}）",
                  f"新增 {last['new']}｜更新 {last['updated']}｜访问异常 {last['access_errors']}｜采集未完成 {last['capture_errors']}｜核验异常 {last['validation_errors']}"]
    else:
        lines += ['', '还没有完整运行记录。']
    if data['pending_delete']:
        lines += ['', '待确认删除（运行 trash 台账编号 执行；全部用 trash all）：']
        for item in data['pending_delete'][:20]:
            lines.append(f"- 台账编号{item['no']}　{item['title']}")
    return '\n'.join(lines)
