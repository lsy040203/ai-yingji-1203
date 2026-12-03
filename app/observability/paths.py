"""Fail-closed, source-only executable-position inventory.

Does not import application modules or execute inspected scripts. Stable position
IDs and source fingerprints are separate. Structural edits require review of the
fingerprint and historical mapping; a successful parse is never coverage proof.
"""
from __future__ import annotations

import ast
import copy
from collections import Counter
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOTS = ('app', 'scripts', 'web', 'deploy', 'tests')
ROOT_RESOURCES = {
    'artifacts': '运行与验证产物', 'backups': '备份副本', 'data': '业务数据',
    'output': '导出产物', 'docs': '文档与文档演示素材', 'evals': '独立评测工具与评测数据集（不属于 Agent 运行代码）',
    'config': '声明式业务配置', 'db': '数据库DDL与静态初始化资源',
    'skills': '模型技能声明与参考数据', '.claude': '开发工具配置',
    '.local': '本地运行状态与凭证：禁止读取', '.playwright-cli': '浏览器测试产物',
    '.pytest_cache': '测试缓存', '.git': '版本库内部', 'node_modules': '第三方依赖',
    '.venv': '第三方Python环境', '__pycache__': 'Python缓存',
}
RESOURCE_SOURCE_GUARD = {'config', 'db', 'skills', 'docs', '.claude'}
EXECUTABLE_SUFFIXES = {'.py', '.js', '.mjs', '.cjs', '.sh', '.html', '.ts', '.tsx', '.jsx', '.rb', '.pl', '.lua', '.go', '.rs', '.java', '.ps1', '.bat', '.cmd'}
ROOT_METADATA = {'VERSION', 'pytest.ini', '.gitignore'}
# Exact files only: new observability files are NOT automatically exempt.
SELF_BOUNDARIES = {
    'app/observability/monitoring.py': 'CPython原生事件采集回调：只排除此文件，独立健康计数防递归',
    'app/observability/runtime.py': '采集运行时：独立健康计数，防止事件递归',
    'app/observability/paths.py': '静态路径盘点器：离线检查自身源码，不生成自身追踪',
    'app/observability/catalog.py': '旧架构目录生成器：离线元数据工具，不生成自身追踪',
    'web/telemetry.js': '浏览器采集运行时：独立采集健康，防止事件递归',
}
RESOURCE_SUFFIXES = {'.md', '.css', '.json', '.yaml', '.yml', '.txt', '.sql', '.png', '.svg', '.ico', '.csv', '.jsonl'}
KIND_ZH = {'module': '执行模块入口', 'function': '调用函数', 'lambda': '调用匿名函数',
           'condition': '判断条件并选择路径', 'loop': '执行循环迭代', 'exception': '处理异常',
           'cleanup': '执行收尾清理', 'context': '进入并退出资源上下文', 'decorator': '应用装饰器',
           'comprehension': '执行推导迭代', 'yield': '暂停并恢复生成器', 'short_circuit': '执行短路判断',
           'statement': '执行语句', 'expression': '计算表达式', 'callback': '调用回调',
           'entry': '启动托管进程', 'branch_arm': '选择分支路径'}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Builder:
    def __init__(self, file, language, scope):
        self.file, self.language, self.scope = file, language, scope
        self.rows, self.counts = [], Counter()

    def add(self, kind, symbol, line, column, parent, text, name=None, instrument=None):
        # Counters are local to symbol and kind, not to the containing AST body.
        key = (symbol, kind)
        self.counts[key] += 1
        locator = f'{self.file}:{symbol}:{kind}:{self.counts[key]}'
        ident = 'path.' + digest(locator)[:24]
        self.rows.append({'id': ident, 'locator': locator, 'file': self.file,
                          'language': self.language, 'scope': self.scope,
                          'line': line, 'column': column, 'symbol': symbol, 'kind': kind,
                          'kind_zh': KIND_ZH[kind], 'parent_id': parent,
                          'fingerprint': digest(text), 'name_zh': name,
                          'trigger': KIND_ZH[kind], 'instrumentation': instrument,
                          'boundary': SELF_BOUNDARIES.get(self.file),
                          'validation': {'status': '未验证', 'cases': []}})
        return ident


def python_positions(source, builder):
    tree = ast.parse(source, filename=builder.file)
    first_row = len(builder.rows)
    root = builder.add('module', '<module>', 1, 0, None, ast.dump(tree))

    def walk(node, symbol, parent):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return  # Documentation strings carry metadata, not an execution action.
        location = node
        if not hasattr(node, 'lineno'):
            location = getattr(node, 'pattern', getattr(node, 'target', node))
        line, column = getattr(location, 'lineno', 1), getattr(location, 'col_offset', 0)
        kind = None
        name = instrument = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbol = (symbol + '.' if symbol != '<module>' else '') + node.name
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = 'function'
            for decorator in node.decorator_list:
                if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Name) and decorator.func.id == 'traced':
                    try:
                        node_id, name = [ast.literal_eval(x) for x in decorator.args[:2]]
                        instrument = {'mechanism': 'explicit_decorator', 'node_id': node_id,
                                      'coverage': '函数边界；不证明内部路径已接入'}
                    except (ValueError, TypeError):
                        pass
        elif isinstance(node, ast.Lambda): kind = 'lambda'
        elif isinstance(node, (ast.If, ast.IfExp, ast.Match, ast.Assert)): kind = 'condition'
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)): kind = 'loop'
        elif isinstance(node, (ast.ExceptHandler, ast.Raise, ast.Try, ast.TryStar)): kind = 'exception'
        elif isinstance(node, (ast.With, ast.AsyncWith)): kind = 'context'
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension)): kind = 'comprehension'
        elif isinstance(node, (ast.Yield, ast.YieldFrom, ast.Await)): kind = 'yield'
        elif isinstance(node, (ast.BoolOp, ast.MatchOr)) or isinstance(node, ast.Compare) and len(node.ops) > 1: kind = 'short_circuit'
        elif isinstance(node, ast.match_case): kind = 'condition'
        elif isinstance(node, ast.stmt): kind = 'statement'
        elif isinstance(node, ast.Call): kind = 'expression'
        if kind:
            parent = builder.add(kind, symbol, line, column, parent, ast.dump(node), name, instrument)
            header = copy.copy(node)
            for body_field in ('body', 'orelse', 'finalbody', 'handlers', 'cases'):
                if hasattr(header, body_field):
                    setattr(header, body_field, [])
            builder.rows[-1]['identity_anchor'] = digest(ast.dump(header))
            builder.rows[-1].update(ast_type=type(node).__name__,
                end_line=getattr(node, 'end_lineno', line),
                end_column=getattr(node, 'end_col_offset', column))
            if isinstance(node, (ast.If, ast.IfExp, ast.While)):
                test = node.test
                builder.rows[-1]['test_span'] = [test.lineno, test.col_offset, test.end_lineno, test.end_col_offset]
                if hasattr(node, 'body'):
                    body = node.body if isinstance(node.body, list) else [node.body]
                    if body:
                        builder.rows[-1]['body_span'] = [body[0].lineno, body[0].col_offset, body[-1].end_lineno, body[-1].end_col_offset]
                builder.rows[-1]['simple_test'] = not any(isinstance(n, (ast.BoolOp, ast.IfExp)) or isinstance(n, ast.Compare) and len(n.ops) > 1 for n in ast.walk(test))
        if isinstance(node, ast.ExceptHandler):
            builder.rows[-1]['handler_is_bare'] = node.type is None
        if isinstance(node, ast.Compare) and len(node.ops) > 1:
            builder.rows[-1]['comparison_count'] = len(node.ops)
        if isinstance(node, ast.comprehension):
            target = node.target
            builder.rows[-1]['target_span'] = [target.lineno, target.col_offset, target.end_lineno, target.end_col_offset]
            builder.rows[-1]['filter_spans'] = [[v.lineno, v.col_offset, v.end_lineno, v.end_col_offset] for v in node.ifs]
        if isinstance(node, ast.BoolOp):
            builder.rows[-1]['boolean_operator'] = type(node.op).__name__
            builder.rows[-1]['operand_has_control'] = [any(isinstance(n, (ast.BoolOp, ast.IfExp)) or isinstance(n, ast.Compare) and len(n.ops) > 1 for n in ast.walk(v)) for v in node.values]
            builder.rows[-1]['operand_spans'] = [[v.lineno, v.col_offset, v.end_lineno, v.end_col_offset] for v in node.values]
        roles = []
        if isinstance(node, (ast.If, ast.IfExp, ast.Assert)):
            roles = ['condition_true', 'condition_false']
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            roles = ['loop_iteration', 'loop_exhausted']
        elif isinstance(node, ast.comprehension):
            roles = ['comprehension_iteration', 'comprehension_exhausted']
            for index, _ in enumerate(node.ifs):
                roles += ['comprehension_filter_true', 'comprehension_filter_false']
        elif isinstance(node, ast.Match):
            roles = ['match_no_case']
        elif isinstance(node, ast.match_case):
            roles = ['match_case_selected', 'match_case_rejected']
            if node.guard is not None: roles += ['match_guard_true', 'match_guard_false']
        elif isinstance(node, ast.MatchOr):
            roles = ['match_pattern_selected', 'match_pattern_next'] * (len(node.patterns) - 1)
        elif isinstance(node, ast.Compare) and len(node.ops) > 1:
            roles = ['comparison_stop', 'comparison_continue'] * (len(node.ops) - 1)
        elif isinstance(node, ast.BoolOp):
            roles = ['short_circuit_stop', 'short_circuit_continue'] * (len(node.values) - 1)
        elif isinstance(node, (ast.Yield, ast.YieldFrom)):
            roles = ['yield_suspend', 'yield_resume', 'yield_throw']
            if isinstance(node, ast.YieldFrom): roles.append('yield_delegation_complete')
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            roles = ['context_enter_attempt', 'context_entered', 'context_exit_attempt', 'context_exited',
                     'context_exception_suppressed', 'context_exception_propagated']
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            roles = ['function_enter', 'function_return', 'function_exception']
        for role_index, role in enumerate(roles):
            builder.add('branch_arm', symbol, line, column, parent, role)
            builder.rows[-1]['path_role'] = role
            if isinstance(node, ast.comprehension) and role.startswith('comprehension_filter'):
                builder.rows[-1]['decision_index'] = (role_index - 2) // 2
            if isinstance(node, (ast.BoolOp, ast.Compare, ast.MatchOr)):
                builder.rows[-1]['decision_index'] = role_index // 2
        for field, value in ast.iter_fields(node):
            children = value if isinstance(value, list) else [value]
            child_parent = parent
            if children and field in {'body', 'orelse', 'finalbody', 'decorator_list', 'cases'}:
                special = 'cleanup' if field == 'finalbody' else 'decorator' if field == 'decorator_list' else 'branch_arm'
                if field != 'body' or isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.ExceptHandler)):
                    first = children[0]
                    child_parent = builder.add(special, symbol, getattr(first, 'lineno', getattr(node, 'lineno', 1)), 0,
                                               parent, field + ':' + ':'.join(ast.dump(c) for c in children if isinstance(c, ast.AST)))
                    builder.rows[-1]['identity_anchor'] = 'block:' + field
                    builder.rows[-1]['inventory_origin'] = 'ast_list_container'
                    if all(hasattr(c, 'lineno') for c in children):
                        builder.rows[-1].update(block_role=field, line=first.lineno, column=first.col_offset,
                            end_line=children[-1].end_lineno, end_column=children[-1].end_col_offset)
            for child in children:
                if isinstance(child, ast.AST): walk(child, symbol, child_parent)
    for node in tree.body: walk(node, '<module>', root)
    for row in builder.rows[first_row:]:
        row['source_revision'] = digest(source)
        row['inventory_schema'] = 2


def foreign_positions(source, builder, language, line_offset=0, symbol_prefix='<module>'):
    from tree_sitter import Language, Parser
    import tree_sitter_bash
    import tree_sitter_javascript
    module = tree_sitter_bash if language == 'bash' else tree_sitter_javascript
    tree = Parser(Language(module.language())).parse(source.encode())
    if tree.root_node.has_error:
        raise ValueError(f'{language}语法无法完整解析')
    root = builder.add('module', symbol_prefix, line_offset + 1, 0, None, source)

    def walk(node, symbol, parent):
        typ = node.type
        kind = None
        if typ in {'function_declaration', 'function_definition', 'method_definition', 'generator_function_declaration'}:
            name = node.child_by_field_name('name')
            symbol += '.' + (name.text.decode() if name else '<anonymous>')
            kind = 'function'
        elif typ in {'arrow_function', 'function_expression', 'generator_function'}: kind = 'callback'
        elif typ in {'if_statement', 'switch_statement', 'ternary_expression', 'case_statement', 'test_command'}: kind = 'condition'
        elif typ in {'for_statement', 'for_in_statement', 'while_statement', 'do_statement', 'c_style_for_statement'}: kind = 'loop'
        elif typ in {'catch_clause', 'try_statement', 'throw_statement'}: kind = 'exception'
        elif typ == 'finally_clause': kind = 'cleanup'
        elif typ in {'else_clause', 'switch_case', 'switch_default', 'case_item', 'elif_clause'}: kind = 'branch_arm'
        elif typ == 'optional_chain': kind = 'short_circuit'
        elif typ in {'assignment_pattern', 'object_assignment_pattern'}: kind = 'condition'
        elif typ in {'binary_expression', 'list', 'augmented_assignment_expression'} and any(c.type in {'&&', '||', '??', '&&=', '||=', '??='} for c in node.children): kind = 'short_circuit'
        elif typ.endswith('_statement') or typ in {'command', 'variable_assignment', 'pipeline', 'subshell', 'declaration_command', 'unset_command', 'negated_command'}: kind = 'statement'
        elif typ in {'call_expression', 'new_expression', 'await_expression', 'yield_expression', 'command_substitution', 'process_substitution'}: kind = 'expression'
        if kind:
            parent = builder.add(kind, symbol, node.start_point.row + 1 + line_offset, node.start_point.column,
                                 parent, node.text.decode())
        roles = []
        if typ == 'optional_chain': roles = ['optional_chain_skip', 'optional_chain_continue']
        elif typ in {'assignment_pattern', 'object_assignment_pattern'}: roles = ['default_value_used', 'default_value_skipped']
        elif kind == 'condition': roles = ['condition_true', 'condition_false']
        elif kind == 'loop': roles = ['loop_iteration', 'loop_exhausted']
        elif kind == 'short_circuit': roles = ['short_circuit_stop', 'short_circuit_continue']
        elif kind in {'function', 'callback'}: roles = ['function_enter', 'function_return', 'function_exception']
        for role in roles:
            builder.add('branch_arm', symbol, node.start_point.row + 1 + line_offset, node.start_point.column, parent, role)
            builder.rows[-1]['path_role'] = role
        for child in node.named_children: walk(child, symbol, parent)
    for child in tree.root_node.named_children: walk(child, symbol_prefix, root)


class HTMLScripts(HTMLParser):
    def __init__(self, builder):
        super().__init__(convert_charrefs=True)
        self.builder, self.script, self.parts, self.index = builder, None, [], 0
        self.has_executable_content = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('type', '').lower() in {'', 'module', 'text/javascript', 'application/javascript'}:
            self.has_executable_content = True
        if tag == 'script' and 'src' not in attrs and attrs.get('type', '').lower() in {'', 'module', 'text/javascript', 'application/javascript'}:
            self.script = self.getpos()[0] - 1
            self.parts = []
        for name, value in attrs.items():
            if value and re.match(r'^\s*javascript\s*:', value, re.I):
                self.has_executable_content = True
                self.index += 1
                code = value.split(':', 1)[1]
                foreign_positions(code, self.builder, 'javascript', self.getpos()[0] - 1, f'<javascript-url{self.index}>')
            if name.lower().startswith('on') and value:
                self.has_executable_content = True
                self.index += 1
                foreign_positions(value, self.builder, 'javascript', self.getpos()[0] - 1, f'<handler{self.index}>')

    def handle_data(self, data):
        if self.script is not None: self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.script is not None:
            self.index += 1
            foreign_positions(''.join(self.parts), self.builder, 'javascript', self.script, f'<script{self.index}>')
            self.script = None


def scan(root=ROOT):
    root = Path(root)
    result = {'schema_version': '1', 'source_roots': list(SOURCE_ROOTS), 'positions': [], 'files': [], 'errors': [],
              'scope_note': '应用、脚本、网页、部署入口及测试辅助逐文件盘点；数据、备份、运行产物和第三方依赖不作为项目源码。测试辅助单列，不计业务接入比例。'}
    groups = [(area, sorted((root / area).rglob('*'))) for area in SOURCE_ROOTS if not (root / area).is_symlink()]
    root_sources = []
    for item in sorted(root.iterdir()):
        if item.is_symlink():
            result['errors'].append({'file': item.name, 'code': 'source_symlink'})
            result['files'].append({'file': item.name, 'classification': '符号链接：不读取目标，门禁阻断', 'scope': '未分类'})
            continue
        if item.name.startswith('.env'):
            result['files'].append({'file': item.name, 'classification': '凭证配置：仅登记路径，禁止读取内容', 'scope': '资源边界'})
            continue
        if item.name in SOURCE_ROOTS: continue
        if item.name in ROOT_RESOURCES:
            result['files'].append({'file': item.name, 'classification': ROOT_RESOURCES[item.name], 'scope': '资源边界'})
            if item.name in RESOURCE_SOURCE_GUARD and item.is_dir():
                for candidate in sorted(item.rglob('*')):
                    rel = candidate.relative_to(root).as_posix()
                    if candidate.is_symlink():
                        result['errors'].append({'file': rel, 'code': 'source_symlink'})
                    elif any(part.startswith('.env') for part in candidate.relative_to(root).parts):
                        result['files'].append({'file': rel, 'classification': '凭证配置：仅登记路径，禁止读取内容', 'scope': '资源边界'})
                    elif candidate.is_file() and candidate.suffix.lower() in {'.html', '.svg'}:
                        resource_builder = Builder(rel, 'html', '资源边界')
                        parser = HTMLScripts(resource_builder)
                        try:
                            parser.feed(candidate.read_text(encoding='utf-8')); parser.close()
                            if parser.script is not None: raise ValueError('HTML内嵌脚本未闭合')
                        except (ValueError, ImportError, UnicodeError) as exc:
                            result['errors'].append({'file': rel, 'code': 'parse_error', 'reason': str(exc)})
                        if parser.has_executable_content:
                            result['errors'].append({'file': rel, 'code': 'executable_in_resource_root'})
                        result['files'].append({'file': rel, 'classification': '含脚本资源；门禁阻断' if parser.has_executable_content else '已解析的纯静态HTML/SVG资源', 'scope': '资源边界'})
                    elif candidate.is_file() and (candidate.suffix.lower() in EXECUTABLE_SUFFIXES or candidate.stat().st_mode & 0o111):
                        result['errors'].append({'file': rel, 'code': 'executable_in_resource_root'})
                        result['files'].append({'file': rel, 'classification': '资源目录出现可执行文件；需逐项分类，门禁阻断', 'scope': '未分类'})
        elif item.is_file() and item.suffix in {'.py', '.js', '.mjs', '.cjs', '.sh', '.html'}:
            root_sources.append(item)
        elif item.is_file() and (item.name in ROOT_METADATA or item.name.startswith('.env') or item.suffix in RESOURCE_SUFFIXES):
            result['files'].append({'file': item.name, 'classification': '根目录声明资源；仅登记，不读取凭证', 'scope': '资源边界'})
        else:
            result['errors'].append({'file': item.name, 'code': 'unclassified_root'})
            result['files'].append({'file': item.name, 'classification': '新来源未分类；门禁阻断', 'scope': '未分类'})
    groups.append(('<root>', root_sources))
    for area, files in groups:
        for path in files:
            if path.is_symlink():
                result['errors'].append({'file': path.relative_to(root).as_posix(), 'code': 'source_symlink'})
                result['files'].append({'file': path.relative_to(root).as_posix(), 'classification': '符号链接：不读取目标，门禁阻断', 'scope': '未分类'})
                continue
            if not path.is_file() or '__pycache__' in path.parts or path.suffix == '.pyc': continue
            rel = path.relative_to(root).as_posix()
            suffix = path.suffix.lower()
            scope = '测试辅助' if area == 'tests' else '项目执行路径'
            builder = Builder(rel, suffix.lstrip('.'), scope)
            record = {'file': rel, 'classification': '可执行源码', 'scope': scope}
            try:
                if any(part.startswith('.env') for part in path.relative_to(root).parts):
                    record['classification'] = '凭证配置：仅登记路径，禁止读取内容'
                elif suffix in RESOURCE_SUFFIXES and suffix != '.svg':
                    record['classification'] = '静态资源；执行读取边界另行盘点'
                elif suffix in {'.py', '.js', '.mjs', '.cjs', '.sh', '.html', '.svg', '.service', '.timer', '.plist'}:
                    source = path.read_text(encoding='utf-8')
                    record['fingerprint'] = digest(source)
                    if suffix == '.py': python_positions(source, builder)
                    elif suffix in {'.js', '.mjs', '.cjs', '.sh'}:
                        foreign_positions(source, builder, 'bash' if suffix == '.sh' else 'javascript')
                    elif suffix in {'.html', '.svg'}:
                        parser = HTMLScripts(builder); parser.feed(source); parser.close()
                        if parser.script is not None: raise ValueError('HTML内嵌脚本未闭合')
                    else:
                        # Launch configuration is an explicit boundary, never marked covered.
                        builder.add('entry', '<launcher>', 1, 0, None, source)
                else:
                    record['classification'] = '未分类；门禁阻断'
                    result['errors'].append({'file': rel, 'code': 'unsupported_source'})
            except (SyntaxError, ValueError, ImportError, UnicodeError) as exc:
                result['errors'].append({'file': rel, 'code': 'parse_error', 'reason': str(exc)})
            result['files'].append(record)
            result['positions'].extend(builder.rows)
    return result


def chinese_name(value):
    # Human-reviewed responsibility labels: never manufacture Chinese-prefix + symbol.
    return isinstance(value, str) and bool(re.search(r'[\u4e00-\u9fff]', value)) and not re.search(r'[A-Za-z_]', value)


def check(current, registered, dictionary):
    issues = list(current['errors'])
    old = {r['id']: r for r in registered['positions']}
    seen = set()
    for row in current['positions']:
        ident = row['id']
        def issue(code): issues.append({'code': code, 'id': ident, 'file': row['file'], 'line': row['line']})
        if ident in seen: issue('duplicate_id')
        seen.add(ident)
        if ident not in old: issue('unregistered')
        elif old[ident]['fingerprint'] != row['fingerprint']: issue('source_changed')
        if row['scope'] == '测试辅助': continue
        entry = dictionary.get(ident, {})
        if not isinstance(entry, dict):
            issue('invalid_approval')
            entry = {}
        if any(key in entry and type(entry[key]) is not bool for key in ('reviewed', 'boundary_approved')): issue('invalid_approval')
        if entry.get('reviewed') is not True or not chinese_name(entry.get('name_zh')): issue('missing_chinese')
        if row['boundary']:
            if entry.get('boundary_approved') is not True: issue('unapproved_boundary')
        elif not row['instrumentation']: issue('not_instrumented')
    for ident in old.keys() - seen: issues.append({'code': 'removed_requires_history', 'id': ident})
    return issues


def main():
    import argparse
    parser = argparse.ArgumentParser(description='全路径目录与接入门禁（不会执行被扫描源码）')
    parser.add_argument('--write', action='store_true', help='刷新候选目录，不自动批准中文名或接入')
    args = parser.parse_args()
    target = ROOT / 'docs/observability/path-catalog.json'
    dictionary_path = target.with_name('path-dictionary.json')
    current = scan()
    registered = json.loads(target.read_text()) if target.exists() else {'positions': []}
    dictionary = json.loads(dictionary_path.read_text()) if dictionary_path.exists() else {}
    issues = check(current, registered, dictionary)
    if args.write:
        target.with_name('path-catalog.candidate.json').write_text(json.dumps(current, ensure_ascii=False, indent=2) + '\n')
    report = {'positions': len(current['positions']), 'files': len(current['files']),
              'issues_by_code': dict(Counter(i['code'] for i in issues)), 'issues': issues}
    target.with_name('path-gaps.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({k: v for k, v in report.items() if k != 'issues'}, ensure_ascii=False))
    return 1 if issues else 0


if __name__ == '__main__':
    raise SystemExit(main())
