"""Offline identities and conservative CPython position evidence.

Inventory IDs are revision-local locators only. Persistent IDs are random and
never derived from occurrence ordinals. Ambiguous edits produce explicit review
conflicts; removed identities are not resurrected automatically. This module
neither imports inspected application modules nor installs monitoring.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import ast
import dis
import hashlib
import json
import types
import uuid
from pathlib import Path
from app.observability.paths import chinese_name


def _key(row, parent):
    anchor = row['symbol'] if row['kind'] in {'module', 'function'} else row.get('identity_anchor', row['fingerprint'])
    return (row['file'], parent, row['kind'], row['symbol'], anchor, row.get('path_role'))


def reconcile(rows, previous=None, *, manual=None, names=None, reviewer=None):
    """Return immutable-style next revision; caller owns durable atomic storage.

    manual maps *current inventory locator IDs* to previous active stable IDs.
    Names require an explicit reviewer and are separate from structural identity.
    Modules and uniquely named functions retain identity across body edits;
    other nodes retain it only with an identical AST under the same stable parent.
    Duplicate candidates never use source order to guess an identity.
    """
    previous = previous or {'active': [], 'history': [], 'revision': 0}
    manual, names = manual or {}, names or {}
    if names and (type(reviewer) is not str or not reviewer.strip()):
        raise ValueError('name review requires reviewer identity')
    if manual and (type(reviewer) is not str or not reviewer.strip()):
        raise ValueError('manual identity migration requires reviewer identity')
    if len({r['id'] for r in rows}) != len(rows):
        raise ValueError('duplicate inventory locator')
    old_by_id = {r['stable_id']: r for r in previous['active']}
    if set(manual) - {r['id'] for r in rows} or set(manual.values()) - set(old_by_id):
        raise ValueError('manual mapping must reference current locator and previous active identity')
    if len(set(manual.values())) != len(manual):
        raise ValueError('manual mapping cannot reuse an identity')
    old_by_locator = {r['id']: r for r in previous['active']}
    old_index = defaultdict(list)
    for r in previous['active']:
        old_index[_key(r, r.get('stable_parent_id'))].append(r)
    # Counts use the source parent locator, never ordinal positions themselves.
    current_counts = Counter(_key(r, r.get('parent_id')) for r in rows)
    active, translated, used, conflicts = [], {}, set(), []
    revision = previous['revision'] + 1
    history = list(previous['history'])
    for row in rows:
        parent = translated.get(row.get('parent_id'))
        if row.get('parent_id') is not None and parent is None:
            raise ValueError('inventory must be parent-first')
        candidates = old_index[_key(row, parent)]
        old = None
        if row['id'] in manual:
            old = old_by_id[manual[row['id']]]
            history.append({'revision': revision, 'action': 'manual_mapping',
                            'stable_id': old['stable_id'], 'reviewer': reviewer,
                            'from_fingerprint': old['fingerprint'], 'to_fingerprint': row['fingerprint']})
        elif (row['id'] in old_by_locator
              and row.get('source_revision') is not None
              and old_by_locator[row['id']].get('source_revision') == row['source_revision']
              and old_by_locator[row['id']]['fingerprint'] == row['fingerprint']
              and row.get('inventory_schema') is not None
              and old_by_locator[row['id']].get('inventory_schema') == row['inventory_schema']
              and _key(old_by_locator[row['id']], old_by_locator[row['id']].get('stable_parent_id')) == _key(row, parent)):
            # Same complete source revision proves this locator has not moved.
            old = old_by_locator[row['id']]
        elif len(candidates) == 1 and current_counts[_key(row, row.get('parent_id'))] == 1:
            old = candidates[0]
        elif candidates:
            conflicts.append({'locator': row['id'], 'reason': 'ambiguous_identity',
                              'candidates': [r['stable_id'] for r in candidates]})
        if old and old['stable_id'] in used:
            raise ValueError('identity already consumed; resolve all affected manual mappings')
        ident = old['stable_id'] if old else 'position.' + uuid.uuid4().hex
        used.add(ident)
        translated[row['id']] = ident
        entry = dict(row, stable_id=ident, stable_parent_id=parent,
                     name_zh=old.get('name_zh') if old else row.get('name_zh'),
                     name_reviewed=bool(old and old.get('name_reviewed') is True and chinese_name(old.get('name_zh'))
                         and type(old.get('name_reviewer')) is str and old['name_reviewer'].strip()
                         and old.get('name_reviewed_fingerprint') == old['fingerprint'] == row['fingerprint']),
                     name_reviewed_fingerprint=old.get('name_reviewed_fingerprint') if old else None,
                     name_reviewer=old.get('name_reviewer') if old else None)
        if not old:
            history.append({'revision': revision, 'action': 'created', 'stable_id': ident})
        elif old['fingerprint'] != row['fingerprint']:
            history.append({'revision': revision, 'action': 'source_changed', 'stable_id': ident,
                            'from_fingerprint': old['fingerprint'], 'to_fingerprint': row['fingerprint']})
        if ident in names:
            if not chinese_name(names[ident]):
                raise ValueError('reviewed responsibility name must meet Chinese dictionary rules')
            history.append({'revision': revision, 'action': 'name_changed', 'stable_id': ident,
                            'before': entry['name_zh'], 'after': names[ident], 'reviewer': reviewer})
            entry.update(name_zh=names[ident], name_reviewed=True, name_reviewer=reviewer,
                         name_reviewed_fingerprint=row['fingerprint'])
        active.append(entry)
    if set(names) - used:
        raise ValueError('name review references an inactive identity')
    removed = set(old_by_id) - used
    for ident in sorted(removed):
        history.append({'revision': revision, 'action': 'deleted', 'stable_id': ident})
    # Unmatched old/new siblings are an edit ambiguity, not an automatic rename.
    for entry in active:
        if entry['stable_id'] in old_by_id:
            continue
        possible = [r['stable_id'] for r in previous['active']
                    if r['stable_id'] in removed and r['file'] == entry['file']
                    and r['kind'] == entry['kind'] and r.get('stable_parent_id') == entry['stable_parent_id']]
        if possible:
            conflicts.append({'locator': entry['id'], 'reason': 'edit_or_replacement_requires_review',
                              'candidates': possible})
    return {'schema': 1, 'revision': revision, 'active': active, 'history': history,
            'conflicts': conflicts, 'identity_review_complete': not conflicts,
            'names_review_complete': all(r['name_reviewed'] for r in active)}


def map_code(code, rows, *, source):
    """Produce evidence only, not coverage certification.

    Every mapping below has an explicit native offset or control-flow edge.
    Cleanup traversal never crosses another expression evaluation. Value BoolOp
    decisions require a retaining COPY, discard POP_TOP and a fallthrough into
    the next operand. Decorator applications are separated from factory calls
    by the definition-code construction and binding instructions. Unsupported or
    ambiguous positions remain gaps; a co-located event may witness multiple
    positions but never creates independent spans or proves dynamic coverage.
    """
    if any(Path(r['file']).resolve() != Path(code.co_filename).resolve() for r in rows):
        raise ValueError('inventory/code file ownership mismatch')
    source_revision = hashlib.sha256(source.encode()).hexdigest()
    expected = compile(source, code.co_filename, 'exec', dont_inherit=True)
    if code_digest(expected) != code_digest(code) or any(r.get('source_revision') != source_revision for r in rows):
        raise ValueError('source/code/inventory revision mismatch')
    by_id = {r['id']: r for r in rows}
    children = defaultdict(list)
    for row in rows:
        children[row.get('parent_id')].append(row)
    dead_spans = []
    source_tree = ast.parse(source)
    for node in ast.walk(source_tree):
        if isinstance(node, (ast.If, ast.IfExp, ast.While)) and isinstance(node.test, ast.Constant):
            if isinstance(node, ast.While):
                dead = node.body if not node.test.value else []
            else:
                dead = node.orelse if node.test.value else node.body
                if not isinstance(dead, list):
                    dead = [dead]
            for child in dead:
                dead_spans.append(((child.lineno, child.col_offset), (child.end_lineno, child.end_col_offset)))
    def node_span(node):
        return (node.lineno, node.col_offset, node.end_lineno, node.end_col_offset)

    ast_nodes = {(type(n).__name__, node_span(n)): n for n in ast.walk(source_tree)
                 if hasattr(n, 'lineno') and hasattr(n, 'end_lineno')}

    def instruction_inside(ins, bounds):
        p = ins.positions
        return (None not in (p.lineno, p.col_offset, p.end_lineno, p.end_col_offset)
                and bounds[:2] <= (p.lineno, p.col_offset)
                and (p.end_lineno, p.end_col_offset) <= bounds[2:])

    def first_expression(node):
        # Only language-defined unconditional evaluation prefixes. Unsupported
        # constructs stay pending instead of treating a later action as entry.
        if isinstance(node, (ast.Name, ast.Constant)):
            return node
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
            return first_expression(node.generators[0].iter)
        if isinstance(node, ast.Call):
            return first_expression(node.func)
        if isinstance(node, (ast.Attribute, ast.Subscript, ast.Starred)):
            return first_expression(node.value)
        if isinstance(node, ast.UnaryOp):
            return first_expression(node.operand)
        if isinstance(node, (ast.BinOp, ast.Compare)):
            return first_expression(node.left)
        if isinstance(node, ast.BoolOp):
            return first_expression(node.values[0])
        if isinstance(node, ast.IfExp):
            return first_expression(node.test)
        if isinstance(node, ast.NamedExpr):
            return first_expression(node.value)
        return None

    def expression_entries(node, instructions):
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
            return expression_entries(node.generators[0].iter, instructions)
        first = first_expression(node)
        if first is not None:
            wanted = node_span(first)
            loads = [i for i in instructions if i.opname.startswith('LOAD_')
                     and (i.positions.lineno, i.positions.col_offset, i.positions.end_lineno, i.positions.end_col_offset) == wanted]
            if loads:
                return [i.offset for i in loads]
        # Literal packing/folding, f-strings and generator construction can
        # emit an earlier BUILD/LOAD than their first source child. Inspect the
        # compiler's actual prefix, never a source-order guess about children.
        if not isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.JoinedStr,
                                 ast.GeneratorExp, ast.Yield, ast.YieldFrom, ast.Await, ast.BinOp, ast.Call,
                                 ast.Attribute, ast.Subscript, ast.Compare, ast.IfExp, ast.BoolOp, ast.UnaryOp)):
            return []
        bounds = node_span(node)
        contained = [(n, i) for n, i in enumerate(instructions)
                     if instruction_inside(i, bounds) and i.opname not in {'NOP', 'CACHE', 'EXTENDED_ARG', 'RESUME'}]
        if not contained:
            return []
        _, first_ins = contained[0]
        signature = (first_ins.opname, first_ins.positions)
        copies = [(n, i) for n, i in contained if (i.opname, i.positions) == signature
                  and (n == 0 or not instruction_inside(instructions[n - 1], bounds))]
        # Repeated instructions with a shared coarse source span (e.g. f-string
        # constants) are internal; only an entry from outside the region counts.
        if not copies or copies[0][1].offset != first_ins.offset:
            return []
        return [i.offset for n, i in copies]

    def cleaned_target(instructions, destination):
        by_offset = {i.offset: n for n, i in enumerate(instructions)}
        seen = set()
        while destination in by_offset and destination not in seen:
            seen.add(destination)
            n = by_offset[destination]; ins = instructions[n]
            if ins.opname in {'JUMP_FORWARD', 'JUMP_BACKWARD', 'JUMP_BACKWARD_NO_INTERRUPT'}:
                destination = ins.argval
            elif ins.opname in {'SWAP', 'COPY', 'POP_TOP', 'NOP'} and n + 1 < len(instructions):
                destination = instructions[n + 1].offset
            else:
                return ins
        return None

    codes = []
    def collect(c):
        codes.append(c)
        for child in c.co_consts:
            if isinstance(child, types.CodeType):
                collect(child)
    collect(code)
    revisions = {id(c): code_digest(c) for c in codes}
    revision_counts = Counter(revisions.values())
    lambda_bindings = defaultdict(list)
    call_owners = defaultdict(dict)
    instruction_lists = {id(c): tuple(dis.get_instructions(c)) for c in codes}
    for parent_code in codes:
        for ins in instruction_lists[id(parent_code)]:
            if ins.opname in {'CALL', 'CALL_FUNCTION_EX'}:
                p = ins.positions
                call_owners[(p.lineno, p.col_offset, p.end_lineno, p.end_col_offset)][id(parent_code)] = parent_code
            if ins.opname == 'LOAD_CONST' and isinstance(ins.argval, types.CodeType) and ins.argval.co_name in {'<lambda>', '<genexpr>'}:
                p = ins.positions
                lambda_bindings[(p.lineno, p.col_offset, p.end_lineno, p.end_col_offset)].append(ins.argval)
    # Decorator factory evaluation and its later implicit application share
    # source coordinates. The matching definition-code load separates phases;
    # reset on its binding store so copied finally definitions stay distinct.
    implicit_applications = defaultdict(set)
    decorator_owners = defaultdict(dict)
    decorator_triggers = defaultdict(list)
    definitions = {}
    decorator_definitions = defaultdict(list)
    for definition in ast.walk(source_tree):
        if not isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) or not definition.decorator_list:
            continue
        definition_span = (definition.lineno, definition.col_offset, definition.end_lineno, definition.end_col_offset)
        definitions[definition_span] = definition.name
        for decorator in definition.decorator_list:
            span = (decorator.lineno, decorator.col_offset, decorator.end_lineno, decorator.end_col_offset)
            decorator_definitions[span].append(definition_span)
    for parent_code in codes:
        constructed = set()
        for ins in instruction_lists[id(parent_code)]:
            p = ins.positions; span = (p.lineno, p.col_offset, p.end_lineno, p.end_col_offset)
            if (ins.opname == 'LOAD_CONST' and isinstance(ins.argval, types.CodeType)
                and definitions.get(span) == ins.argval.co_name):
                constructed.add(span)
            elif ins.opname.startswith('STORE_') and definitions.get(span) == ins.argval:
                constructed.discard(span)
            elif ins.opname in {'CALL', 'CALL_FUNCTION_EX'}:
                for definition_span in decorator_definitions.get(span, ()):
                    if definition_span in constructed:
                        implicit_applications[id(parent_code)].add(ins.offset)
                        decorator_owners[definition_span][id(parent_code)] = parent_code
                        decorator_triggers[(definition_span, id(parent_code))].append(ins.offset)
    index = defaultdict(list)
    for c in codes:
        index[c.co_qualname.replace('.<locals>.', '.')].append(c)
    positions = {}
    allowed = {'Assign', 'AnnAssign', 'AugAssign', 'Return', 'Delete', 'Import', 'ImportFrom', 'Expr', 'Raise', 'Break', 'Continue'}
    for row in rows:
        result = {'status': 'unmapped', 'triggers': [], 'meaning': '尚无经验证的执行映射', 'gap_class': 'rule_pending_or_ambiguous'}
        positions[row['stable_id']] = result
        if (row.get('inventory_origin') == 'ast_list_container' and row['kind'] == 'branch_arm'
            and not row.get('ast_type') and not row.get('path_role')
            and row.get('block_role') in {'body', 'orelse'}
            and row.get('identity_anchor') == 'block:' + row['block_role']):
            owner = by_id[row['parent_id']]
            role = None
            if owner.get('ast_type') == 'If':
                role = 'condition_true' if row['block_role'] == 'body' else 'condition_false'
            elif owner.get('ast_type') in {'For', 'While', 'AsyncFor'}:
                role = 'loop_iteration' if row['block_role'] == 'body' else 'loop_exhausted'
            controls = [r['stable_id'] for r in children[owner['id']] if role and r.get('path_role') == role]
            if role is None:
                controls = [owner['stable_id']]
            result.update(status='source_container', gap_class='source_container',
                          covered_by=[r['stable_id'] for r in children[row['id']]],
                          control_edges=controls, container_complete=False,
                          meaning='盘点器合成的源码列表容器；无独立事件、次数或耗时。控制边只说明所属选择，不证明成员执行')
            continue
        location = row['line'], row['column']
        if any(start <= location < end for start, end in dead_spans):
            result.update(gap_class='compiler_eliminated', reason='constant_control_excludes_source_region')
            continue
        source_node = ast_nodes.get((row.get('ast_type'), tuple(row.get(k) for k in ('line', 'column', 'end_line', 'end_column'))))
        if isinstance(source_node, (ast.Global, ast.Nonlocal)):
            result.update(gap_class='compiler_eliminated', reason='compile_time_scope_declaration')
            continue
        if (isinstance(source_node, ast.AnnAssign) and source_node.value is None
                and isinstance(source_node.target, ast.Name) and row['symbol'] != '<module>'):
            scope = row
            while scope.get('parent_id') and scope.get('kind') not in {'function', 'module'} and scope.get('ast_type') != 'ClassDef':
                scope = by_id[scope['parent_id']]
            if scope.get('kind') == 'function':
                result.update(gap_class='compiler_eliminated', reason='local_name_annotation_has_no_runtime_evaluation')
                continue
        if row.get('path_role') == 'loop_exhausted':
            control = by_id[row['parent_id']]
            loop = ast_nodes.get(('While', tuple(control[k] for k in ('line', 'column', 'end_line', 'end_column'))))
            if isinstance(loop, ast.While) and isinstance(loop.test, ast.Constant) and loop.test.value:
                result.update(gap_class='compiler_eliminated', reason='constant_true_loop_has_no_normal_exhaustion')
                continue
        candidates = index[row['symbol']]
        owner = row
        while owner['kind'] != 'lambda' and owner.get('ast_type') != 'GeneratorExp' and owner.get('parent_id') is not None:
            owner = by_id[owner['parent_id']]
            if owner['kind'] == 'function':
                break
        if owner['kind'] == 'lambda' or owner.get('ast_type') == 'GeneratorExp':
            candidates = lambda_bindings[(owner['line'], owner['column'], owner['end_line'], owner['end_column'])]
        if row.get('ast_type') == 'Call':
            wanted_span = [row['line'], row['column'], row['end_line'], row['end_column']]
            candidates = list(call_owners[tuple(wanted_span)].values())
        elif row['kind'] == 'decorator':
            definition = by_id[row['parent_id']]
            definition_span = tuple(definition[k] for k in ('line', 'column', 'end_line', 'end_column'))
            candidates = list(decorator_owners[definition_span].values())
        if len(candidates) != 1:
            result['reason'] = 'code_owner_ambiguous_or_absent'
            continue
        c = candidates[0]
        revision = revisions[id(c)]
        if revision_counts[revision] > 1:
            result['reason'] = 'identical_code_objects_require_creation_route'
            continue
        def trigger(event, **extra):
            return dict(event=event, code_qualname=c.co_qualname, code_revision=revision,
                        code_revision_algorithm=CODE_REVISION_ALGORITHM, **extra)
        event = {'function_enter': 'PY_START', 'function_return': 'PY_RETURN',
                 'function_exception': 'PY_UNWIND'}.get(row.get('path_role'))
        if event and by_id[row['parent_id']]['kind'] not in {'function', 'lambda'}:
            result['reason'] = 'anonymous_code_owner_unresolved'
            continue
        if row['kind'] in {'module', 'function', 'lambda'} or row.get('ast_type') in {'GeneratorExp', 'ClassDef'} or event:
            result.update(status='mapped', triggers=[trigger(event or 'PY_START')], meaning='原生函数或模块生命周期事件')
        elif row.get('ast_type') in {'ListComp', 'DictComp', 'SetComp'}:
            node = ast_nodes.get((row['ast_type'], tuple(row[k] for k in ('line', 'column', 'end_line', 'end_column'))))
            offsets = expression_entries(node.generators[0].iter, instruction_lists[id(c)]) if node else []
            if offsets:
                result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=o) for o in offsets],
                              meaning='开始求值推导式最外层可迭代对象；空输入和求值异常仍记录进入')
            else:
                result['reason'] = 'comprehension_entry_unresolved'
        elif row.get('ast_type') == 'Pass':
            wanted = (row['line'], row['column'], row['end_line'], row['end_column'])
            offsets = [i.offset for i in instruction_lists[id(c)] if i.opname == 'NOP'
                       and (i.positions.lineno, i.positions.col_offset, i.positions.end_lineno, i.positions.end_col_offset) == wanted]
            if offsets:
                result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=o) for o in offsets],
                              meaning='执行解释器为此pass保留的精确NOP')
            else:
                result['reason'] = 'pass_has_no_distinct_nop'
        elif row.get('ast_type') == 'Try':
            wanted = [row['line'], row['column'], row['end_line'], row['end_column']]
            offsets = [i.offset for i in instruction_lists[id(c)] if i.opname == 'NOP'
                       and [i.positions.lineno, i.positions.col_offset, i.positions.end_lineno, i.positions.end_col_offset] == wanted]
            if offsets:
                result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=o) for o in offsets],
                              meaning='解释器执行保留下来的try入口指令；异常处理与清理分别观测')
            else:
                node = source_node.body[0] if isinstance(source_node, ast.Try) and source_node.body else None
                value = (node.value if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Expr, ast.Return)) else
                         node.test if isinstance(node, ast.If) else
                         node.iter if isinstance(node, (ast.For, ast.AsyncFor)) else
                         node.exc if isinstance(node, ast.Raise) else None)
                offsets = expression_entries(value, instruction_lists[id(c)]) if value else []
                if offsets:
                    result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=o) for o in offsets],
                                  meaning='try无独立NOP时，关联首条受保护语句的实际求值入口')
                else:
                    result['reason'] = 'try_entry_opcode_absent_or_unresolved'
        elif row.get('ast_type') in {'Yield', 'YieldFrom'} or str(row.get('path_role', '')).startswith('yield_'):
            parent = row if row.get('ast_type') in {'Yield', 'YieldFrom'} else by_id[row['parent_id']]
            wanted = [parent['line'], parent['column'], parent['end_line'], parent['end_column']]
            role = row.get('path_role', 'yield_suspend')
            opcode, native = {'yield_suspend': ('YIELD_VALUE', 'PY_YIELD'),
                              'yield_resume': ('RESUME', 'PY_RESUME'),
                              'yield_throw': ('YIELD_VALUE', 'PY_THROW'),
                              'yield_delegation_complete': ('END_SEND', 'INSTRUCTION')}[role]
            triggers = [trigger(native, offset=i.offset) for i in instruction_lists[id(c)]
                        if i.opname == opcode and [i.positions.lineno, i.positions.col_offset,
                        i.positions.end_lineno, i.positions.end_col_offset] == wanted]
            if triggers:
                result.update(status='mapped', triggers=triggers, meaning='生成器实际暂停、恢复、异常注入或委托结束事件')
            else:
                result['reason'] = 'generator_protocol_opcode_absent'
        elif row.get('ast_type') == 'ExceptHandler':
            wanted = [row['line'], row['column'], row['end_line'], row['end_column']]
            instructions = instruction_lists[id(c)]; triggers = []
            for n, ins in enumerate(instructions):
                p = ins.positions
                if [p.lineno, p.col_offset, p.end_lineno, p.end_col_offset] != wanted:
                    continue
                if ins.opname == 'CHECK_EXC_MATCH' and n + 2 < len(instructions):
                    decision = instructions[n + 1]
                    if decision.opname in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE'}:
                        triggers.append(trigger('BRANCH', offset=decision.offset,
                            destination=decision.argval if decision.opname == 'POP_JUMP_IF_TRUE' else instructions[n + 2].offset))
                elif row.get('handler_is_bare') and ins.opname == 'POP_TOP':
                    triggers.append(trigger('INSTRUCTION', offset=ins.offset))
            if triggers:
                result.update(status='mapped', triggers=triggers, meaning='异常处理器实际匹配选中；不表示处理成功')
            else:
                result['reason'] = 'exception_selection_opcode_absent'
        elif row['kind'] == 'context' or str(row.get('path_role', '')).startswith('context_'):
            parent = row if row['kind'] == 'context' else by_id[row['parent_id']]
            if parent.get('ast_type') != 'With':
                result['reason'] = 'async_context_rule_pending'
                continue
            wanted = [parent['line'], parent['column'], parent['end_line'], parent['end_column']]
            role = row.get('path_role', 'context_enter_attempt')
            instructions = instruction_lists[id(c)]; triggers = []
            for n, ins in enumerate(instructions[:-1]):
                p = ins.positions
                if [p.lineno, p.col_offset, p.end_lineno, p.end_col_offset] != wanted:
                    continue
                if ins.opname == 'BEFORE_WITH' and role in {'context_enter_attempt', 'context_entered'}:
                    triggers.append(trigger('INSTRUCTION', offset=ins.offset if role == 'context_enter_attempt' else instructions[n + 1].offset))
                elif ins.opname in {'CALL', 'WITH_EXCEPT_START'} and role in {'context_exit_attempt', 'context_exited'}:
                    triggers.append(trigger('INSTRUCTION', offset=ins.offset if role == 'context_exit_attempt' else instructions[n + 1].offset))
                elif ins.opname == 'WITH_EXCEPT_START' and role in {'context_exception_suppressed', 'context_exception_propagated'}:
                    decision = instructions[n + 1]
                    if decision.opname in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE'}:
                        taken = (role == 'context_exception_suppressed') == (decision.opname == 'POP_JUMP_IF_TRUE')
                        triggers.append(trigger('BRANCH', offset=decision.offset,
                            destination=decision.argval if taken else instructions[n + 2].offset))
            if triggers:
                result.update(status='mapped', triggers=triggers,
                              meaning='上下文协议执行位置；entered/exited仅证明协议方法返回，抑制决定单列')
            else:
                result['reason'] = 'context_protocol_opcode_absent'
        elif (row.get('path_role') == 'loop_iteration'
              and by_id[row['parent_id']].get('ast_type') == 'While'
              and isinstance(ast_nodes.get(('While', tuple(by_id[row['parent_id']][k] for k in ('line', 'column', 'end_line', 'end_column')))).test, ast.Constant)
              and ast_nodes[('While', tuple(by_id[row['parent_id']][k] for k in ('line', 'column', 'end_line', 'end_column')))].test.value):
            control = by_id[row['parent_id']]
            loop = ast_nodes[('While', tuple(control[k] for k in ('line', 'column', 'end_line', 'end_column')))]
            instructions = instruction_lists[id(c)]
            bounds = (loop.body[0].lineno, loop.body[0].col_offset, loop.body[-1].end_lineno, loop.body[-1].end_col_offset)
            matches = [i for i in instructions if instruction_inside(i, bounds) and i.opname not in {'NOP', 'RESUME'}]
            # A single lexical loop copy with all backward iteration edges
            # returning to the same first body instruction is proved directly.
            if matches:
                entry = matches[0]
                back = [i for i in instructions if i.opname in {'JUMP_BACKWARD', 'JUMP_BACKWARD_NO_INTERRUPT'}
                        and instruction_inside(i, node_span(loop))]
                if back and all(i.argval == entry.offset for i in back):
                    result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=entry.offset)],
                                  meaning='恒真循环实际开始本轮循环体；不制造不存在的自然耗尽事件')
            if result['status'] != 'mapped':
                result['reason'] = 'constant_loop_body_entry_unresolved'
        elif row.get('path_role') in {'condition_true', 'condition_false', 'loop_iteration', 'loop_exhausted'}:
            parent = by_id[row['parent_id']]
            instructions = instruction_lists[id(c)]
            edges = []
            control_node = ast_nodes.get((parent.get('ast_type'), tuple(parent.get(k) for k in ('line', 'column', 'end_line', 'end_column'))))
            test_node = getattr(control_node, 'test', None)
            atomic_test = (isinstance(test_node, (ast.Call, ast.Compare, ast.Name, ast.Attribute, ast.Subscript))
                and not any(isinstance(n, (ast.BoolOp, ast.IfExp, ast.Lambda, ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp))
                            or isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not)
                            or isinstance(n, ast.Compare) and len(n.ops) != 1 for n in ast.walk(test_node)))
            for n, ins in enumerate(instructions[:-1]):
                p = ins.positions
                span = [p.lineno, p.col_offset, p.end_lineno, p.end_col_offset]
                role = row['path_role']
                if parent.get('ast_type') == 'For' and ins.opname == 'FOR_ITER' and span == [parent['line'], parent['column'], parent['end_line'], parent['end_column']]:
                    target = ins.argval
                    target_index = next((j for j, v in enumerate(instructions) if v.offset == target), None)
                    if target_index is not None and instructions[target_index].opname == 'END_FOR':
                        target = instructions[target_index + 1].offset
                    destination = instructions[n + 1].offset if role == 'loop_iteration' else target
                    edges.append(trigger('BRANCH', offset=ins.offset, destination=destination))
                elif atomic_test and span == parent.get('test_span') and ins.opname in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE'}:
                    # Exact atomic final decision, even when the destination
                    # cleans an exception/context stack with the test's span.
                    want_true = role in {'condition_true', 'loop_iteration'}
                    taken = want_true == (ins.opname == 'POP_JUMP_IF_TRUE')
                    edges.append(trigger('BRANCH', offset=ins.offset,
                                         destination=ins.argval if taken else instructions[n + 1].offset))
                elif parent.get('test_span') and parent.get('body_span') and ins.opname in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE', 'POP_JUMP_IF_NONE', 'POP_JUMP_IF_NOT_NONE'}:
                    test = parent['test_span']; body = parent['body_span']
                    inside = lambda p, bounds: (p.lineno is not None and p.col_offset is not None
                        and (bounds[0], bounds[1]) <= (p.lineno, p.col_offset)
                        and (p.end_lineno, p.end_col_offset) <= (bounds[2], bounds[3]))
                    if not inside(ins.positions, test):
                        continue
                    for destination in (ins.argval, instructions[n + 1].offset):
                        target = next((i for i in instructions if i.offset == destination), None)
                        # Chained comparison failure first cleans its retained
                        # operand stack. Follow only deterministic cleanup;
                        # never cross an operand evaluation or another branch.
                        seen = set()
                        while target is not None and inside(target.positions, test) and target.offset not in seen:
                            seen.add(target.offset)
                            if target.opname in {'JUMP_FORWARD', 'JUMP_BACKWARD', 'JUMP_BACKWARD_NO_INTERRUPT'}:
                                target = next((i for i in instructions if i.offset == target.argval), None)
                            elif target.opname in {'SWAP', 'COPY', 'POP_TOP', 'NOP'}:
                                j = next(j for j, i in enumerate(instructions) if i.offset == target.offset)
                                target = instructions[j + 1] if j + 1 < len(instructions) else None
                            else:
                                break
                        if target is None or target.positions.lineno is None:
                            continue
                        # CPython labels the end-of-function implicit None
                        # return with the test span on its false edge. It is
                        # terminal control flow, not another operand evaluation.
                        implicit_false_return = (inside(target.positions, test)
                            and target.opname == 'RETURN_CONST' and target.argval is None)
                        if inside(target.positions, test) and not implicit_false_return:
                            continue
                        true_edge = inside(target.positions, body)
                        false_edge = (implicit_false_return
                            or (target.positions.lineno, target.positions.col_offset) >= (body[2], body[3])
                            or (target.positions.end_lineno, target.positions.end_col_offset) <= (parent['line'], parent['column'])
                            or target.opname == 'FOR_ITER' and not true_edge)
                        wanted_true = role in {'condition_true', 'loop_iteration'}
                        if (wanted_true and true_edge) or (not wanted_true and false_edge):
                            edges.append(trigger('BRANCH', offset=ins.offset, destination=destination))
                elif parent.get('simple_test') and span == parent.get('test_span') and ins.opname in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE'}:
                    want_true = role in {'condition_true', 'loop_iteration'}
                    taken = want_true == (ins.opname == 'POP_JUMP_IF_TRUE')
                    edges.append(trigger('BRANCH', offset=ins.offset, destination=ins.argval if taken else instructions[n + 1].offset))
            if edges:
                result.update(status='mapped', triggers=edges, meaning='解释器实际选择的控制流边')
            else:
                result['reason'] = 'optimized_away_or_complex_condition_pending'
        elif row.get('path_role') in {'comparison_stop', 'comparison_continue'}:
            parent = by_id[row['parent_id']]
            wanted = [parent['line'], parent['column'], parent['end_line'], parent['end_column']]
            instructions = instruction_lists[id(c)]; count = -1; edges = []
            for n, ins in enumerate(instructions[:-1]):
                p = ins.positions
                if [p.lineno, p.col_offset, p.end_lineno, p.end_col_offset] != wanted:
                    continue
                if ins.opname in {'COMPARE_OP', 'IS_OP', 'CONTAINS_OP'}:
                    count = (count + 1) % parent['comparison_count']
                elif ins.opname in {'POP_JUMP_IF_FALSE', 'POP_JUMP_IF_TRUE'} and count == row.get('decision_index', 0):
                    want_true = row['path_role'] == 'comparison_continue'
                    taken = want_true == (ins.opname == 'POP_JUMP_IF_TRUE')
                    edges.append(trigger('BRANCH', offset=ins.offset,
                                         destination=ins.argval if taken else instructions[n + 1].offset))
            if edges:
                result.update(status='mapped', triggers=edges, meaning='链式比较中当前比较实际决定停止或继续求值')
            else:
                result['reason'] = 'comparison_edge_absent_or_unresolved'
        elif row.get('path_role') in {'comprehension_iteration', 'comprehension_exhausted', 'comprehension_filter_true', 'comprehension_filter_false'}:
            parent = by_id[row['parent_id']]; role = row['path_role']
            instructions = instruction_lists[id(c)]; edges = []; uncertain_filter_exit = False
            for n, ins in enumerate(instructions[:-1]):
                if role in {'comprehension_iteration', 'comprehension_exhausted'}:
                    target = instructions[n + 1].positions
                    if ins.opname != 'FOR_ITER' or [target.lineno, target.col_offset, target.end_lineno, target.end_col_offset] != parent.get('target_span'):
                        continue
                    target_offset = ins.argval
                    j = next((j for j, i in enumerate(instructions) if i.offset == target_offset), None)
                    if j is not None and instructions[j].opname == 'END_FOR':
                        target_offset = instructions[j + 1].offset
                    edges.append(trigger('BRANCH', offset=ins.offset,
                        destination=instructions[n + 1].offset if role == 'comprehension_iteration' else target_offset))
                else:
                    filters = parent.get('filter_spans', []); decision = row.get('decision_index', 0)
                    if decision >= len(filters) or not instruction_inside(ins, tuple(filters[decision])):
                        continue
                    if ins.opname not in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE', 'POP_JUMP_IF_NONE', 'POP_JUMP_IF_NOT_NONE'}:
                        continue
                    loop_offsets = {i.offset for j, i in enumerate(instructions[:-1])
                                    if i.opname == 'FOR_ITER' and [instructions[j + 1].positions.lineno, instructions[j + 1].positions.col_offset, instructions[j + 1].positions.end_lineno, instructions[j + 1].positions.end_col_offset] == parent.get('target_span')}
                    comp = next((node for node in ast.walk(source_tree)
                                 if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp))
                                 and any(list(node_span(g.target)) == parent.get('target_span') for g in node.generators)), None)
                    success = []
                    if comp:
                        gi = next(j for j, g in enumerate(comp.generators) if list(node_span(g.target)) == parent.get('target_span'))
                        if decision + 1 < len(filters):
                            success = [tuple(filters[decision + 1])]
                        elif gi + 1 < len(comp.generators):
                            success = [node_span(comp.generators[gi + 1].iter)]
                        else:
                            success = [node_span(comp.key)] if isinstance(comp, ast.DictComp) else [node_span(comp.elt)]
                    for destination in (ins.argval, instructions[n + 1].offset):
                        target = cleaned_target(instructions, destination)
                        if target is None:
                            uncertain_filter_exit = True
                            continue
                        false_edge = target.offset in loop_offsets
                        true_edge = any(instruction_inside(target, bounds) for bounds in success)
                        if not false_edge and not true_edge and not instruction_inside(target, tuple(filters[decision])):
                            uncertain_filter_exit = True
                        if (role == 'comprehension_filter_true' and true_edge or
                            role == 'comprehension_filter_false' and false_edge):
                            edges.append(trigger('BRANCH', offset=ins.offset, destination=destination))
            if edges and not uncertain_filter_exit:
                result.update(status='mapped', triggers=edges, meaning='推导式实际迭代或过滤选择')
            else:
                result['reason'] = 'comprehension_edge_absent_or_unresolved'
        elif row.get('path_role') in {'short_circuit_stop', 'short_circuit_continue'}:
            parent = by_id[row['parent_id']]
            operand_spans = parent.get('operand_spans', [])
            decision = row.get('decision_index', 0)
            edges = []
            instructions = instruction_lists[id(c)]
            controls = parent.get('operand_has_control', [])
            if decision < len(operand_spans) and decision < len(controls) and not controls[decision]:
                wanted = operand_spans[decision]
                for n, ins in enumerate(instructions[:-1]):
                    p = ins.positions
                    if [p.lineno, p.col_offset, p.end_lineno, p.end_col_offset] != wanted:
                        continue
                    if ins.opname not in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE'}:
                        continue
                    stop_true = parent.get('boolean_operator') == 'Or'
                    selected_true = stop_true if row['path_role'] == 'short_circuit_stop' else not stop_true
                    taken = selected_true == (ins.opname == 'POP_JUMP_IF_TRUE')
                    edges.append(trigger('BRANCH', offset=ins.offset,
                                         destination=ins.argval if taken else instructions[n + 1].offset))
            if not edges and operand_spans:
                # Value-producing BoolOp jumps carry the whole expression span.
                # Each compiler copy must have a complete retaining decision
                # sequence; unproved or optimized operands stay pending.
                span = [parent['line'], parent['column'], parent['end_line'], parent['end_column']]
                jumps = [(n, ins) for n, ins in enumerate(instructions[:-1])
                         if ins.opname in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE'}
                         and [ins.positions.lineno, ins.positions.col_offset, ins.positions.end_lineno, ins.positions.end_col_offset] == span]
                def retains_value_and_advances(pair, operand_index):
                    n, ins = pair
                    next_span = operand_spans[operand_index + 1]
                    if n < 1 or n + 2 >= len(instructions):
                        return False
                    if ins.opname != ('POP_JUMP_IF_TRUE' if parent.get('boolean_operator') == 'Or' else 'POP_JUMP_IF_FALSE'):
                        return False
                    before, discard, following = instructions[n - 1], instructions[n + 1], instructions[n + 2]
                    p = following.positions
                    return (before.opname == 'COPY' and before.argval == 1 and discard.opname == 'POP_TOP'
                            and p.lineno is not None and p.col_offset is not None
                            and (next_span[0], next_span[1]) <= (p.lineno, p.col_offset)
                            and (p.end_lineno, p.end_col_offset) <= (next_span[2], next_span[3]))
                width = len(operand_spans) - 1
                if (width and jumps and len(jumps) % width == 0 and decision < width
                    and all(retains_value_and_advances(pair, i % width) for i, pair in enumerate(jumps))):
                    for base in range(0, len(jumps), width):
                        n, ins = jumps[base + decision]
                        edges.append(trigger('BRANCH', offset=ins.offset,
                            destination=ins.argval if row['path_role'] == 'short_circuit_stop' else instructions[n + 1].offset))
            if not edges and decision + 1 < len(operand_spans):
                operand = tuple(operand_spans[decision])
                whole = (parent['line'], parent['column'], parent['end_line'], parent['end_column'])
                node = ast_nodes.get(('BoolOp', whole))
                next_entries = set(expression_entries(node.values[decision + 1], instructions)) if node else set()
                outcomes = {'short_circuit_stop': [], 'short_circuit_continue': []}
                ambiguous = False
                for n, ins in enumerate(instructions[:-1]):
                    if not instruction_inside(ins, operand) or ins.opname not in {'POP_JUMP_IF_TRUE', 'POP_JUMP_IF_FALSE', 'POP_JUMP_IF_NONE', 'POP_JUMP_IF_NOT_NONE'}:
                        continue
                    for destination in (ins.argval, instructions[n + 1].offset):
                        target = cleaned_target(instructions, destination)
                        if target is not None and instruction_inside(target, operand):
                            continue  # Still evaluating this operand, not a result.
                        selected = None
                        if target is not None and target.offset in next_entries:
                            selected = 'short_circuit_continue'
                        elif target is not None and target.positions.lineno is not None and not instruction_inside(target, whole):
                            selected = 'short_circuit_stop'
                        else:
                            ambiguous = True
                        if selected:
                            outcomes[selected].append(trigger('BRANCH', offset=ins.offset, destination=destination))
                if not ambiguous and all(outcomes.values()):
                    edges = outcomes[row['path_role']]
            if edges:
                result.update(status='mapped', triggers=edges, meaning='短路运算中此操作数实际决定停止或继续求值')
            else:
                result['reason'] = 'compound_operand_rule_pending'
        elif row['kind'] == 'decorator':
            definition = by_id[row['parent_id']]
            definition_span = tuple(definition[k] for k in ('line', 'column', 'end_line', 'end_column'))
            offsets = decorator_triggers[(definition_span, id(c))]
            result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=o) for o in offsets],
                          meaning='把已求值的装饰器应用到刚创建的函数或类；工厂求值单独记录')
        elif row.get('ast_type') == 'Call':
            span = [row['line'], row['column'], row['end_line'], row['end_column']]
            offsets = [i.offset for i in instruction_lists[id(c)]
                       if i.opname in {'CALL', 'CALL_FUNCTION_EX'} and i.offset not in implicit_applications[id(c)]
                       and [i.positions.lineno, i.positions.col_offset, i.positions.end_lineno, i.positions.end_col_offset] == span]
            if offsets:
                result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=o) for o in offsets],
                              meaning='参数求值完成后开始调用；不代表调用成功返回')
            else:
                result['reason'] = 'call_opcode_absent_or_unresolved'
        elif row['kind'] == 'cleanup' and row.get('end_line'):
            start = row['line'], row['column']; end = row['end_line'], row['end_column']
            instructions = instruction_lists[id(c)]; groups = []; previous = None
            for n, ins in enumerate(instructions):
                p = ins.positions
                if None in (p.lineno, p.col_offset, p.end_lineno, p.end_col_offset):
                    continue
                if start <= (p.lineno, p.col_offset) and (p.end_lineno, p.end_col_offset) <= end:
                    if previous is None or n != previous + 1:
                        groups.append([])
                    groups[-1].append(ins)
                    previous = n
            triggers = []
            for group in groups:
                meaningful = [i for i in group if i.opname not in {'NOP', 'RERAISE', 'RETURN_VALUE', 'RETURN_CONST', 'PUSH_EXC_INFO', 'POP_EXCEPT', 'COPY'}]
                if meaningful:
                    triggers.append(trigger('INSTRUCTION', offset=meaningful[0].offset))
            if triggers:
                result.update(status='mapped', triggers=triggers, meaning='开始执行本收尾块的实际编译副本；不代表收尾成功')
            else:
                result['reason'] = 'no_executable_cleanup_action'
        elif row.get('ast_type') in allowed:
            start = row['line'], row['column']
            end = row['end_line'], row['end_column']
            instructions = instruction_lists[id(c)]
            matches = []
            for n, instruction in enumerate(instructions):
                p = instruction.positions
                if None in (p.lineno, p.col_offset, p.end_lineno, p.end_col_offset):
                    continue
                if instruction.opname in {'NOP', 'RESUME', 'CACHE', 'EXTENDED_ARG'}:
                    continue
                if start <= (p.lineno, p.col_offset) and (p.end_lineno, p.end_col_offset) <= end:
                    matches.append((n, instruction.offset))
            # Multiple copied ranges (e.g. finally) require explicit edge mapping.
            if matches and all(b[0] == a[0] + 1 for a, b in zip(matches, matches[1:])):
                result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=matches[0][1])],
                              meaning='开始执行此语句；不代表语句成功完成')
            else:
                node = ast_nodes.get((row['ast_type'], (start[0], start[1], end[0], end[1])))
                value = getattr(node, 'value', None) if row['ast_type'] in {'Assign', 'AnnAssign', 'Return', 'Expr'} else None
                offsets = expression_entries(value, instructions) if value else []
                meaning = '开始求值此语句的值表达式；各编译副本使用各自源入口'
                if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                    offsets = expression_entries(node.target, instructions)
                    meaning = '增强赋值开始读取原目标；目标查找失败也保留真实进入事件'
                elif isinstance(node, ast.Return) and (node.value is None or isinstance(node.value, ast.Constant)):
                    exact = {node_span(node)}
                    if node.value is not None:
                        exact.add(node_span(node.value))
                    nops = [i.offset for i in instructions if i.opname == 'NOP'
                            and (i.positions.lineno, i.positions.col_offset, i.positions.end_lineno, i.positions.end_col_offset) in exact]
                    returns = [i.offset for i in instructions if i.opname == 'RETURN_CONST'
                               and (i.positions.lineno, i.positions.col_offset, i.positions.end_lineno, i.positions.end_col_offset) in exact]
                    # Before deferred finally/with cleanup CPython preserves a
                    # source NOP. Do not replace this entry by the later return.
                    # Mixed prefix forms remain pending rather than guessing
                    # which terminal belongs to which compiled copy.
                    offsets = nops if not returns else returns if not nops else []
                    meaning = '常量或空返回的精确源入口；清理前NOP与最终返回不重复计数'
                if offsets:
                    result.update(status='mapped', triggers=[trigger('INSTRUCTION', offset=o) for o in offsets],
                                  meaning=meaning)
                else:
                    result['reason'] = 'optimized_away_or_noncontiguous_evidence'
        else:
            result['reason'] = 'semantic_edge_rule_pending'
    def resolved(position):
        return (position['status'] == 'mapped' or position.get('gap_class') == 'compiler_eliminated'
                or position['status'] == 'source_container' and position['container_complete'])
    decision_roles = {
        'If': {'condition_true', 'condition_false'},
        'IfExp': {'condition_true', 'condition_false'},
        'For': {'loop_iteration', 'loop_exhausted'},
        'While': {'loop_iteration', 'loop_exhausted'},
        'BoolOp': {'short_circuit_stop', 'short_circuit_continue'},
        'Compare': {'comparison_stop', 'comparison_continue'},
        'comprehension': {'comprehension_iteration', 'comprehension_exhausted',
                          'comprehension_filter_true', 'comprehension_filter_false'},
    }
    for row in reversed(rows):
        result = positions[row['stable_id']]
        roles = decision_roles.get(row.get('ast_type'))
        if roles and result['status'] == 'unmapped' and result.get('gap_class') != 'compiler_eliminated':
            members = [r['stable_id'] for r in children[row['id']] if r.get('path_role') in roles]
            triggers = {json.dumps(t, sort_keys=True): t for ident in members for t in positions[ident]['triggers']}
            if triggers:
                complete = bool(members) and all(resolved(positions[ident]) for ident in members)
                result.update(status='mapped' if complete else 'partial', triggers=list(triggers.values()),
                    aggregation='native_decision_relation', represented_decisions=members,
                    reason=None if complete else 'control_dependencies_partial',
                    gap_class=None if complete else 'rule_pending_or_ambiguous',
                    meaning='关联此控制节点自身的真实决策事件；每个事件仍保留原始ID，不新增调用、span或耗时')
        child_ids = [child['stable_id'] for child in children[row['id']]]
        result['unresolved_children'] = [ident for ident in child_ids if not positions[ident]['subtree_complete']]
        if result['status'] == 'source_container':
            # Members require complete descendant trees. Control edges only
            # prove their own boundary (recursing to their owner would cycle).
            member_gaps = [ident for ident in result['covered_by'] if not positions[ident]['subtree_complete']]
            control_gaps = [ident for ident in result['control_edges'] if not resolved(positions[ident])]
            result['unresolved_dependencies'] = list(dict.fromkeys(member_gaps + control_gaps))
            result['container_complete'] = not result['unresolved_dependencies']
        result['subtree_complete'] = resolved(result) and not result['unresolved_children']
    for result in positions.values():
        if result['status'] == 'mapped':
            result['gap_class'] = None
    return {'schema': 1, 'code_revision_algorithm': CODE_REVISION_ALGORITHM, 'positions': positions,
            'mapped': sum(p['status'] == 'mapped' for p in positions.values()),
            'unmapped': sum(p['status'] in {'unmapped', 'partial'} for p in positions.values()),
            'partial': sum(p['status'] == 'partial' for p in positions.values()),
            'source_containers': sum(p['status'] == 'source_container' for p in positions.values()),
            'source_containers_complete': sum(p['status'] == 'source_container' and p['container_complete'] for p in positions.values()),
            'compiler_eliminated': sum(p.get('gap_class') == 'compiler_eliminated' for p in positions.values()),
            'coverage_complete': all(resolved(p) for p in positions.values())}


class PathEvents:
    """Translate collected native evidence without inventing missing executions.

    One input event can witness multiple inventory locations. Every output keeps
    the original event ID and adds a position ID, so it is a relation, not a new
    span or an independent execution. Loop ordinals are per invocation and loop
    identity, increasing across repeated re-entry of an inner loop. This is not
    the index within its latest iterator. No payload or object introspection.
    """
    def __init__(self, report, rows, *, max_loops=10000):
        if type(max_loops) is not int or max_loops < 1:
            raise ValueError('max_loops must be a positive integer')
        self.max_loops = max_loops
        self._ordinals = {}
        self.dropped_ordinals = 0
        self._lookup = defaultdict(list)
        by_id = {r['stable_id']: r for r in rows}
        self._loop_contexts = {}
        for row in rows:
            ancestors = []; node = row
            while node.get('stable_parent_id') in by_id:
                parent = by_id[node['stable_parent_id']]
                if node.get('block_role') == 'body' and parent['kind'] == 'loop':
                    ancestors.append(parent['stable_id'])
                node = parent
            self._loop_contexts[row['stable_id']] = list(reversed(ancestors))
        for ident, position in report['positions'].items():
            for trigger in position['triggers']:
                key = (trigger['code_revision_algorithm'], trigger['code_revision'], trigger['event'], trigger.get('offset'), trigger.get('destination'))
                self._lookup[key].append(by_id[ident])

    def translate(self, events):
        output = []
        for event in events:
            base = event.get('code_revision_algorithm'), event['code_revision'], event['event']
            key = (*base, event.get('offset'), event.get('destination'))
            matches = self._lookup.get(key, ())
            lifecycle = self._lookup.get((*base, None, None), ())
            for row in (*matches, *lifecycle):
                record = dict(event, position_id=row['stable_id'], position_name_zh=row.get('name_zh'),
                              name_reviewed=row['name_reviewed'], path_role=row.get('path_role'))
                if row.get('path_role') in {'loop_iteration', 'comprehension_iteration'}:
                    loop_key = event['call_id'], row['stable_parent_id']
                    if loop_key in self._ordinals or len(self._ordinals) < self.max_loops:
                        self._ordinals[loop_key] = self._ordinals.get(loop_key, 0) + 1
                        record['iteration'] = self._ordinals[loop_key]
                    else:
                        self.dropped_ordinals += 1
                        record['iteration'] = None
                record['loop_iterations'] = [
                    {'position_id': ident, 'iteration': self._ordinals[(event['call_id'], ident)]}
                    for ident in self._loop_contexts[row['stable_id']]
                    if (event['call_id'], ident) in self._ordinals]
                output.append(record)
            if event['event'] in {'PY_RETURN', 'PY_UNWIND'}:
                self._ordinals = {k: v for k, v in self._ordinals.items() if k[0] != event['call_id']}
        return output


from app.observability.monitoring import ExecutionMonitor, code_digest, CODE_REVISION_ALGORITHM
import sys


class MappedMonitor(ExecutionMonitor):
    """Bounded evidence buffer with only declared instruction offsets enabled.

    Native lifecycle/edge/exception evidence is retained. Unmapped instructions
    are disabled by CPython per code and offset after the first callback, without
    sampling. Registry and core collector files are exact recursion boundaries.
    drain is atomic and clears only returned records; loss counters persist.
    """
    def __init__(self, report, **kwargs):
        if report.get('code_revision_algorithm') != CODE_REVISION_ALGORITHM:
            raise ValueError('unsupported code revision algorithm; regenerate mapping')
        super().__init__(**kwargs)
        self._instruction_offsets = {}
        self._report_offsets = defaultdict(set)
        self._known_revisions = set()
        for position in report['positions'].values():
            for trigger in position['triggers']:
                self._known_revisions.add(trigger['code_revision'])
                if trigger['event'] == 'INSTRUCTION':
                    self._report_offsets[trigger['code_revision']].add(trigger['offset'])

    def register(self, code, node_id, name_zh):
        if code.co_filename == __file__:
            raise ValueError('registry/adapter code is a recursion boundary')
        revision = code_digest(code)
        if revision not in self._known_revisions:
            raise ValueError('code revision absent from reviewed mapping')
        super().register(code, node_id, name_zh)
        self._instruction_offsets[id(code)] = self._report_offsets[revision]

    def _callback(self, event):
        if event != 'INSTRUCTION':
            return super()._callback(event)
        def callback(code, offset, *args):
            if id(code) not in self._codes:
                return
            if offset not in self._instruction_offsets[id(code)]:
                return sys.monitoring.DISABLE
            frame = None
            try:
                frame = sys._getframe(1)
                with self._lock:
                    self._record(event, code, offset, args, frame)
            except BaseException as exc:
                with self._lock:
                    self._errors += 1
                    if frame is not None:
                        self._discard_call(id(frame))
                if not isinstance(exc, Exception): raise
        return callback

    def drain(self):
        with self._lock:
            events, self._records = self._records, []
            return events
