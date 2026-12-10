"""校验 GitHub Actions 工作流 YAML：结构合法性 + ${{ }} 表达式配对。"""
import sys
from pathlib import Path

p = Path(__file__).resolve().parent.parent / '.github' / 'workflows' / 'build-portable.yml'
src = p.read_text(encoding='utf-8')

OPEN = '$' + '{{'
CLOSE = '}' + '}'

ok = True

# 1) YAML 结构
try:
    import yaml
except ImportError:
    print('PyYAML 未安装，跳过结构校验（仅做表达式检查）')
    yaml = None

if yaml is not None:
    try:
        doc = yaml.safe_load(src)
        print('YAML 解析: OK')
        jobs = doc.get('jobs') or {}
        print('jobs:', ', '.join(jobs.keys()) or '(空)')
        steps = (jobs.get('build') or {}).get('steps') or []
        print('steps:', len(steps))
        for i, s in enumerate(steps, 1):
            print('  %2d. %s' % (i, s.get('name') or s.get('uses') or '?'))
    except Exception as exc:
        print('YAML 解析失败:', exc)
        ok = False

# 2) 表达式配对：同一行内 ${{ 与 }} 必须等量
bad = []
for i, line in enumerate(src.splitlines(), 1):
    if line.count(OPEN) != line.count(CLOSE):
        bad.append((i, line.strip()[:90]))
if bad:
    print('\n表达式未配对的行:')
    for i, text in bad:
        print('  %d: %s' % (i, text))
    ok = False
else:
    print('\n表达式配对: OK')

# 3) YAML 里裸露的 # 会截断同行内容，检查含表达式行是否带 #
for i, line in enumerate(src.splitlines(), 1):
    if OPEN in line:
        body = line.split(OPEN, 1)[1]
        if CLOSE not in body:
            continue
        after = body.split(CLOSE, 1)[1]
        if '#' in after:
            print('警告 第 %d 行: 表达式之后出现 #，YAML 会当作注释: %s' % (i, line.strip()[:90]))
            ok = False

print('\n结果:', 'PASS' if ok else 'FAIL')
sys.exit(0 if ok else 1)
