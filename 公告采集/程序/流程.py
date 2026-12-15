"""分类采集入口：持久选择、跨栏目合并、平铺归档与已有资料整理。"""
from __future__ import annotations
import argparse
from collections import defaultdict, Counter
from datetime import datetime
import difflib
import json
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import urlsplit
import 采集 as c
import 台账 as L
from 版本 import VERSION


def rules():
    return json.loads(c.config_path('筛选规则.json').read_text(encoding='utf-8-sig'))


def norm(text):
    return re.sub(r'\s+', '', text).replace('（','(').replace('）',')')


def flag(row, key, default=0):
    """sqlite3.Row 与 dict 混用时的安全取值；旧库缺列也不炸。"""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def site_label(site):
    return rules()['source_labels'].get(site['id'], site.get('archive_label', site['name']))


def parse_sites(text, sites):
    """接受菜单序号或稳定的网站ID；先验证完整输入，才开始工作。"""
    if not text.strip():
        return [site['id'] for site in sites]
    chosen=set()
    for token in re.split(r'[,，、\s]+', text.strip()):
        if not token:
            continue
        if token.isdecimal() and 1 <= int(token) <= len(sites):
            chosen.add(sites[int(token)-1]['id'])
        elif token in {site['id'] for site in sites}:
            chosen.add(token)
        else:
            raise ValueError(f'“{token}”不是可选网站。请输入1到{len(sites)}之间的序号，多选用逗号隔开。')
    if not chosen:
        raise ValueError('没有读到网站序号，请重新输入；直接回车可以选择全部。')
    return [site['id'] for site in sites if site['id'] in chosen]


def choose_sites(selection=None, all_sites=False):
    sites=[site for site in c.config()['sites'] if site.get('enabled', True)]
    if not sites:
        raise ValueError('目前没有启用的网站，请先在网站配置中启用至少一个网站。')
    if selection is not None:
        chosen=parse_sites(selection, sites)
    elif all_sites:
        chosen=[site['id'] for site in sites]
    else:
        print('\n这次想收集哪些网站的公告？', flush=True)
        for index, site in enumerate(sites, 1):
            print(f'  {index}. {site_label(site)}', flush=True)
        print('输入一个序号即可；多选例如 1,3（中文逗号也可以）。直接回车默认全部。', flush=True)
        if sys.stdin is not None and sys.stdin.isatty():
            while True:
                try:
                    chosen=parse_sites(input('请选择：'), sites)
                    break
                except ValueError as exc:
                    print(str(exc), flush=True)
                except EOFError:
                    print('\n没有收到输入，按默认选择全部网站。', flush=True)
                    chosen=[site['id'] for site in sites]
                    break
        else:
            print('当前没有交互输入，按默认选择全部网站；也可用 --sites 指定范围。', flush=True)
            chosen=[site['id'] for site in sites]
    print('\n本次会检查：'+'、'.join(site_label(site) for site in sites if site['id'] in chosen)+'。', flush=True)
    return chosen


def init(conn):
    columns = {r[1] for r in conn.execute('PRAGMA table_info(notices)')}
    additions = {'group_id':'TEXT','category':"TEXT DEFAULT '其它'",'filter_action':"TEXT DEFAULT 'ask'",'filter_reason':'TEXT','manual_selected':'INTEGER NOT NULL DEFAULT 0','decision_source':'TEXT'}
    for column, declaration in additions.items():
        if column not in columns:
            conn.execute(f'ALTER TABLE notices ADD COLUMN {column} {declaration}')
    conn.execute('UPDATE notices SET group_id=id WHERE group_id IS NULL')
    conn.execute('CREATE INDEX IF NOT EXISTS group_idx ON notices(group_id)')
    conn.commit()


def import_checks(conn, path=None):
    path = Path(path or c.HOME / '最新待选清单.md')
    checks=[]
    if path.is_file():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            match=re.match(r'^(?:##\s+(?:\[[ xX]\]\s*)?|-\s+\[[ xX]\]\s*)([a-f0-9]{12})\b',line)
            if match and re.search(r'√|✓|✔|☑|✅|\[[xX]\]',line):
                checks.append({'id':match.group(1),'line':line})
    for item in checks:
        row=conn.execute('SELECT * FROM notices WHERE id=?',(item['id'],)).fetchone()
        if row and c.notice_in_scope(conn,row['id']) and not row['manual_selected']:
            conn.execute('UPDATE notices SET manual_selected=1,decision_source=? WHERE id=?',('manual_check',row['id']))
            conn.execute('INSERT INTO decisions(notice_id,action,at,note) VALUES(?,?,?,?)',(row['id'],'manual_check',c.now(),item['line']))
    conn.commit()
    if checks:
        c.save_state(conn,'last_imported_checks',checks)
    return checks


def classify(title, body=''):
    rule=rules()
    excluded=[p for p in rule['exclude_title_patterns'] if re.search(p,title,re.I)]
    if excluded:
        return '其它','ignore','标题命中排除词：'+'、'.join(excluded)
    admission=[p for p in rule['admissions_title_patterns'] if re.search(p,title,re.I)]
    awards=[p for p in rule['awards_title_patterns'] if re.search(p,title,re.I)]
    if admission and awards:
        return '其它','collect','同时命中招生与评奖，按用户要求归入其它'
    if admission:
        return '招生和升学','collect','标题命中：'+ '、'.join(admission)
    if awards:
        return '评奖和项目','collect','标题命中：'+ '、'.join(awards)
    # Only precise admissions phrases may use body context. Generic words never trigger capture.
    if ('考核' in title or '资格审核' in title) and re.search(r'(硕士|博士|研究生).{0,12}招生',norm(body)):
        return '招生和升学','collect','标题审核/考核且正文明确研究生招生'
    return '其它','collect','未命中明确分类，按用户要求默认采集到其它'


def regroup(conn):
    buckets=defaultdict(list)
    for row in conn.execute('SELECT * FROM notices ORDER BY id').fetchall():
        detail=json.loads(row['details_json']) if row['details_json'] else None
        content_key=detail.get('fingerprint',row['fingerprint']) if detail and detail.get('body_text_is_placeholder') else (norm(detail['body_text']) if detail else None)
        key=(urlsplit(row['url']).netloc,norm(row['title']),row['published'],content_key) if detail and not row['detail_error'] else ('unique',row['id'])
        buckets[key].append(row)
    for rows in buckets.values():
        # Stable leader, independent of list order, category, or the user's chosen alias.
        group_id=min(r['id'] for r in rows)
        category, action, reason=classify(rows[0]['title'],json.loads(rows[0]['details_json'])['body_text'] if rows[0]['details_json'] else '')
        manually_selected=any(r['manual_selected'] for r in rows)
        ignored=any(r['status']=='ignored' for r in rows)
        for row in rows:
            conn.execute('UPDATE notices SET group_id=?,category=?,filter_action=?,filter_reason=? WHERE id=?',(group_id,category,action,reason,row['id']))
            if ignored and not manually_selected and row['status']!='ignored':
                conn.execute("UPDATE notices SET status='ignored',decision_source='group_ignore' WHERE id=?",(row['id'],))
    conn.commit()
    return len(buckets)


def groups(conn, include_ignored=False):
    active=set(c.enabled_ids())
    all_rows=conn.execute('SELECT DISTINCT n.* FROM notices n JOIN locations l ON n.id=l.notice_id WHERE l.active=1 ORDER BY COALESCE(n.published,\'\') DESC,n.title').fetchall()
    result={}
    for row in all_rows:
        site_ids={r[0] for r in conn.execute('SELECT site_id FROM locations WHERE notice_id=?',(row['id'],))}
        if not (site_ids & active):continue
        result.setdefault(row['group_id'] or row['id'],[]).append(row)
    return {k:v for k,v in result.items() if include_ignored or not any(r['status']=='ignored' for r in v)}


def representative(rows):
    return sorted(rows,key=lambda r:(r['id']!=r['group_id'],r['id']))[0]


def union_detail(rows):
    attachments,links,images={},{},{}
    for row in rows:
        d=json.loads(row['details_json']) if row['details_json'] else {}
        for key, target in [('attachments',attachments),('links',links),('images',images)]:
            for item in d.get(key,[]):
                copy=dict(item); copy.setdefault('source_notices',[])
                if item['url'] not in target:target[item['url']]=copy
                target[item['url']]['source_notices'].append(row['url'])
    return {'attachments':list(attachments.values()),'links':list(links.values()),'images':list(images.values())}


def group_status(rows):
    if any(r['status']=='ignored' for r in rows):return 'ignored'
    if all(r['status']=='archived' for r in rows):return 'archived'
    if any(r['status']=='selected' for r in rows):return 'selected'
    if any(r['status']=='pending_update' for r in rows):return 'pending_update'
    if all(r['status']=='dead' for r in rows):return 'dead'
    return 'pending'


def item_of(rows):
    row=representative(rows);union=union_detail(rows)
    return {'id':row['group_id'],'title':row['title'],'date':row['published'],'category':row['category'],'action':row['filter_action'],'reason':row['filter_reason'],'status':group_status(rows),'manually_selected':any(r['manual_selected'] for r in rows),'sources':[{'id':r['id'],'url':r['url'],'error':r['detail_error']} for r in rows],**union,'archive_dir':next((r['archive_dir'] for r in rows if r['archive_dir']),None)}


def apply_rules(conn):
    for group_id, rows in groups(conn,include_ignored=True).items():
        manual=any(r['manual_selected'] for r in rows)
        row=representative(rows)
        if any(r['status']=='ignored' for r in rows) and not manual:continue
        if row['filter_action']=='ignore' and not manual:
            for r in rows:
                if r['status']!='ignored':
                    conn.execute("UPDATE notices SET status='ignored',decision_source='rule',decision_note=? WHERE id=?",(row['filter_reason'],r['id']))
                    conn.execute('INSERT INTO decisions(notice_id,action,at,note) VALUES(?,?,?,?)',(r['id'],'ignore',c.now(),'用户批准的采购/比价排除规则'))
            continue
        if manual or row['filter_action']=='collect':
            for r in rows:
                if r['status']=='archived' or r['detail_error'] or not r['details_json']:continue
                source='manual_check' if manual else 'rule'
                conn.execute("UPDATE notices SET status='selected',approval_at=?,approved_fingerprint=fingerprint,decision_source=?,decision_note=? WHERE id=?",(c.now(),source,'用户已勾选' if manual else row['filter_reason'],r['id']))
    conn.commit()


def report(conn, run_id=None, scan_summary=None):
    init(conn);regroup(conn)
    all_groups=groups(conn)
    pending=[item_of(rows) for rows in all_groups.values() if group_status(rows) not in ('archived','dead')]
    dead=[item_of(rows) for rows in all_groups.values() if group_status(rows)=='dead']
    if scan_summary is None:
        prev=conn.execute('SELECT summary_json FROM runs WHERE summary_json IS NOT NULL ORDER BY started_at DESC LIMIT 1').fetchone()
        scan_summary=json.loads(prev[0]) if prev else None
    latest=[]
    for site in c.active_sites():
        current=[]
        for rows in all_groups.values():
            if any(conn.execute('SELECT 1 FROM locations WHERE notice_id=? AND site_id=? AND active=1',(r['id'],site['id'])).fetchone() for r in rows):current.append(item_of(rows))
        date=max((i['date'] or '' for i in current),default='')
        latest.append({'site':site['id'],'name':site['name'],'date':date,'items':[i for i in current if i['date']==date]})
    data={'run_id':run_id or datetime.now(c.ZONE).strftime('%Y%m%d_%H%M%S_%f'),'generated_at':c.now(),'scan':scan_summary,'pending_count':len(pending),'dead':dead,'latest':latest,'pending':pending,'group_count':len(groups(conn,True)),'url_count':conn.execute('SELECT count(*) FROM notices').fetchone()[0]}
    return data


def root_checked(path):
    root=c.HOME.parent.resolve();path=Path(path).resolve()
    if path==root or root not in path.parents:raise ValueError('文件路径超出归档目录：'+str(path))
    return path


def destination(row, conn):
    site=c.site_for_notice(conn,row['id'])
    label=rules()['source_labels'].get(site['id'],site.get('archive_label',site['name']))
    prefix=row['published'][2:].replace('-','') if row['published'] else '日期待核'
    # Keep the full notice title, sanitizing only characters disallowed by Windows.
    name=c.safe_name(prefix+' '+label+' '+row['title'],190)
    if flag(row,'reappear_pending'):
        # 下线后又上线：另存一份独立副本，不能落在首次归档的目录里覆盖原件。
        stamp=datetime.now(c.ZONE).strftime('%Y%m%d%H%M')
        name=c.safe_name(name[:150]+'（重新上线'+stamp+'）',190)
    return root_checked(c.HOME.parent/row['category']/name)


def move_files(source,target,ledger):
    source=root_checked(source);target=root_checked(target)
    if source==target:return
    if source in target.parents or target in source.parents:raise ValueError('源和目标不能嵌套')
    target.mkdir(parents=True,exist_ok=True)
    for file in list(source.rglob('*')):
        if not file.is_file():continue
        file=root_checked(file); dest=root_checked(target/file.name)
        sha=c.digest(file.read_bytes())
        if dest.exists():
            # Preserve each pre-existing file; downloads deduplicate bytes separately.
            dest=target/(dest.stem+'_原存_'+sha[:8]+dest.suffix)
            if dest.exists():dest=target/(dest.stem+'_'+datetime.now().strftime('%H%M%S%f')+dest.suffix)
        file.rename(dest)
        assert c.digest(dest.read_bytes())==sha
        ledger.append({'from':str(file),'to':str(dest),'sha256':sha})
    for folder in sorted(source.rglob('*'),key=lambda x:len(x.parts),reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):folder.rmdir()
    if not any(source.iterdir()):source.rmdir()


def organize(conn):
    ledger=[]; root=c.HOME.parent
    for category in ('招生和升学','评奖和项目','其它'):
        base=root/category
        if not base.is_dir():continue
        for meta in base.glob('*/采集记录.json'):
            data=json.loads(meta.read_text(encoding='utf-8-sig'))
            row=conn.execute('SELECT * FROM notices WHERE url=?',(data.get('source_url'),)).fetchone()
            if row and c.notice_in_scope(conn,row['id']):
                conn.execute('UPDATE notices SET archive_dir=? WHERE group_id=?',(str(meta.parent),row['group_id']))
    conn.commit()
    # Exact recorded URLs recover renamed folders without guessing identities.
    for directory in list(root.iterdir()):
        if not directory.is_dir() or directory.name in ('公告采集','招生和升学','评奖和项目','其它'):continue
        records=list(directory.rglob('采集记录.json'))
        if records:
            record=json.loads(records[0].read_text(encoding='utf-8-sig'))
            row=conn.execute('SELECT * FROM notices WHERE url=?',(record.get('source_url'),)).fetchone()
            if row and not c.notice_in_scope(conn,row['id']):continue
            if row:
                leader=representative(groups(conn,True)[row['group_id']]);target=destination(leader,conn)
                move_files(directory,target,ledger)
                conn.execute('UPDATE notices SET archive_dir=? WHERE group_id=?',(str(target),row['group_id']))
                meta=target/'采集记录.json'
                if meta.is_file():
                    data=json.loads(meta.read_text(encoding='utf-8-sig'));data['category']=leader['category'];data['organized_at']=c.now()
                    if isinstance(data.get('screenshot'),dict):data['screenshot']['path']=str(target/next((f.name for f in target.glob('网页全页截图.*')), '网页全页截图.png'))
                    c.write_json(meta,data)
                c.save_state(conn,'last_organization',ledger)
                continue
        # 无法确认来源的原存资料留到检查全部网站或专门整理时处理。
        if c._selected_site_ids is not None and set(c.enabled_ids()) != {s['id'] for s in c.config()['sites'] if s.get('enabled',True)}:continue
        # User's original manually saved folders: known naming and inspected source evidence.
        manual_folders=list(directory.iterdir()) if directory.name=='没有我们的' else [directory]
        for folder in manual_folders:
            if not folder.is_dir():continue
            match=re.match(r'^(\d{6})\s+(.*)',folder.name)
            if not match:continue
            date,title=match.groups();source='来源待核';row=None
            if '仪器' in title or '仪光' in title:
                source='仪器学院官网'
                candidates=conn.execute("SELECT DISTINCT n.* FROM notices n JOIN locations l ON n.id=l.notice_id WHERE l.site_id='yqgdxy' AND replace(substr(n.published,3),'-','')=?",(date,)).fetchall()
                if '三好学生' in title:candidates=[r for r in candidates if '三好学生' in r['title']]
                if candidates:
                    candidate=max(candidates,key=lambda r:difflib.SequenceMatcher(None,norm(title),norm(r['title'])).ratio())
                    if difflib.SequenceMatcher(None,norm(title),norm(candidate['title'])).ratio()>.68 or ('三好学生' in title and '三好学生' in candidate['title']):row=candidate
            elif '线下公示' in title or '浙江省高等教育' in title:
                source='国新院线下公示'
            elif title.startswith('国新院'):
                source='国新院官网研究生栏'
            if row:
                leader=representative(groups(conn,True)[row['group_id']]);target=destination(leader,conn)
            else:
                for prefix in ['国新院线下公示 ','国新院']:
                    if title.startswith(prefix):title=title[len(prefix):].strip();break
                category=classify(title)[0]
                if category=='其它' and ('学业奖学金' in title or '教学改革' in title):category='评奖和项目'
                target=root_checked(root/category/c.safe_name(date+' '+source+' '+title,190))
            move_files(folder,target,ledger)
            c.save_state(conn,'last_organization',ledger)
            c.write_json(target/'原存资料说明.json',{'source':source,'original_folder':str(folder),'organized_at':c.now(),'note':'保留原存文件及日期；原有“没有我们的”标记已保留在原目录记录中。网址未知时不推断。'})
        if directory.exists() and directory.name=='没有我们的' and not any(directory.iterdir()):directory.rmdir()
    conn.commit()
    if ledger:c.save_state(conn,'last_organization',ledger)
    for category in ('招生和升学','评奖和项目','其它'):(root/category).mkdir(exist_ok=True)
    return ledger


def put_file(folder,name,raw,keep_old=True):
    path=folder/name
    if keep_old and path.exists() and c.digest(path.read_bytes())!=c.digest(raw):
        old=path.with_name(path.stem+'_旧版_'+c.digest(path.read_bytes())[:8]+path.suffix)
        if not old.exists():shutil.copy2(path,old)
    path.write_bytes(raw)
    return path


def collect_groups(conn, selected_ids=None):
    chosen=[]
    for gid,rows in groups(conn).items():
        if selected_ids is not None and gid not in selected_ids:continue
        status=group_status(rows)
        reappear=any(flag(r,'reappear_pending') for r in rows)
        if status=='archived' and not reappear:continue
        if status!='archived' and not any(r['status']=='selected' for r in rows):continue
        chosen.append((gid,rows))
    jobs=[]; prepared=[]; failures=[]
    for n,(gid,rows) in enumerate(chosen,1):
        leader=representative(rows); folder=destination(leader,conn);folder.mkdir(parents=True,exist_ok=True)
        print(f"\n正在保存第{n}/{len(chosen)}组：{leader['title']}" + ("（下线后重新上线，另存副本）" if flag(leader,'reappear_pending') else ''),flush=True)
        errors=[]; fresh=[]
        for row in rows:
            try:
                detail=c.inspect_one(dict(row),c.site_for_notice(conn,row['id']))
                # Rule-based approvals remain valid only in their approved category.
                if detail['fingerprint']!=row['fingerprint']:
                    category,action,_=classify(detail['title'],detail['body_text'])
                    if not row['manual_selected'] and (action!='collect' or category!=row['category']):raise ValueError('内容已变且不再符合已批准分类，留待确认')
                    c.update_detail(conn,row,detail)
                fresh.append((row,detail))
            except Exception as exc:errors.append({'url':row['url'],'error':str(exc)})
        if not fresh:
            print('这篇正文暂时读不到，已记为未完成；继续处理下一篇。',flush=True)
            failures.append({'id':gid,'title':leader['title'],'complete':False,'errors':errors});continue
        # All aliases must still have identical bodies. Divergence requires another review.
        if len({norm(d['body_text']) for _,d in fresh})>1:
            failures.append({'id':gid,'title':leader['title'],'complete':False,'errors':[{'error':'重复来源正文已分化，需要重新审核'}]});continue
        meta=folder/'采集记录.json'
        previous=json.loads(meta.read_text(encoding='utf-8-sig')) if meta.exists() else {}
        previous_sources={(s['url'],s['fingerprint']) for s in previous.get('sources',[]) if s.get('fingerprint')}
        current_sources={(row['url'],d['fingerprint']) for row,d in fresh}
        version_changed=bool(previous) and previous_sources!=current_sources
        sources=[];atts={};links={};images={}
        for i,(row,d) in enumerate(fresh):
            locations=[dict(loc) for loc in conn.execute('SELECT site_id,page_url,list_title,list_date FROM locations WHERE notice_id=?',(row['id'],))]
            sources.append({'id':row['id'],'url':row['url'],'final_url':d['final_url'],'fingerprint':d['fingerprint'],'locations':locations})
            put_file(folder,'网页原始源码.html' if i==0 else '网页原始源码_来源'+str(i+1)+'.html',c.cache_path(row['id']+'.html').read_bytes(),keep_old=version_changed)
            for key,target in [('attachments',atts),('links',links),('images',images)]:
                for v in d[key]:target.setdefault(v['url'],dict(v,source_notice=row['url']))
        put_file(folder,'正文.txt',('\ufeff'+fresh[0][1]['body_text']).encode('utf-8'),keep_old=version_changed)
        put_file(folder,'来源网页.url',('[InternetShortcut]\nURL='+sources[0]['url']+'\n').encode('utf-8'),keep_old=version_changed)
        c.write_json(folder/'全部来源.json',sources)
        c.write_json(folder/'附件与链接.json',{'attachments':list(atts.values()),'links':list(links.values()),'images':list(images.values()),'cloud_policy':'仅记录，不进入云盘或普通正文链接'})
        print(f"正文已保存。发现{len(atts)}个直接附件、{sum(link['kind']=='cloud' for link in links.values())}个云盘链接；云盘只记录地址。",flush=True)
        downloads=[]
        hash_paths={c.digest(p.read_bytes()):p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in ('.pdf','.zip','.rar','.xls','.xlsx','.doc','.docx','.ppt','.pptx')}
        for attachment_number,a in enumerate(atts.values(),1):
            print(f"  正在下载附件{attachment_number}/{len(atts)}：{a.get('text') or '网页中的附件'}",flush=True)
            try:
                raw,headers,final_url=c.get(a['url'],referer=a['source_notice'])
                filename=c.attachment_filename(a,headers)
                content_type=next((v for k,v in headers.items() if k.lower()=='content-type'),'').lower()
                if not raw or 'text/html' in content_type or raw.lstrip()[:40].lower().startswith((b'<html',b'<!doctype html')):raise ValueError('附件返回网页，未保存为文件')
                if filename.lower().endswith('.pdf') and not raw.startswith(b'%PDF-'):raise ValueError('PDF文件头错误')
                sha=c.digest(raw)
                if sha in hash_paths:path=hash_paths[sha]
                else:
                    path=folder/filename
                    if path.exists() and c.digest(path.read_bytes())!=sha:path=path.with_name(path.stem+'_'+sha[:8]+path.suffix)
                    path.write_bytes(raw);hash_paths[sha]=path
                downloads.append({'filename':path.name,'source_url':a['url'],'source_notice':a['source_notice'],'final_url':final_url,'bytes':len(raw),'sha256':sha})
            except Exception as exc:
                errors.append({'url':a['url'],'error':str(exc)})
                print(f'  这个附件没能下载成功（{exc}），会在报告里注明，其他内容继续保存。',flush=True)
        shot=folder/'网页全页截图.png'
        if shot.exists() and version_changed:
            previous=folder/('网页全页截图_旧版_'+c.digest(shot.read_bytes())[:8]+'.png')
            if not previous.exists():shutil.copy2(shot,previous)
        jobs.append({'id':gid,'url':sources[0]['url'],'path':str(shot),'expectedTitle':fresh[0][1]['title']})
        prepared.append({'id':gid,'leader':dict(leader),'folder':folder,'sources':sources,'downloads':downloads,'errors':errors,'fresh':fresh,'version_changed':version_changed})
        print(f'正文和附件已处理完{n}/{len(chosen)}组；接下来还会保存网页全页截图。',flush=True)
    # Small batches save progress even if a later browser task fails.
    for offset in range(0,len(jobs),8):
        batch=jobs[offset:offset+8]
        print(f'\n现在在后台打开网页截图：本批{len(batch)}篇，总进度{offset}/{len(jobs)}。加载图片和长页面需要一点时间。',flush=True)
        try:shots=c.screenshot(batch)
        except Exception as exc:shots=[{'id':j['id'],'error':str(exc)} for j in batch]
        shot_map={s['id']:s for s in shots}
        for work in prepared[offset:offset+8]:
            shot=shot_map.get(work['id'],{'error':'截图未返回'})
            if shot.get('error'):work['errors'].append({'step':'screenshot','error':shot['error']})
            folder=work['folder'];meta=folder/'采集记录.json'
            if meta.exists() and work['version_changed']:
                old=folder/('采集记录_旧版_'+c.digest(meta.read_bytes())[:8]+'.json')
                if not old.exists():shutil.copy2(meta,old)
            files=[{'filename':f.name,'bytes':f.stat().st_size,'sha256':c.digest(f.read_bytes())} for f in sorted(folder.iterdir()) if f.is_file() and f.name!='采集记录.json']
            c.write_json(meta,{'schema_version':2,'notice_id':work['id'],'title':work['leader']['title'],'category':work['leader']['category'],'source_url':work['sources'][0]['url'],'sources':work['sources'],'published_on_list':work['leader']['published'],'collected_at':c.now(),'complete':not work['errors'],'downloads':work['downloads'],'screenshot':shot,'errors':work['errors'],'files':files})
            for row,detail in work['fresh']:
                conn.execute('UPDATE notices SET status=?,archive_dir=?,archived_fingerprint=?,archived_attachment_fingerprint=?,approved_fingerprint=?,reappear_pending=0 WHERE id=?',('archived' if not work['errors'] else 'selected',str(folder),detail['fingerprint'],detail.get('attachment_fingerprint'),detail['fingerprint'],row['id']))
            conn.commit()
            failures.append({'id':work['id'],'title':work['leader']['title'],'complete':not work['errors'],'directory':str(folder),'attachment_links':len(work['downloads']),'distinct_files':len({d['sha256'] for d in work['downloads']}),'errors':work['errors']})
        print(f'截图和归档已处理{min(offset+8,len(jobs))}/{len(jobs)}篇；未成功的项目已记下，不会当作采集完成。',flush=True)
        c.save_state(conn,'last_collection',failures)
    c.save_state(conn,'last_collection',failures)
    return failures


def plan(conn):
    data=[item_of(rows) for rows in groups(conn,True).values()]
    c.save_state(conn,'last_plan',data)
    summary=Counter((i['category'],i['action']) for i in data)
    print(json.dumps({'groups':len(data),'classification':{str(k):v for k,v in summary.items()},'manual_groups':sum(i['manually_selected'] for i in data),'already_archived':sum(i['status']=='archived' for i in data)},ensure_ascii=False,indent=2))
    return data


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',nargs='?',default='run',choices=['run','scan','plan','organize','report','collect','select','ignore','restore','sites','check','ledger','trash','status','probe'])
    p.add_argument('ids',nargs='*')
    p.add_argument('--json',dest='as_json',action='store_true',help='以 JSON 输出（status/probe 便于 AI 读取）')
    scope=p.add_mutually_exclusive_group()
    scope.add_argument('--sites',help='本次网站序号或ID，多选用逗号隔开，例如1,3或xszx,h3i')
    scope.add_argument('--all',dest='all_sites',action='store_true',help='不询问，检查全部启用网站')
    args=p.parse_args()
    if args.command in ('run','scan'):
        try:
            chosen=choose_sites(args.sites,args.all_sites)
        except ValueError as exc:
            print('无法开始：'+str(exc),file=sys.stderr,flush=True)
            return 1
        except KeyboardInterrupt:
            print('\n已取消这次采集。',flush=True)
            return 1
        with c.site_scope(chosen):
            return execute(args)
    if args.sites is not None or args.all_sites:
        p.error('--sites 和 --all 只用于 run 或 scan')
    return execute(args)


def _print_ledger_pre(pre):
    read=pre.get('read') or {}
    if read.get('read'):
        print(f"公告台账已读取：{read.get('changes',0)} 处改动生效。",flush=True)
    for message in read.get('warnings') or []:
        print('  台账格式提醒：'+message,flush=True)
    if pre.get('moved_in'): print(f"  移入次要：{len(pre['moved_in'])} 组。",flush=True)
    if pre.get('moved_out'): print(f"  移出次要：{len(pre['moved_out'])} 组。",flush=True)
    if pre.get('restored'): print(f"  恢复保留：{len(pre['restored'])} 组。",flush=True)
    if pre.get('reactivated'): print(f"  重新采集：{len(pre['reactivated'])} 组（存档已不在）。",flush=True)
    if pre.get('missing'): print(f"  存档缺失：{len(pre['missing'])} 组，已标记。",flush=True)
    if pre.get('pending_delete'):
        print(f"  待你确认删除：{len(pre['pending_delete'])} 组（不会自动删，确认后运行 trash 命令）。",flush=True)
    for message in pre.get('errors') or []:
        print('  台账提醒：'+message,flush=True)


def execute(args):
    conn=c.connect();init(conn)
    try:
        if args.command=='check':
            from 运行支持 import discover_runtime
            discover_runtime(c.HOME)
            print(f'本机运行环境检查通过（Python {sys.version.split()[0]}）；无需手动填写软件路径。',flush=True)
            reach=c.reachable()
            if reach:
                for item in reach:
                    print(f"  网络预检：{item['name']}　{'可访问' if item['ok'] else '失败——' + item['error']}",flush=True)
                if not any(item['ok'] for item in reach):
                    print('所有网站都连不上，判定为网络不可用。请检查网络、代理或系统时间后重试；未关闭证书校验。',file=sys.stderr,flush=True)
                    return 2
            return 0
        if args.command=='status':
            from 状态 import build,render
            data=build(conn,sys.modules[__name__],VERSION)
            print(json.dumps(data,ensure_ascii=False,indent=2) if args.as_json else render(data))
            return 0
        if args.command=='probe':
            if not args.ids:
                print('用法：python 公告采集/流程.py probe <栏目网址>',file=sys.stderr,flush=True)
                return 1
            try:
                data=c.probe_page(args.ids[0])
            except Exception as exc:
                print('探测失败：'+c.explain_error(exc),file=sys.stderr,flush=True)
                return 2
            print(json.dumps(data,ensure_ascii=False,indent=2))
            return 0
        if args.command in ('run','scan'):
            from 运行支持 import backup, discover_runtime
            from 自动结果 import write_result
            before={r['id']:dict(r) for r in conn.execute('SELECT * FROM notices')}
            job_id=datetime.now(c.ZONE).strftime('%Y%m%d_%H%M%S_%f')
            print(f'\n公示采集 v{VERSION}：先备份现有程序和记录，再检查运行环境（Python {sys.version.split()[0]}）。',flush=True)
            backup_path=backup(c.HOME,conn,job_id)
            print('备份已保存。现在确认网页截图工具能否使用……',flush=True)
            try:
                discover_runtime(c.HOME)
                print('运行环境准备好了，开始逐个网站查找公告。',flush=True)
                checks=import_checks(conn);regroup(conn)
                # 台账前置：读用户填写的三列，先把“不保留”“次要”和目录漂移处理完，再开始扫描。
                try:
                    ledger_pre=L.preflight(conn,sys.modules[__name__])
                except Exception as exc:
                    ledger_pre={'read':{'read':False,'changes':0,'warnings':[str(exc)]},'moved_in':[],'moved_out':[],
                                'restored':[],'reactivated':[],'missing':[],'pending_delete':[],'errors':[f'台账前置失败：{exc}']}
                    print(f'台账前置没能完成（{exc}），本轮先按原状态继续。',flush=True)
                else:
                    _print_ledger_pre(ledger_pre)
                c.export_report=report
                # 网络预检：全部不通时直接生成失败报告，不再逐页重试拖时间。
                reach=c.reachable()
                if reach and not any(item['ok'] for item in reach):
                    for item in reach:
                        print(f"  {item['name']}：{item['error']}",flush=True)
                    print('所有网站都连不上，判定为网络不可用；本轮不扫描，直接记录失败原因。',flush=True)
                    scan={'run_id':job_id,'scan':{'sites':[],'complete':False,
                            'detail_errors':[{'url':item['url'],'error':item['error']} for item in reach]}}
                    try:
                        ledger_post=L.refresh(conn,sys.modules[__name__],None)
                    except Exception as exc:
                        ledger_post={'written':False,'reason':str(exc)}
                    c.save_state(conn,'last_ledger',{**ledger_pre,'refresh':ledger_post})
                    outcome=write_result(conn,before,scan,[],backup_path,sys.modules[__name__],
                                         fatal='网络不可用：预检时所有网站都无法访问，本轮没有扫描任何页面。请检查网络、代理或系统时间后重试。')
                    print(f"报告已更新：{c.HOME/'最新运行结果.md'}；本轮未检查任何网站。",flush=True)
                    return outcome['exit_code']
                if any(not item['ok'] for item in reach):
                    print('网络预检有个别网站失败，仍会继续尝试：'+'、'.join(item['name'] for item in reach if not item['ok']),flush=True)
                scan=c.scan(conn)
                regroup(conn);apply_rules(conn);organize(conn)
                count=sum(group_status(rows) not in ('archived','ignored') and any(r['status']=='selected' for r in rows) for rows in groups(conn).values())
                if count:
                    print(f'\n重复公告已合并。这次有{count}组需要保存或补全；已完整保存且内容未变的会跳过。',flush=True)
                else:
                    print('\n目前没有可以开始保存的新内容或补采项目，接下来汇总检查结果。',flush=True)
                results=collect_groups(conn)
                print('\n保存步骤结束，最后核对截图是否完整、附件是否损坏，再更新本次报告。',flush=True)
                regroup(conn)
                try:
                    ledger_post=L.refresh(conn,sys.modules[__name__],None)
                except Exception as exc:
                    ledger_post={'written':False,'reason':str(exc)}
                    print(f'公告台账没能写入（{exc}）；如果是被 Excel 占用，关掉表格后下次运行会自动补上。',flush=True)
                c.save_state(conn,'last_ledger',{**ledger_pre,'refresh':ledger_post})
                outcome=write_result(conn,before,scan,results,backup_path,sys.modules[__name__])
                data=report(conn)
            except Exception as exc:
                scan={'run_id':job_id,'scan':{'sites':[],'complete':False,'detail_errors':[]}}
                outcome=write_result(conn,before,scan,[],backup_path,sys.modules[__name__],fatal=str(exc))
                print('运行未完成：'+str(exc),file=sys.stderr,flush=True)
                return outcome['exit_code']
            saved=sum(r['complete'] for r in results)-len(outcome['validation_errors'])
            print(f"\n这轮检查结束了：完整保存{saved}组公告，发现{len(outcome['new'])}组新公告、{len(outcome['updated'])}组内容更新。",flush=True)
            if not outcome['complete']:
                print(f"还有未完成的项目：访问异常{len(outcome['access_errors'])}项、采集未完成{len(outcome['capture_errors'])}组、文件核验异常{len(outcome['validation_errors'])}组。原因已写进报告，下次运行对应网站时会重试。",flush=True)
            print(f"报告已更新，打开这里查看详情：{c.HOME/'最新运行结果.md'}",flush=True)
            return outcome['exit_code']
        checks=import_checks(conn);regroup(conn)
        if args.command=='plan':apply_rules(conn);plan(conn)
        elif args.command=='organize':print(json.dumps({'moved_files':len(organize(conn))},ensure_ascii=False))
        elif args.command=='ledger':
            L.preflight(conn,sys.modules[__name__])
            print(json.dumps(L.refresh(conn,sys.modules[__name__],None),ensure_ascii=False))
        elif args.command=='trash':
            moved=L.trash(conn,args.ids)
            print(json.dumps({'moved':len(moved),'items':moved},ensure_ascii=False,indent=2))
        elif args.command=='report':
            from 自动结果 import refresh_report
            refresh_report(conn,sys.modules[__name__])
        elif args.command=='sites':print(json.dumps(c.config(),ensure_ascii=False,indent=2))
        else:
            requested=c.resolve(conn,args.ids);ids={r['group_id'] for r in requested}
            if args.command=='collect':collect_groups(conn,ids)
            else:
                rows=[r for gid,members in groups(conn,True).items() if gid in ids for r in members]
                if args.command=='select':
                    for r in rows:conn.execute('UPDATE notices SET manual_selected=1 WHERE id=?',(r['id'],))
                    conn.commit()
                elif args.command=='ignore':
                    for r in rows:conn.execute('UPDATE notices SET manual_selected=0 WHERE id=?',(r['id'],))
                    conn.commit()
                c.decide(conn,args.command,rows)
            from 自动结果 import refresh_report
            refresh_report(conn,sys.modules[__name__])
    finally:conn.close()


if __name__=='__main__':
    from 运行支持 import run_lock, temporary_work
    try:
        with run_lock(c.HOME), temporary_work(c):sys.exit(main())
    except Exception as exc:
        print('运行失败：'+str(exc),file=sys.stderr,flush=True)
        sys.exit(1)
