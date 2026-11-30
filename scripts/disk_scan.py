#!/usr/bin/env python3
"""只读磁盘分析：python3 scripts/disk_scan.py ~ --output /tmp/disk-report"""
from __future__ import annotations

import argparse
import fnmatch
import heapq
import html
import json
import os
import shutil
import stat
import sys
import time
from datetime import datetime
from pathlib import Path


def human(size):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if abs(size) < 1024 or unit == 'TiB':
            return f'{size:.1f} {unit}'
        size /= 1024


def advice(path, is_dir=True):
    """仅根据目录类型识别候选；不推断任何文件可安全删除。"""
    name = path.name.lower()
    parts = tuple(p.lower() for p in path.parts)
    if is_dir:
        # 源代码和已安装包中也常有 log、caches、venv 等同名模块。
        if any(part in {'source', 'src', 'include', 'site-packages'} for part in parts):
            return None
        if name in {'.trash', '.trashes'}:
            return '检查后清理', '废纸篓', '先检查是否需要恢复，再通过系统清倒废纸篓。'
        if name in {'caches', '.cache', '.npm', '.pytest_cache', '.ruff_cache', '__pycache__'}:
            return '通常可重建', '缓存', '关闭对应应用，优先使用应用或包管理器的清理功能；下次运行可能重新下载或生成。'
        if name == 'node_modules' or (name in {'.venv', 'venv'} and (path / 'pyvenv.cfg').is_file()):
            return '确认可重建', '开发依赖', '确认项目依赖文件、私有包和安装源仍可用，且环境中没有自有文件，再重建不常用项目的依赖。'
        if name == 'deriveddata' and 'developer' in parts:
            return '通常可重建', 'Xcode 构建缓存', '关闭 Xcode 后清理不用项目的 DerivedData；下次构建会重新生成。'
        if name == 'downloads':
            return '逐项确认', '下载目录', '按大文件列表检查旧安装包、压缩包和重复下载；保留唯一副本。'
        if name == 'logs' or (name == 'log' and path.parent.name == 'var'):
            return '逐项确认', '日志', '通过应用日志轮转清理过期日志，保留排障需要的记录，避免直接删除正在写入的日志。'
        if name == 'backup' and 'mobilesync' in parts:
            return '需确认备份', '设备备份', '通过 Finder 的设备备份管理删除确认不再需要的旧备份。'
        if name in {'.docker', 'com.docker.docker'}:
            return '需确认数据', 'Docker 数据', '先在 Docker 中检查镜像、构建缓存和卷；卷可能含数据库，不要直接删除数据文件。'
        if name.startswith('ue_') and path.parent.name.lower() == 'epic games':
            return '确认不再使用', 'Unreal Engine 安装', '确认项目不再依赖此引擎版本，备份自定义插件或引擎修改后，通过 Epic Games Launcher 卸载。'
        if name in {'.git', '.loom'}:
            return '保留并检查', '项目历史或状态', '包含历史、任务状态或数据库；使用对应工具的维护功能，不要直接删除目录或数据库。'
    elif path.suffix.lower() in {'.dmg', '.iso', '.pkg', '.zip', '.tar', '.gz', '.7z'}:
        return '逐项确认', '安装包或归档', '确认已安装或已有可用备份，且不是唯一副本，再考虑删除。'
    return None


def scan(root, *, top=30, excludes=(), progress=True):
    root = Path(root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError('扫描路径必须是目录')
    started = time.monotonic()
    usage = shutil.disk_usage(root)
    device = root.stat().st_dev
    report = dict(root=str(root), created_at=datetime.now().astimezone().isoformat(),
                  disk=dict(total=usage.total, used=usage.used, free=usage.free),
                  files=0, directories=0, symlinks_skipped=0, hardlinks_skipped=0,
                  mounts_skipped=0, excluded=0, errors=0, error_samples=[],
                  interrupted=False, allocated_fallback_files=0)
    # 只保存目录汇总和 top N 文件，不读取文件内容。
    totals = {str(root): [0, 0]}
    largest = []
    candidates = []
    seen_links = set()
    stack = [(root, False)]
    last_progress = started

    def error(path, exc):
        report['errors'] += 1
        if len(report['error_samples']) < 100:
            report['error_samples'].append(dict(path=str(path), error=str(exc)))

    try:
        while stack:
            path, visited = stack.pop()
            key = str(path)
            if visited:
                parent = str(path.parent)
                if path != root:
                    totals[parent][0] += totals[key][0]
                    totals[parent][1] += totals[key][1]
                continue
            report['directories'] += 1
            stack.append((path, True))
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        child = Path(entry.path)
                        relative = str(child.relative_to(root))
                        if any(fnmatch.fnmatch(relative, p) or fnmatch.fnmatch(entry.name, p) for p in excludes):
                            report['excluded'] += 1
                            continue
                        try:
                            info = entry.stat(follow_symlinks=False)
                            if stat.S_ISLNK(info.st_mode):
                                report['symlinks_skipped'] += 1
                                continue
                            if info.st_dev != device:
                                report['mounts_skipped'] += 1
                                continue
                            if stat.S_ISDIR(info.st_mode):
                                totals[str(child)] = [0, 0]
                                stack.append((child, False))
                            elif stat.S_ISREG(info.st_mode):
                                inode = (info.st_dev, info.st_ino)
                                if info.st_nlink > 1:
                                    if inode in seen_links:
                                        report['hardlinks_skipped'] += 1
                                        continue
                                    seen_links.add(inode)
                                allocated = getattr(info, 'st_blocks', None)
                                if allocated is None:
                                    allocated = info.st_size
                                    report['allocated_fallback_files'] += 1
                                else:
                                    allocated *= 512
                                report['files'] += 1
                                totals[key][0] += allocated
                                totals[key][1] += info.st_size
                                record = (allocated, str(child), info.st_size, info.st_mtime)
                                if len(largest) < top:
                                    heapq.heappush(largest, record)
                                elif record > largest[0]:
                                    heapq.heapreplace(largest, record)
                        except OSError as exc:
                            error(child, exc)
            except OSError as exc:
                error(path, exc)
            if progress and time.monotonic() - last_progress >= 5:
                print(f"已扫描 {report['files']:,} 个文件 / {report['directories']:,} 个目录…", file=sys.stderr)
                last_progress = time.monotonic()
    except KeyboardInterrupt:
        report['interrupted'] = True
        # 未完成的目录栈仍需从叶到根合并已收集的大小。
        for path, visited in reversed(stack):
            if visited and path != root:
                totals[str(path.parent)][0] += totals[str(path)][0]
                totals[str(path.parent)][1] += totals[str(path)][1]

    def directory_record(item):
        path, sizes = item
        return dict(path=path, allocated=sizes[0], logical=sizes[1])

    report['allocated'], report['logical'] = totals[str(root)]
    report['largest_files'] = [dict(path=p, allocated=a, logical=s, modified_at=datetime.fromtimestamp(m).astimezone().isoformat())
                               for a, p, s, m in sorted(largest, reverse=True)]
    directories = [(p, sizes) for p, sizes in totals.items() if p != str(root)]
    report['largest_directories'] = [directory_record(x) for x in heapq.nlargest(top, directories, key=lambda x: x[1][0])]
    report['children'] = [directory_record(x) for x in sorted(directories, key=lambda x: x[1][0], reverse=True) if Path(x[0]).parent == root]
    for p, sizes in totals.items():
        suggestion = advice(Path(p))
        if suggestion and sizes[0]:
            candidates.append(dict(path=p, allocated=sizes[0], risk=suggestion[0], category=suggestion[1], suggestion=suggestion[2]))
    for file in report['largest_files']:
        suggestion = advice(Path(file['path']), False)
        if suggestion:
            candidates.append(dict(path=file['path'], allocated=file['allocated'], risk=suggestion[0], category=suggestion[1], suggestion=suggestion[2]))
    report['suggestions'] = sorted(candidates, key=lambda x: x['allocated'], reverse=True)[:top]
    report['seconds'] = round(time.monotonic() - started, 2)
    report['excludes'] = list(excludes)
    return report


def render_text(r):
    lines = [f"扫描路径：{r['root']}", f"时间：{r['created_at']}",
             f"所在卷：已用 {human(r['disk']['used'])} / 总量 {human(r['disk']['total'])}，可用 {human(r['disk']['free'])}",
             f"扫描文件分配量：{human(r['allocated'])}；逻辑大小：{human(r['logical'])}",
             f"文件 {r['files']:,}；目录 {r['directories']:,}；耗时 {r['seconds']} 秒；读取错误 {r['errors']}",
             f"跳过：符号链接 {r['symlinks_skipped']}，重复硬链接 {r['hardlinks_skipped']}，跨卷入口 {r['mounts_skipped']}，排除项 {r['excluded']}",
             f"状态：{'中断后的部分结果' if r['interrupted'] else '扫描结束（有读取错误，结果不完整）' if r['errors'] else '扫描结束'}",
             f"无分配量信息、回退到逻辑大小的文件：{r['allocated_fallback_files']}", '',
             '统计仅涵盖可访问的普通文件。目录大小含子目录，不能相加；硬链接只计一次，其目录归属取决于遍历顺序。',
             'APFS 克隆/压缩、快照、文件系统元数据和不可访问文件可能造成与系统用量的差异。',
             '分配量不是保证可释放的空间；建议可能互相包含，不可累加。扫描期间文件变化也可能影响结果。',
             '未读取文件内容；未下载云端占位文件；未删除任何文件。报告含本地路径，请谨慎分享。']
    for title, key in [('一级目录', 'children'), ('最大目录（含子目录）', 'largest_directories'), ('最大文件', 'largest_files')]:
        lines += ['', title]
        lines += [f"{human(x['allocated']):>12}  {x['path']}" for x in r[key]]
    lines += ['', '清理建议（候选占用，不是可释放承诺）']
    lines += [f"{human(x['allocated']):>12}  [{x['risk']}] {x['path']}\n  {x['suggestion']}" for x in r['suggestions']]
    if r['errors']:
        lines += ['', '无法读取的路径（最多展示 100 项；统计不完整）']
        lines += [f"{x['path']}: {x['error']}" for x in r['error_samples']]
        lines += ['macOS 若需要扫描受保护目录，可在系统设置中给运行终端授予完全磁盘访问权限，然后重新扫描。']
    return '\n'.join(lines) + '\n'


def render_html(r):
    esc = html.escape
    sections = []
    for title, key in [('一级目录', 'children'), ('最大目录（含子目录，勿相加）', 'largest_directories'), ('最大文件', 'largest_files')]:
        rows = []
        maximum = max((x['allocated'] for x in r[key]), default=1) or 1
        for x in r[key]:
            rows.append(f'<tr><td>{esc(x["path"])}</td><td>{human(x["allocated"])}</td><td>{human(x["logical"])}</td>'
                        f'<td><progress max="{maximum}" value="{x["allocated"]}"></progress></td></tr>')
        sections.append(f'<h2>{title}</h2><table><thead><tr><th>路径</th><th>分配量</th><th>逻辑大小</th><th>相对占用</th></tr></thead><tbody>{"".join(rows)}</tbody></table>')
    suggestions = ''.join(
        f'<tr><td>{esc(x["path"])}</td><td>{human(x["allocated"])}</td>'
        f'<td>{esc(x["risk"])}</td><td>{esc(x["suggestion"])}</td></tr>' for x in r['suggestions']
    )
    return f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>磁盘占用分析</title><style>
body{{font:15px/1.6 system-ui;margin:32px auto;padding:0 20px;max-width:1300px;color:#243044;background:#f7f9fc}}
h1,h2{{color:#153662}}
table{{width:100%;border-collapse:collapse;background:white}}
td,th{{text-align:left;padding:10px;border-bottom:1px solid #dde3eb;overflow-wrap:anywhere}}
td:first-child{{max-width:650px}}
pre{{white-space:pre-wrap;overflow-wrap:anywhere}}
progress{{width:110px;accent-color:#247bd1}}
.card{{background:white;padding:20px;border-radius:12px}}</style>
<h1>磁盘占用分析</h1><div class="card"><pre>{esc(render_text(r).split('一级目录')[0])}</pre></div>
{''.join(sections)}<h2>清理建议（不可累加）</h2><table><tr><th>路径</th><th>候选占用</th><th>风险</th><th>建议</th></tr>{suggestions}</table>
<details><summary>完整文本与读取错误</summary><pre>{esc(render_text(r))}</pre></details></html>'''


def main():
    parser = argparse.ArgumentParser(description='只读磁盘占用扫描：不跟随符号链接、不跨文件系统、不删除文件。')
    parser.add_argument('path', nargs='?', default=str(Path.home()), help='扫描目录，默认当前用户主目录')
    parser.add_argument('--top', type=int, default=30, help='大文件、大目录和建议的数量，默认 30')
    parser.add_argument('--exclude', action='append', default=[], help='排除目录名或相对路径 glob，可重复')
    parser.add_argument('--output', type=Path, help='报告目录，保存 report.html / report.json / report.txt（覆盖同名报告）')
    parser.add_argument('--quiet', action='store_true', help='隐藏扫描进度')
    args = parser.parse_args()
    if args.top < 1:
        parser.error('--top 必须大于 0')
    try:
        report = scan(args.path, top=args.top, excludes=args.exclude, progress=not args.quiet)
        print(render_text(report))
        if args.output:
            args.output.mkdir(parents=True, exist_ok=True)
            (args.output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            (args.output / 'report.txt').write_text(render_text(report), encoding='utf-8')
            (args.output / 'report.html').write_text(render_html(report), encoding='utf-8')
            print(f'报告已保存：{args.output.resolve() / "report.html"}')
        return 130 if report['interrupted'] else 0
    except (OSError, ValueError) as exc:
        parser.exit(1, f'扫描失败：{exc}\n')


if __name__ == '__main__':
    sys.exit(main())
