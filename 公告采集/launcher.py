"""独立采集入口：默认运行完整流程。"""
from pathlib import Path
import runpy
import sys

sys.dont_write_bytecode = True
home = Path(__file__).resolve().parent
sys.path.insert(0, str(home / '程序'))
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
sys.argv = [str(home / '程序' / '流程.py'), *(sys.argv[1:] or ['run'])]
runpy.run_path(sys.argv[0], run_name='__main__')
