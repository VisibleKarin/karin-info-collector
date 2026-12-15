"""独立运行的归档校验及中文结果报告；不依赖 AI 或浏览器插件。"""
import json
from pathlib import Path
import struct
import zipfile
import zlib
import 采集 as c


def png_size(raw):
    if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('截图不是 PNG')
    offset, pixels, size, ended = 8, bytearray(), None, False
    while offset + 12 <= len(raw):
        length = struct.unpack('>I', raw[offset:offset + 4])[0]
        kind = raw[offset + 4:offset + 8]
        data = raw[offset + 8:offset + 8 + length]
        checksum = raw[offset + 8 + length:offset + 12 + length]
        if len(data) != length or len(checksum) != 4 or zlib.crc32(kind + data) & 0xffffffff != struct.unpack('>I', checksum)[0]:
            raise ValueError('截图数据损坏或不完整')
        if kind == b'IHDR':
            width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', data)
            size = (width, height)
        if kind == b'IDAT': pixels.extend(data)
        offset += length + 12
        if kind == b'IEND': ended = True; break
    if not ended or not size or min(size) < 100:
        raise ValueError('截图缺少结束标志或尺寸异常')
    decoded = zlib.decompress(pixels)
    channels = {0:1, 2:3, 4:2, 6:4}.get(color)
    if depth == 8 and interlace == 0 and channels and len(decoded) != (width * channels + 1) * height:
        raise ValueError('截图像素行不完整')
    return {'width': width, 'height': height}


def verify_folder(folder):
    folder = Path(folder)
    errors, checks = [], []
    record = json.loads((folder / '采集记录.json').read_text(encoding='utf-8-sig'))
    # 早期档案没有 complete 字段，只有明确写成 False 才算未完成。
    if record.get('complete') is False: errors.append('采集记录标记为未完成')
    for entry in record['files']:
        file = folder / entry['filename']
        if not file.is_file() or c.digest(file.read_bytes()) != entry['sha256']:
            errors.append('文件缺失或哈希不一致：' + entry['filename'])
    for entry in record.get('downloads', []):
        try:
            file = folder / entry['filename']; raw = file.read_bytes(); ext = file.suffix.lower()
            if len(raw) != entry['bytes'] or c.digest(raw) != entry['sha256']: raise ValueError('附件大小或哈希不一致')
            if ext == '.pdf':
                if not raw.startswith(b'%PDF-') or b'%%EOF' not in raw[-4096:]: raise ValueError('PDF文件头或结束标志错误')
                try:
                    from pypdf import PdfReader
                except ImportError:
                    checks.append({'file':file.name, 'check':'PDF头尾与哈希，当前Python未安装pypdf'})
                else:
                    reader = PdfReader(file)
                    for page in reader.pages: page.get_contents()
                    checks.append({'file':file.name, 'pages':len(reader.pages)})
            if ext in {'.doc', '.xls', '.ppt'} and not raw.startswith(bytes.fromhex('D0CF11E0A1B11AE1')):
                raise ValueError('Office二进制文件头错误')
            if ext in {'.docx', '.xlsx', '.pptx', '.zip'}:
                with zipfile.ZipFile(file) as archive:
                    if archive.testzip(): raise ValueError('ZIP/Office文件数据损坏')
                    expected = {'.docx':'word/document.xml', '.xlsx':'xl/workbook.xml', '.pptx':'ppt/presentation.xml'}.get(ext)
                    if expected and expected not in archive.namelist(): raise ValueError('Office文件缺少主体内容')
        except Exception as exc: errors.append(entry['filename'] + '：' + str(exc))
    # 旧档案里的截图可能是 .jpg，不能只认 .png，否则合法档案会被判成缺文件。
    shots = [p for p in folder.glob('网页全页截图.*') if p.is_file()]
    try:
        if not shots: raise ValueError('缺少网页全页截图')
        pngs = [p for p in shots if p.suffix.lower() == '.png']
        screenshot = png_size(pngs[0].read_bytes()) if pngs else {'file': shots[0].name, 'bytes': shots[0].stat().st_size}
    except Exception as exc: errors.append(str(exc)); screenshot = None
    return {'directory':str(folder), 'errors':errors, 'checks':checks, 'screenshot':screenshot}


def write_result(conn, before, scan, collected, backup_path, workflow, fatal=None):
    run_id = scan['run_id']
    summary = scan['scan']
    validations, validation_errors = [], []
    to_verify=sum(bool(entry.get('complete')) for entry in collected)
    for entry in collected:
        if not entry.get('complete'): continue
        try: validation = verify_folder(entry['directory'])
        except Exception as exc: validation = {'directory':entry.get('directory'), 'errors':[str(exc)]}
        validation['id'] = entry['id']; validations.append(validation)
        if len(validations)%10==0 or len(validations)==to_verify:
            print(f'已核对{len(validations)}/{to_verify}份档案的截图、附件和文件记录。',flush=True)
        if validation['errors']:
            validation_errors.append(validation)
            conn.execute("UPDATE notices SET status='selected' WHERE group_id=? AND status='archived'", (entry['id'],))
    conn.commit()
    current = workflow.groups(conn, True)
    new, updated, ignored = [], [], []
    for rows in current.values():
        fresh = any(row['id'] not in before for row in rows)
        changed = any(row['id'] in before and row['fingerprint'] != before[row['id']]['fingerprint'] for row in rows)
        status = workflow.group_status(rows)
        if status == 'ignored':
            if fresh: ignored.append(rows[0]['group_id'])
            continue
        if status == 'dead':
            # 失效项只在“已失效”段落列出，不混进新增/更新表格。
            continue
        if fresh: new.append(workflow.item_of(rows))
        elif changed: updated.append(workflow.item_of(rows))
    pending = [workflow.item_of(rows) for rows in current.values() if workflow.group_status(rows) not in ('ignored', 'archived', 'dead')]
    dead = [workflow.item_of(rows) for rows in current.values() if workflow.group_status(rows) == 'dead']
    access_errors = list(summary.get('detail_errors', []))
    for site in summary.get('sites', []): access_errors.extend(site.get('errors', []))
    capture_errors = [r for r in collected if not r.get('complete')]
    attempted = {entry['id'] for entry in collected}
    capture_errors.extend({'id':item['id'],'title':item['title'],'complete':False,'errors':[{'error':'尚未完成采集，将在下次运行重试'}]}
                          for item in pending if item['id'] not in attempted and not any(source['error'] for source in item['sources']))
    complete = bool(summary.get('complete')) and not (fatal or access_errors or capture_errors or validation_errors)
    decisions = [r for r in pending if r['action'] == 'ask' and not any(s['error'] for s in r['sources'])]
    inventory = []
    for site in c.active_sites():
        site_groups = [rows for rows in current.values() if any(conn.execute('SELECT 1 FROM locations WHERE notice_id=? AND site_id=? AND active=1',(r['id'],site['id'])).fetchone() for r in rows)]
        counts = {}
        for rows in site_groups:
            status = workflow.group_status(rows); counts[status] = counts.get(status,0)+1
        inventory.append({'id':site['id'],'name':site['name'],'groups':len(site_groups),'statuses':counts})
    result = {'run_id':run_id, 'generated_at':c.now(), 'complete':complete, 'exit_code':0 if complete else 2,
              'backup':backup_path, 'scan':summary, 'new':new, 'updated':updated, 'new_ignored_count':len(ignored),
              'reactivated':summary.get('reactivated') or [], 'deactivated':summary.get('deactivated') or [],
              'collected':collected, 'validations':validations, 'classification_pending':decisions,
              'pending_count':len(pending), 'dead':dead, 'dead_count':len(dead), 'access_errors':access_errors, 'capture_errors':capture_errors,
              'validation_errors':validation_errors, 'fatal_error':fatal, 'site_inventory':inventory}
    result['selected_sites']=[{'id':site['id'],'name':workflow.site_label(site)} for site in c.active_sites()]
    result['unselected_sites']=[workflow.site_label(site) for site in c.config()['sites'] if site.get('enabled',True) and site['id'] not in c.enabled_ids()]
    result['ledger'] = c.load_state(conn, 'last_ledger') or {}
    shown = {item['id'] for item in [*new, *updated]}
    collected_ids = {entry['id'] for entry in collected}
    result['collected_existing'] = [workflow.item_of(rows) for gid,rows in current.items() if gid in collected_ids and gid not in shown and workflow.group_status(rows)!='ignored']
    render_report(conn, result, workflow)
    return result


def render_report(conn, result, workflow):
    new=result['new']; updated=result['updated']; collected=result['collected']
    summary=result['scan']; complete=result['complete']; inventory=result['site_inventory']
    ignored_count=result['new_ignored_count']; decisions=result['classification_pending']
    access_errors=result['access_errors']; capture_errors=result['capture_errors']
    validation_errors=result['validation_errors']; fatal=result['fatal_error']
    def labels(item):
        row = conn.execute('SELECT * FROM notices WHERE id=?', (item['sources'][0]['id'],)).fetchone()
        site = c.site_for_notice(conn, row['id'])
        return workflow.rules()['source_labels'].get(site['id'], site.get('archive_label', site['name']))
    def escape(s): return str(s or '').replace('|', '\\|').replace('\n', ' ')
    def table(items):
        lines = ['| 日期 | 来源 | 公示 | 附件或链接 | 分类及状态 |', '|---|---|---|---|---|']
        for item in items:
            cloud = sum(l['kind'] == 'cloud' for l in item['links'])
            files = f"直接附件{len(item['attachments'])}份；云盘{cloud}个；普通链接{len(item['links'])-cloud}个"
            if any(s['error'] for s in item['sources']): files = '访问未完成，附件情况待核实'
            title = escape(item['title']); url = item['sources'][0]['url']
            local = f"；[本地档案](<{item['archive_dir']}>)" if item['archive_dir'] else ''
            state = {'archived':'已归档', 'selected':'采集未完成', 'pending':'待采集', 'pending_update':'更新待处理', 'dead':'已失效'}.get(item['status'], item['status'])
            lines.append(f"| {item['date'] or '日期待核'} | {labels(item)} | [{title}]({url}){local} | {files} | {item['category']}；{state} |")
        return lines
    saved = sum(r.get('complete', False) for r in collected) - len(validation_errors)
    ledger_preview = result.get('ledger') or {}
    refresh_preview = ledger_preview.get('refresh') or {}
    names = '、'.join(site['name'] for site in (result.get('selected_sites') or [])) or '未指定'
    lines = ['# 公示采集运行结果', '',
             f"- 运行编号：{result['run_id']}",
             f"- 检查时间：{result['generated_at']}",
             f"- 整体状态：{'完成' if complete else '未完整完成'}",
             f"- 本次范围：{names}",
             f"- 新增：{len(new)} 组；更新：{len(updated)} 组；本轮保存：{saved} 组",
             f"- 待采集：{result.get('pending_count', 0)} 组；访问异常：{len(access_errors)}；采集未完成：{len(capture_errors)}；核验异常：{len(validation_errors)}",
             f"- 已失效：{len(result.get('dead') or [])} 组（连续{c.DEAD_AFTER_ROUNDS}轮 404/410，已停止自动重试；恢复用 restore 台账编号，也兼容 12 位公告 ID）",
             f"- 公告台账：{refresh_preview.get('rows', '未写入')}{' 行' if refresh_preview.get('rows') else ''}；待确认删除：{len(ledger_preview.get('pending_delete') or [])} 组",
             '']
    if result.get('selected_sites'):
        lines.extend(['本次检查：' + names + '。', ''])
    if result.get('unselected_sites'):
        lines.extend(['本次未检查：' + '、'.join(result['unselected_sites']) + '；这些网站的既有档案和状态保留。', ''])
    if new: lines.extend(table(new)); lines.append('')
    if updated: lines.extend(['## 旧公示更新', ''] + table(updated) + [''])
    if result.get('collected_existing'): lines.extend(['## 本轮补充采集的已有公告', ''] + table(result['collected_existing']) + [''])
    if result.get('reactivated'):
        lines.extend(['## 重新上线', '', '这些公告此前从列表下线，本轮又出现了。它们仍是同一条公告（同一网址），但已单独记录，必要时另存副本。', ''])
        for entry in result['reactivated']:
            if entry.get('status') == 'ignored': note = '此前被忽略，未自动恢复采集'
            elif entry.get('copy'): note = '已另存一份独立副本，原档案保留'
            else: note = '内容未变，未重复保存'
            lines.append(f"- {escape(entry.get('title'))}（{escape(entry.get('site'))}；{note}）")
        lines.append('')
    if result.get('deactivated'):
        lines.extend(['## 本轮下线', '', f"- 共{len(result['deactivated'])}条从列表消失，本地档案保留；清单见状态库 notice_events 表。", ''])
    lines.extend(['## 检查范围与核验', ''])
    for site in summary.get('sites', []):
        lines.append(f"- {site['name']}：{site['pages']}页，{site['notices']}个网址，新增{site['new']}个网址；{'完整' if site['complete'] else '不完整'}。")
        if site.get('columns') and len(site['columns']) > 1:
            for column in site['columns']: lines.append(f"  - {column['label']}：{column['pages']}页，{column['notices']}个网址。")
    lines.extend([f"- 默认忽略的新公告：{ignored_count}组（持续隐藏）。",
                  f"- 访问异常：{len(access_errors)}项；采集未完成：{len(capture_errors)}组；文件核验异常：{len(validation_errors)}组。",
                  '- 云盘和普通正文链接仅记录，不自动进入。',
                  '- 本轮归档已自动核对文件哈希、截图PNG完整性与附件格式；不把机器核验等同于人工视觉审阅。',
                  '- 分类不明确的公告默认归入“其它”；采购、比价和已明确忽略的项目持续跳过。', ''])
    ledger = result.get('ledger') or {}
    refresh = ledger.get('refresh') or {}
    if refresh.get('written'):
        lines.extend(['## 公告台账', '', f"- 已写入 `公告台账.xlsx`，共{refresh.get('rows')}行；「是否次要 / 是否保留 / 备注」三列可改，其余列由程序重算。", ''])
    elif refresh.get('reason'):
        lines.extend(['## 公告台账', '', f"- 本轮未能写入：{refresh['reason']}。关掉表格后重新运行即可补上。", ''])
    for label, key in [('移入次要', 'moved_in'), ('移出次要', 'moved_out'), ('按台账恢复保留', 'restored'), ('按台账重新采集', 'reactivated')]:
        if ledger.get(key): lines.append(f"- {label}：{len(ledger[key])} 组。")
    if ledger.get('missing'): lines.append(f"- 存档目录缺失：{len(ledger['missing'])} 组，已在台账里标“缺失”。")
    if ledger.get('pending_delete'):
        lines.extend([f"- **待你确认删除：{len(ledger['pending_delete'])} 组**（不会自动删除；确认后运行 `python 公告采集/流程.py trash 台账编号`，全部处理用 `trash all`）：", ''])
        for item in ledger['pending_delete'][:40]:
            lines.append(f"  - 台账编号{item['no']}　{escape(item['title'])}")
        lines.append('')
    lines += ['## 本次所选网站的累计归档状态', '', '| 来源 | 公告组 | 已归档 | 忽略 | 已失效 | 尚待处理 |', '|---|---:|---:|---:|---:|---:|']
    for site in inventory:
        statuses = site['statuses']; archived = statuses.get('archived',0); ignored_count = statuses.get('ignored',0)
        dead_count = statuses.get('dead',0)
        lines.append(f"| {site['name']} | {site['groups']} | {archived} | {ignored_count} | {dead_count} | {site['groups']-archived-ignored_count-dead_count} |")
    lines.append('')
    if result.get('dead'):
        lines += ['## 已失效（不再自动重试）', '',
                  f'这些网址连续{c.DEAD_AFTER_ROUNDS}轮返回 404/410，已停止逐轮重试，本地档案不受影响。页面恢复后可用 restore 重新检查：', '']
        for item in result['dead']:
            reason = next((source['error'] for source in item['sources'] if source.get('error')), '页面已删除或网址变了')
            lines.append(f"- [{escape(item['title'])}]({item['sources'][0]['url']})（公告 ID {item['sources'][0]['id']}；恢复也可用台账编号）：{escape(reason)}")
        lines.append('')
    if access_errors or capture_errors or validation_errors or fatal:
        lines += ['## 异常项目', '']
        for error in [*access_errors, *capture_errors, *validation_errors]:
            title = error.get('title') or error.get('id') or error.get('url') or error.get('directory') or '未完成项目'
            details = error.get('errors', [error.get('error', '请重试')])
            messages = [str(e.get('error',e)) if isinstance(e,dict) else str(e) for e in details]
            lines.append('- ' + escape(title) + '：' + escape('；'.join(messages)))
        if fatal: lines.append('- ' + escape(fatal))
    pending = c.cache_path('运行报告.md')
    pending.write_text('\n'.join(lines), encoding='utf-8')
    pending.replace(c.HOME/'最新运行结果.md')
    c.save_state(conn, 'latest_result', result)
    return result


def refresh_report(conn, workflow):
    result = c.load_state(conn, 'latest_result')
    if result is None:
        before = {row['id']:dict(row) for row in conn.execute('SELECT * FROM notices')}
        return write_result(conn, before, {'run_id':'尚未运行','scan':{'complete':False,'sites':[],'detail_errors':[]}}, [], '', workflow, fatal='尚未执行新版完整采集，请运行 run.cmd。')
    sites=result.get('selected_sites')
    with c.site_scope([site['id'] for site in sites] if sites is not None else None):
        current = workflow.groups(conn, True)
        for key in ['new','updated','collected_existing']:
            result[key] = [workflow.item_of(current[item['id']]) for item in result.get(key,[]) if item['id'] in current and workflow.group_status(current[item['id']]) not in ('ignored','dead')]
        result['pending_count'] = sum(workflow.group_status(rows) not in ('archived','ignored','dead') for rows in current.values())
        result['dead'] = [workflow.item_of(rows) for rows in current.values() if workflow.group_status(rows) == 'dead']
        result['dead_count'] = len(result['dead'])
        # 忽略或恢复之后，报告里的异常项、归档统计和整体状态要跟着变，不能停留在上一轮快照。
        for key in ['capture_errors','validation_errors']:
            result[key] = [entry for entry in result.get(key,[]) if entry.get('id') not in current or workflow.group_status(current[entry['id']])!='ignored']
        result['collected'] = [entry for entry in result.get('collected',[]) if entry.get('id') not in current or workflow.group_status(current[entry['id']])!='ignored']
        inventory = []
        for site in c.active_sites():
            site_groups = [rows for rows in current.values() if any(conn.execute('SELECT 1 FROM locations WHERE notice_id=? AND site_id=? AND active=1',(r['id'],site['id'])).fetchone() for r in rows)]
            counts = {}
            for rows in site_groups:
                status = workflow.group_status(rows); counts[status] = counts.get(status,0)+1
            inventory.append({'id':site['id'],'name':site['name'],'groups':len(site_groups),'statuses':counts})
        result['site_inventory'] = inventory
        result['complete'] = bool(result['scan'].get('complete')) and not (result.get('fatal_error') or result.get('access_errors') or result['capture_errors'] or result['validation_errors'])
        result['exit_code'] = 0 if result['complete'] else 2
        # ledger/report 分开执行时也要读最新台账结果，不能沿用 latest_result 里的旧快照。
        result['ledger'] = c.load_state(conn, 'last_ledger') or result.get('ledger') or {}
        return render_report(conn, result, workflow)
