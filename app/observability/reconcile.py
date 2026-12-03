"""Reconcile one persisted trace; source sequence is global, counts are per window."""
from collections import Counter, defaultdict

REQUIRED_BODIES = {'llm.attempt.started', 'llm.called', 'sql.execution.started',
                   'rag.evidence.selected', 'rag.citations.validated', 'compose.template', 'compose.validation'}


def reconcile(records, *, health=None):
    health = health or {}
    events = [row for row in records if row.get('kind') == 'event']
    sources = defaultdict(list)
    manifests = {}
    problems, unknown, warnings = [], [], []
    for row in records:
        source = row.get('source_id')
        if row.get('kind') == 'producer':
            previous = manifests.get(source, {})
            if (row.get('revision', 0), row.get('sequence', 0)) >= (previous.get('revision', 0), previous.get('sequence', 0)):
                manifests[source] = row
        elif row.get('kind') == 'event': sources[source].append(row)
    ids = Counter(row.get('event_id') for row in events)
    problems += ['duplicate_event:' + str(key) for key, count in ids.items() if count > 1]
    registrations = [row for row in records if row.get('kind') == 'source_registration' and row.get('expected')]
    registered = {row.get('source_id'):row.get('producer_kind') for row in registrations if row.get('source_id')}
    for required in ('explicit', 'native'):
        declared = [row for row in registrations if row.get('producer_kind') == required]
        if not declared or any(not row.get('source_available') for row in declared):
            unknown.append('expected_source_unavailable:' + required)
    for source in set(sources) | set(manifests) | set(registered):
        if source not in registered: unknown.append('unregistered_source_identity:' + str(source))
        for row in sources[source]:
            if row.get('producer_kind') != registered.get(source): problems.append('source_kind_mismatch:' + str(source))
    for source in set(sources) | set(manifests) | set(registered):
        manifest = manifests.get(source)
        if not manifest or not manifest.get('closed'):
            unknown.append('source_window_not_closed:' + str(source))
            continue
        if len(sources[source]) != manifest.get('expected_count'):
            problems.append('source_count_mismatch:' + str(source))
        # No contiguous check on a trace-filtered global source sequence.
        sequences = [row.get('sequence') for row in sources[source]]
        if len(set(sequences)) != len(sequences): problems.append('duplicate_source_sequence:' + str(source))
        last = manifest.get('last_sequence', manifest.get('sequence'))
        if sequences and last is not None and max(sequences) > last: problems.append('events_after_window:' + str(source))
        if manifest.get('permanent_drop_total') or manifest.get('source_dropped_total'):
            problems.append('permanent_drop:' + str(source))
        if manifest.get('source_errors'): problems.append('source_errors:' + str(source))
        if manifest.get('unassigned_source_errors'): unknown.append('source_errors_with_unknown_scope:' + str(source))
    calls = defaultdict(list)
    for event in events:
        if event.get('record_type') == 'context_link': continue
        if event.get('event') in {'PY_START', 'PY_ATTACH', 'PY_RETURN', 'PY_UNWIND'}:
            calls[event.get('call_id')].append(event)
        if event.get('detail_level') == 'full' and event.get('event') in REQUIRED_BODIES:
            if (event.get('body') or {}).get('status') != 'complete': problems.append('required_body_missing:' + str(event.get('event_id')))
    parents = {}
    for call_id, rows in calls.items():
        starts = [row for row in rows if row.get('event') in {'PY_START', 'PY_ATTACH'}]
        ends = [row for row in rows if row.get('event') in {'PY_RETURN', 'PY_UNWIND'}]
        if len(starts) != 1 or len(ends) != 1: problems.append('call_pair:' + str(call_id))
        if starts:
            parent = starts[0].get('parent_call_id')
            parents[call_id] = parent
            if starts[0].get('event') == 'PY_ATTACH': warnings.append('entry_prefix_not_observed:' + str(call_id))
            if parent and parent not in calls and starts[0].get('parent_relation') not in {'context_boundary', 'external'}:
                problems.append('missing_parent:' + str(call_id))
    for call_id in parents:
        seen = set()
        current = call_id
        while current in parents:
            if current in seen:
                problems.append('parent_cycle:' + str(call_id))
                break
            seen.add(current)
            current = parents[current]
    graphs = [row.get('task_graph') for row in events if 'task_graph' in row]
    if not graphs and any(row.get('event') in {'routing.completed','answer.completed'} or row.get('task_id') for row in events):
        unknown.append('task_graph_unavailable')
    declared = {task.get('task_id') for graph in graphs for task in graph}
    for row in events:
        if row.get('task_id') and row['task_id'] not in declared:
            problems.append('unknown_task_reference:' + str(row['task_id']))
    for graph in graphs:
        dependency_map = {task.get('task_id'):task.get('depends_on') or [] for task in graph}
        for task_id, dependencies in dependency_map.items():
            if any(item not in dependency_map for item in dependencies): problems.append('unknown_task_dependency:' + str(task_id))
            pending = [(task_id, set())]
            while pending:
                current, path = pending.pop()
                if current in path:
                    problems.append('task_dependency_cycle:' + str(task_id))
                    break
                pending.extend((dependency, path | {current}) for dependency in dependency_map.get(current, []))
    if health.get('wait_timeout_total'): warnings.append('historical_write_wait_timeout')
    if health.get('write_error_total'): warnings.append('historical_write_error')
    if health.get('permanent_drop_total'): problems.append('writer_permanent_drop')
    if health.get('trace_health_unknown'): unknown.append('trace_health_unknown')
    pending = health.get('current_pending', 0)
    state = ('incomplete' if any('permanent_drop' in issue for issue in problems)
             else 'closing' if pending
             else 'incomplete' if problems
             else 'closing' if unknown and health.get('source_alive')
             else 'unknown' if unknown
             else 'complete_with_warnings' if warnings else 'complete')
    return {'collection_status': state, 'problems': sorted(set(problems)), 'unknown': sorted(set(unknown)),
            'warnings': warnings, 'source_count': len(manifests), 'event_count': len(events),
            'current_pending': health.get('current_pending', 0),
            'wait_timeout_total': health.get('wait_timeout_total', 0),
            'write_error_total': health.get('write_error_total', 0),
            'permanent_drop_total': health.get('permanent_drop_total', 0),
            'collection_scope':'registered_sources_window', 'catalog_gate': 'not_accepted', 'ready_for_acceptance': False}
