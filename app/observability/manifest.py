"""Offline, source-only stable registry bundles for controlled lazy registration.

Compilation and disassembly never execute or import inspected modules. Runtime
consumers validate a fixed file allowlist once, not scan directories per event.
This module does not install monitoring or alter application startup.
"""
from __future__ import annotations

from collections import defaultdict
import ast
import dis
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import types

from app.observability.monitoring import CODE_REVISION_ALGORITHM, code_digest
from app.observability.paths import Builder, python_positions
from app.observability.registry import map_code, reconcile

SCHEMA = 1
SCRIPT_PREFIX = '# yingji-observe: bootstrap-begin\ntry:\n    from ._observe_entry import install as _yingji_observe_install\nexcept ImportError:\n    from _observe_entry import install as _yingji_observe_install\n_yingji_observe_install()\ndel _yingji_observe_install\n# yingji-observe: bootstrap-end\n'
# Exact collector files only. export.py and other business-facing helpers are
# intentionally not exempt merely because they share this directory.
COLLECTOR_FILES = {
    'app/observability/collector_core.py': '纯采集传输、脱敏和生产者核对；授权读取及实际保留维护仍独立采集',
    'app/observability/__init__.py': '安装所必需的采集包文档字符串初始化',
    'app/__init__.py': '仅调用监控安装器的包引导，安装前不可回溯',
    'scripts/_observe_entry.py': '直接脚本最小导入路径和安装引导',
    'app/observability/monitoring.py': '原生采集回调及其有界状态',
    'app/observability/registry.py': '离线路径映射和事件关联适配器',
    'app/observability/paths.py': '离线源位置盘点器',
    'app/observability/catalog.py': '显式节点目录生成器',
    'app/observability/runtime.py': '显式语义边界采集器及独立健康计数',
    'app/observability/manifest.py': '离线注册清单和受控加载器',
    'app/observability/integration.py': '懒注册及原生事件适配器',
    'app/observability/bootstrap.py': '最小监控安装入口及失败健康状态',
}



def _entry_boundary(relative, source):
    """Only an exact minimal prefix is exempt; executable statements before it fail."""
    if relative == 'app/observability/__init__.py':
        if any(not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)) for n in ast.parse(source).body):
            raise ValueError('collector package initializer contains executable statements')
        return {'first_line': 1, 'last_line': len(source.splitlines()), 'reason': 'collector_package_docstring_only'}
    if relative == 'app/__init__.py':
        tree = ast.parse(source)
        body = list(tree.body)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str): body.pop(0)
        expected = ast.parse('from app.observability.bootstrap import ensure_installed as _ensure_path_monitor\n_ensure_path_monitor()\ndel _ensure_path_monitor').body
        if [ast.dump(n) for n in body] != [ast.dump(n) for n in expected]:
            raise ValueError('app package bootstrap contains unreviewed executable statements')
        return {'first_line': 1, 'last_line': len(source.splitlines()), 'reason': 'minimal_package_install_only'}
    if relative.startswith('scripts/') and relative != 'scripts/_observe_entry.py':
        if source.count(SCRIPT_PREFIX) != 1:
            raise ValueError('script entry missing exact bootstrap prefix: ' + relative)
        before = source.split(SCRIPT_PREFIX)[0]
        for index, node in enumerate(ast.parse(before).body):
            doc = index == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
            future = isinstance(node, ast.ImportFrom) and node.module == '__future__'
            if not (doc or future): raise ValueError('business statement before bootstrap: ' + relative)
        first = before.count('\n') + 1
        return {'first_line': first, 'last_line': first + SCRIPT_PREFIX.count('\n') - 1,
                'reason': 'exact_shared_script_installer', 'preceding_source': 'docstring_future_comments_only',
                'historical_module_start_observed': False}
    return None

def _source_path(root, relative):
    relative = Path(relative)
    if (relative.is_absolute() or relative.suffix != '.py' or '..' in relative.parts
        or any(part.startswith('.env') or part in {'.local', '__pycache__'} for part in relative.parts)):
        raise ValueError('invalid source allowlist path')
    path = root / relative
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != root and parent.is_relative_to(root)):
        raise ValueError('source allowlist cannot follow symlinks')
    if not path.resolve().is_relative_to(root):
        raise ValueError('source allowlist escapes project root')
    return path


def _code_units(code, rows):
    """Bind code objects through compiler creation locations, not name ordinals."""
    units = []
    def visit(current):
        if all(current is not existing for existing in units):
            units.append(current)
            for child in current.co_consts:
                if isinstance(child, types.CodeType): visit(child)
    visit(code)
    candidates = defaultdict(dict)
    spans = defaultdict(list)
    for row in rows:
        if row['kind'] == 'module':
            candidates[id(code)][row['stable_id']] = row
        elif row['kind'] in {'function', 'lambda'} or row.get('ast_type') in {'ClassDef', 'GeneratorExp'}:
            spans[tuple(row[k] for k in ('line', 'column', 'end_line', 'end_column'))].append(row)
    for parent in units:
        for instruction in dis.get_instructions(parent):
            if instruction.opname == 'LOAD_CONST' and isinstance(instruction.argval, types.CodeType):
                p = instruction.positions
                for row in spans[(p.lineno, p.col_offset, p.end_lineno, p.end_col_offset)]:
                    candidates[id(instruction.argval)][row['stable_id']] = row
    output = []
    for current in units:
        bindings = list(candidates[id(current)].values())
        row = bindings[0] if len(bindings) == 1 else None
        output.append({'code_revision': code_digest(current), 'qualname': current.co_qualname,
                       'first_line': current.co_firstlineno,
                       'node_id': row['stable_id'] if row else None,
                       'name_zh': row.get('name_zh') if row else None,
                       'name_reviewed': row.get('name_reviewed', False) if row else False,
                       'identity_status': 'bound' if row else 'unresolved',
                       'candidate_ids': [r['stable_id'] for r in bindings]})
    # Identical code revisions with differing source bindings need creation-route
    # evidence. Never silently pick a source location based on list order.
    revisions = defaultdict(list)
    for unit in output: revisions[unit['code_revision']].append(unit)
    for group in revisions.values():
        if len({unit['node_id'] for unit in group}) > 1:
            for unit in group:
                unit.update(identity_status='ambiguous', node_id=None, name_zh=None, name_reviewed=False)
    return output


def build(root, previous=None, *, files=None, manual=None, names=None, reviewer=None):
    root = Path(root).resolve()
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError('source mapping requires CPython 3.12')
    if files is None:
        files = sorted(str(path.relative_to(root)) for area in ('app', 'scripts')
                       for path in (root / area).rglob('*.py') if '__pycache__' not in path.parts)
    if len(set(files)) != len(files):
        raise ValueError('duplicate source allowlist path')
    inputs = {}; all_rows = []
    boundaries = {}
    for relative in files:
        path = _source_path(root, relative)
        source = path.read_bytes().decode('utf-8')
        boundaries[str(relative)] = _entry_boundary(str(relative), source)
        builder = Builder(str(relative), 'python', '项目执行路径')
        python_positions(source, builder)
        all_rows.extend(builder.rows)
        inputs[str(relative)] = (path, source, compile(source, str(path), 'exec', dont_inherit=True))
    registry = reconcile(all_rows, previous.get('registry') if previous else None,
                         manual=manual, names=names, reviewer=reviewer)
    if previous and previous['registry'].get('conflicts'):
        # A draft is not a clean baseline; exact-source replay must not erase
        # unresolved identity history from its preceding reconciliation.
        inherited = [dict(conflict, inherited_unresolved=True) for conflict in previous['registry']['conflicts']]
        registry['conflicts'].extend(inherited)
        registry['identity_review_complete'] = False
    by_file = defaultdict(list)
    for row in registry['active']: by_file[row['file']].append(row)
    entries = {}; totals = defaultdict(int)
    for relative, (path, source, code) in inputs.items():
        rows = by_file[relative]
        # Physical source ownership is absolute; stable identity uses logical
        # project-relative names. No chdir or business import is required.
        report = map_code(code, [dict(row, file=str(path)) for row in rows], source=source)
        for key in ('mapped', 'unmapped', 'partial', 'source_containers', 'source_containers_complete', 'compiler_eliminated'):
            totals[key] += report[key]
        units = _code_units(code, rows)
        entries[relative] = {'source_revision': hashlib.sha256(source.encode()).hexdigest(),
                             'code_units': units, 'mapping': report,
                             'collector_boundary': COLLECTOR_FILES.get(relative),
                             'entry_bootstrap': boundaries[relative]}
    totals['positions'] = len(all_rows)
    return {'schema': SCHEMA, 'project_root': str(root), 'python': [3, 12],
            'code_revision_algorithm': CODE_REVISION_ALGORITHM,
            'registry': registry, 'files': entries,
            'coverage': {**totals, 'names_review_complete': registry['names_review_complete'],
                         'identity_review_complete': registry['identity_review_complete'],
                         'code_units_complete': all(u['node_id'] for f in entries.values() for u in f['code_units']),
                         'mapping_complete': all(f['mapping']['coverage_complete'] for f in entries.values()),
                         'manifest_stage': 'offline_source_only'}}


def write_bundle(bundle, path):
    """Atomic replacement: an interrupted or invalid build preserves the old file."""
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(bundle, ensure_ascii=False, separators=(',', ':')).encode()
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(gzip.compress(payload, mtime=0))
            stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def load_bundle(path, *, root=None, verify_sources=True):
    bundle = json.loads(gzip.decompress(Path(path).read_bytes()))
    if bundle.get('schema') != SCHEMA or bundle.get('python') != [3, 12] or bundle.get('code_revision_algorithm') != CODE_REVISION_ALGORITHM:
        raise ValueError('unsupported source manifest schema/runtime/digest')
    recorded_root = Path(bundle['project_root']).resolve()
    if root is not None and Path(root).resolve() != recorded_root:
        raise ValueError('project root changed; rebuild source manifest')
    for relative, entry in bundle['files'].items():
        source = _source_path(recorded_root, relative)
        if verify_sources and hashlib.sha256(source.read_bytes()).hexdigest() != entry['source_revision']:
            raise ValueError('source revision mismatch: ' + relative)
    return bundle



def _archive_bundle(path):
    """Preserve complete old rows as well as history before any replacement."""
    raw = path.read_bytes()
    archive = path.parent / (path.name + '.history') / (hashlib.sha256(raw).hexdigest() + '.gz')
    if not archive.exists():
        write_bundle(load_bundle(path, verify_sources=False), archive)
    return archive

def main(argv=None):
    """Offline rebuild preserves previous IDs/history; check never repairs drift."""
    import argparse
    parser = argparse.ArgumentParser(description='重建或核验原生路径持久清单')
    parser.add_argument('action', choices=('build', 'check'))
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--output', type=Path)
    parser.add_argument('--manual', type=Path, help='当前 locator 到已登记 stable ID 的人工映射 JSON')
    parser.add_argument('--reviewer', help='人工身份映射审核人')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    output = args.output or root / 'docs/observability/python-manifest.json.gz'
    if args.action == 'build':
        previous = load_bundle(output, verify_sources=False) if output.exists() else None
        manual = json.loads(args.manual.read_text()) if args.manual else None
        bundle = build(root, previous=previous, manual=manual, reviewer=args.reviewer)
        if bundle['registry']['conflicts']:
            candidate = Path(str(output) + '.candidate.gz')
            if candidate.exists(): _archive_bundle(candidate)
            bundle['publication_status'] = 'candidate_identity_conflicts'
            write_bundle(bundle, candidate)
            print(json.dumps({'action': 'candidate_only', 'candidate': str(candidate), 'conflicts': len(bundle['registry']['conflicts']), 'baseline_unchanged': True}, ensure_ascii=False))
            return 2
        bundle['publication_status'] = 'registered_identity_baseline'
        if output.exists(): _archive_bundle(output)
        write_bundle(bundle, output)
    else:
        bundle = load_bundle(output, root=root)
    print(json.dumps({'action': args.action, 'files': len(bundle['files']), 'coverage': bundle['coverage']}, ensure_ascii=False))
    return 2 if bundle['registry']['conflicts'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
