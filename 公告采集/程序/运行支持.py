"""本地运行环境发现、进程锁和启动前备份；仅使用 Python 标准库。"""
from contextlib import contextmanager, closing
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile


def discover_runtime(home):
    home = Path(home)
    path = home / '配置' / '运行环境.json'
    original = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    result = dict(original, python=sys.executable)
    roots = [Path(sys.executable).parent.parent]
    apps = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'WindowsApps'
    if apps.exists():
        roots.extend(p / 'dependencies' for p in sorted(apps.glob('OpenAI.CodexPrimaryRuntime.*'), key=lambda p: p.stat().st_mtime, reverse=True))
    nodes = [original.get('node'), shutil.which('node')]
    nodes.extend(str(root / 'node/bin/node.exe') for root in roots)
    node = next((str(Path(p)) for p in nodes if p and Path(p).is_file()), None)
    playwrights = [original.get('playwright')]
    if node:
        playwrights.extend([str(Path(node).parent.parent / 'node_modules/playwright'), str(Path(node).parent / 'node_modules/playwright')])
    playwrights.extend(str(root / 'node/node_modules/playwright') for root in roots)
    # npm 全局安装的 playwright（无头截图常用这种方式），node 升级或运行时组件更新后仍可用。
    for env in ['APPDATA', 'LOCALAPPDATA']:
        base = os.environ.get(env)
        if base:
            playwrights.extend([str(Path(base) / 'npm/node_modules/playwright'), str(Path(base) / 'npm/node_modules/@playwright/test')])
    playwright = next((str(Path(p)) for p in playwrights if p and (Path(p) / 'package.json').is_file()), None)
    browsers = [original.get('browser_executable')]
    for env in ['ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA']:
        base = Path(os.environ.get(env, 'C:/Program Files'))
        browsers.extend(str(base / p) for p in ['Google/Chrome/Application/chrome.exe', 'Microsoft/Edge/Application/msedge.exe'])
    browser = next((str(Path(p)) for p in browsers if p and Path(p).is_file()), None)
    if not node or not playwright or not browser:
        # 分项报错：三个组件缺哪个说哪个，避免只看到一句笼统的“不完整”。
        missing = []
        if not node:
            missing.append('Node.js（node.exe；装好后确认 node -v 能输出）')
        if not playwright:
            missing.append('Playwright（npm install -g playwright；已有 Edge 时设置 PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 可跳过下载 Chromium）')
        if not browser:
            missing.append('Chrome 或 Edge（任装一个即可）')
        raise RuntimeError('截图运行环境不完整，缺少：\n  - ' + '\n  - '.join(missing) + '\n装好后重跑 check，程序会自动把路径写进运行环境.json。')
    # Check compatibility, rather than merely accepting paths left by an app update.
    probe = subprocess.run([node, '-e', 'require(process.argv[1]);process.stdout.write("ok")', playwright], capture_output=True, timeout=20)
    if probe.returncode or probe.stdout != b'ok':
        raise RuntimeError('截图运行环境不能启动：' + probe.stderr.decode('utf-8', errors='replace')[:500])
    result.update(node=node, playwright=playwright, browser_executable=browser)
    if result != original:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    return result


@contextmanager
def run_lock(home):
    path = Path(home) / '数据' / '运行锁'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as file:
        if file.tell() == 0:
            file.write(b'0'); file.flush()
        file.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('已有采集进程正在运行，请等待它完成后再运行。') from exc
        try:
            yield
        finally:
            file.seek(0)
            if os.name == 'nt':
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def backup(home, conn, run_id):
    import sqlite3
    home = Path(home)
    target = home / '数据' / '上次运行备份.zip'
    target.parent.mkdir(parents=True, exist_ok=True)
    # 只滚动保留一份完整备份，生成并检验成功后才替换上一份。
    with tempfile.TemporaryDirectory(prefix='备份_', dir=target.parent) as work:
        work = Path(work)
        snapshot = work / '状态.sqlite3'
        with closing(sqlite3.connect(snapshot)) as other:
            conn.backup(other)
        pending = work / 'backup.zip'
        with zipfile.ZipFile(pending, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            files = [p for p in home.iterdir() if p.is_file()]
            for folder in ['程序', '配置', '浏览器工具']:
                files.extend(p for p in (home/folder).rglob('*') if p.is_file() and '__pycache__' not in p.parts)
            for file in files:
                archive.write(file, file.relative_to(home).as_posix())
            agent = home.parent / 'AGENTS.md'
            if agent.exists(): archive.write(agent, 'AGENTS.md')
            archive.write(snapshot, '数据/状态.sqlite3')
            archive.writestr('备份说明.txt', '本轮运行前备份：' + run_id)
        with zipfile.ZipFile(pending) as archive:
            if archive.testzip() is not None: raise RuntimeError('运行前备份校验失败')
        pending.replace(target)
    return str(target)


def _clean_stale_temp(base, hours=24):
    """清理被强杀后遗留的“临时_*”目录；只动超过 24 小时的，避免误删正在用的。"""
    base = Path(base)
    if not base.is_dir():
        return
    cutoff = time.time() - hours * 3600
    for path in base.glob('临时_*'):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


@contextmanager
def temporary_work(collector):
    """临时网页、截图任务和中间文件用后删除，包含失败和正常中断。"""
    base = collector.data_path()
    _clean_stale_temp(base)
    with tempfile.TemporaryDirectory(prefix='临时_', dir=base) as work:
        collector._cache_root = Path(work)
        try:
            yield
        finally:
            collector._cache_root = None
