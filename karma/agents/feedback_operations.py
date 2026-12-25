"""Validate and apply three-step feedback without changing legacy split operations."""
import copy
from karma.core.data_structures import KnowledgeTriple
from karma.core.triple_scores import FIXED_TRIPLE_SCORE


def validate_reply(reply, stage, triples, sentences):
    # Some saved responses contain the former, empty handoff array.
    if not isinstance(reply, dict) or stage not in reply or reply.keys() - {'add', 'replace', 'remove', 'handoff'}:
        raise ValueError('Reply contains missing or unsupported operation arrays')
    if reply.get('handoff', []) != []:
        raise ValueError('Expected direct operations, received a handoff')
    for key, items in reply.items():
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise ValueError(f'{key} must be an array of objects')


def _text(item, key):
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Missing {key}')
    return value.strip()


def _index(value, size):
    if type(value) is not int or not 0 <= value < size:
        raise ValueError('Invalid current index')
    return value


def _triple(item, stage, sentences):
    if not isinstance(item, dict):
        raise ValueError('New triple must be an object')
    spo = {key: _text(item, key) for key in ('head', 'relation', 'tail')}
    ids = item.get('source_sentence_ids')
    known = {s['sentence_id']: s['text'] for s in sentences}
    if (not isinstance(ids, list) or len(ids) != 1 or any(not isinstance(s, str) or s not in known for s in ids)):
        raise ValueError('New triple must reference exactly one valid source sentence ID')
    return KnowledgeTriple(**spo, confidence=FIXED_TRIPLE_SCORE, clarity=FIXED_TRIPLE_SCORE,
                           relevance=FIXED_TRIPLE_SCORE, source=f'feedback_{stage}',
                           source_sentence_ids=list(ids))


def _spo(triple):
    return {key: getattr(triple, key) for key in ('head', 'relation', 'tail')}


def _replace_targets(op, current, verify_targets):
    """Parse single (index) or merge (indices) replace targets with strict content verification."""
    has_single = 'index' in op
    has_multi = 'indices' in op
    if has_single == has_multi:
        raise ValueError('replace must specify either index or indices')
    raw_idx = op['indices'] if has_multi else op['index']
    if isinstance(raw_idx, list):
        if not raw_idx:
            raise ValueError('replace indices must be a non-empty list')
        indices = [_index(v, len(current)) for v in raw_idx]
        if len(set(indices)) != len(indices):
            raise ValueError('Duplicate index inside replace indices')
    else:
        indices = [_index(raw_idx, len(current))]

    if verify_targets:
        has_b = 'before' in op
        has_bt = 'before_triples' in op
        if has_b and has_bt:
            raise ValueError('replace must not specify both before and before_triples')
        raw_before = op.get('before_triples') if has_bt else op.get('before')
        if len(indices) > 1:
            if not isinstance(raw_before, list) or len(raw_before) != len(indices):
                raise ValueError('before_triples must match the length of indices')
            for idx, expected in zip(indices, raw_before):
                if expected != _spo(current[idx]):
                    raise ValueError('before_triples does not match the current indices')
        else:
            if isinstance(raw_before, list):
                if len(raw_before) != 1 or raw_before[0] != _spo(current[indices[0]]):
                    raise ValueError('before does not match the current index')
            elif raw_before != _spo(current[indices[0]]):
                raise ValueError('before does not match the current index')
    return indices


def apply_operations(stage, triples, reply, sentences, *, make_triple=_triple, verify_targets=False):
    """Apply operations to a single input snapshot; indexed edits commit together."""
    current = copy.deepcopy(triples)
    kinds = ('replace', 'remove', 'add')
    operations = [(kind, op) for kind in kinds for op in reply.get(kind, [])]
    accepted, rejected, prepared = [], [], []
    targets = set()
    for kind, op in operations:
        try:
            _text(op, 'reason')
            if kind == 'add':
                prepared.append((kind, op, None, [make_triple(op, stage, sentences)]))
            elif kind == 'replace':
                indices = _replace_targets(op, current, verify_targets)
                if any(idx in targets for idx in indices):
                    raise ValueError('Multiple operations target the same index')
                children = op.get('new_triples')
                if not isinstance(children, list) or not children:
                    raise ValueError('replace.new_triples must contain at least one triple')
                new_triples = [make_triple(c, stage, sentences) for c in children]
                targets.update(indices)
                prepared.append((kind, op, indices, new_triples))
            else:
                index = _index(op.get('index'), len(current))
                if verify_targets and op.get('before') != _spo(current[index]):
                    raise ValueError('before does not match the current index')
                if index in targets:
                    raise ValueError('Multiple operations target the same index')
                if 'keep_index' not in op:
                    raise ValueError('Missing keep_index')
                keep = op['keep_index']
                if keep is not None:
                    keep = _index(keep, len(current))
                    if verify_targets and op.get('keep_triple') != _spo(current[keep]):
                        raise ValueError('keep_triple does not match the current keep_index')
                if keep == index:
                    raise ValueError('Cannot keep the deleted triple itself')
                targets.add(index)
                prepared.append((kind, op, [index], keep))
        except (ValueError, TypeError) as exc:
            rejected.append({'operation': kind, 'item': op, 'reason': str(exc)})
    if reply.get('remove'):
        deleted = {idxs[0] for kind, _, idxs, _ in prepared if kind == 'remove'}
        for kind, op, _, keep in prepared:
            if kind == 'remove' and keep in deleted:
                rejected.append({'operation': kind, 'item': op, 'reason': 'keep_index is also deleted'})
    identity = {i: [i] for i in range(len(current))}
    if rejected and (stage != 'add' or reply.get('replace') or reply.get('remove')):
        return current, {'accepted': [], 'rejected': rejected, 'status': 'rejected_batch',
                         'index_map': identity, 'reason': 'Original stage input retained'}

    index_map = {}
    result = []
    primary_mods = {}
    consumed = set()
    merge_groups = {}
    for kind, _, idxs, value in prepared:
        if idxs is None:
            continue
        primary = min(idxs)
        primary_mods[primary] = (kind, value)
        for sec in idxs:
            if sec != primary:
                consumed.add(sec)
                merge_groups[sec] = primary
    for i, triple in enumerate(current):
        if i in consumed:
            continue
        start = len(result)
        if i in primary_mods:
            kind, value = primary_mods[i]
            if kind == 'replace':
                result.extend(value)
        else:
            result.append(triple)
        index_map[i] = list(range(start, len(result)))
    for sec, primary in merge_groups.items():
        index_map[sec] = list(index_map[primary])
    for kind, op, idxs, value in prepared:
        if kind == 'add':
            out_indices = [len(result)]
            result.extend(value)
            accepted.append({'operation': kind, 'item': op, 'before': None,
                             'after': [x.to_dict() for x in value], 'output_indices': out_indices})
        else:
            primary = min(idxs)
            kept_indices = index_map[value] if kind == 'remove' and value is not None else []
            entry = {'operation': kind, 'item': op, 'before': current[primary].to_dict(),
                     'after': [x.to_dict() for x in value] if kind == 'replace' else [],
                     'output_indices': index_map[primary],
                     'kept_output_indices': kept_indices,
                     'kept_output_index': kept_indices[0] if len(kept_indices) == 1 else None}
            if kind == 'replace' and len(idxs) > 1:
                entry['indices'] = list(idxs)
                entry['before_triples'] = [current[idx].to_dict() for idx in idxs]
            accepted.append(entry)
    return result, {'accepted': accepted, 'rejected': rejected,
                    'status': 'partial' if rejected else 'applied' if accepted else 'no_changes',
                    'index_map': index_map}
