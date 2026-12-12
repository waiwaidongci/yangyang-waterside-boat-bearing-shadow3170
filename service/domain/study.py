"""Independent observation study orders that gate candidate promotion."""
from hashlib import blake2s
import json

from ..codec import encode
from ..errors import ServiceError
from . import editions, live_sources
from .editions import identifier, integer

MAX_CELLS = 12
RPM_BUCKET = 250
MAX_BUCKET = 9000 // RPM_BUCKET
HANDLING = ('snapshot', 'reverify')


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS study_order(
        study TEXT PRIMARY KEY, scope TEXT NOT NULL,
        edition INTEGER NOT NULL REFERENCES edition(number),
        base_epoch INTEGER NOT NULL REFERENCES transition(epoch),
        sample_bp INTEGER NOT NULL, min_per_cell INTEGER NOT NULL, budget INTEGER NOT NULL,
        status TEXT NOT NULL, handling TEXT, opened_at INTEGER NOT NULL, conditions TEXT NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS study_cell(
        study TEXT NOT NULL REFERENCES study_order(study),
        shaft TEXT NOT NULL, bucket INTEGER NOT NULL,
        adopted INTEGER NOT NULL, traffic INTEGER NOT NULL,
        PRIMARY KEY(study, shaft, bucket)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS study_observation(
        study TEXT NOT NULL REFERENCES study_order(study),
        shaft TEXT NOT NULL, bucket INTEGER NOT NULL,
        item TEXT NOT NULL, generation INTEGER NOT NULL, sequence INTEGER NOT NULL,
        receipt TEXT NOT NULL, at INTEGER NOT NULL, query TEXT NOT NULL, comparison TEXT NOT NULL,
        PRIMARY KEY(study, shaft, bucket, item, generation, sequence)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS promotion_receipt(
        study TEXT PRIMARY KEY REFERENCES study_order(study),
        edition INTEGER NOT NULL, base_epoch INTEGER NOT NULL, target_epoch INTEGER NOT NULL,
        cells TEXT NOT NULL, total INTEGER NOT NULL, decided_at INTEGER NOT NULL,
        status TEXT NOT NULL, activated_epoch INTEGER
    )''')


def cell_name(shaft, bucket):
    return f'{shaft}:{bucket}'


def parse_cells(data):
    raw = data['cells']
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_CELLS:
        raise ValueError(f'cells must contain 1-{MAX_CELLS} shaft and rpm bucket objects')
    cells = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError('Each cell must be an object')
        cells.append((identifier(item['shaft'], 'shaft'),
                      integer(item['bucket'], 'bucket', 0, MAX_BUCKET)))
    if len(set(cells)) != len(cells):
        raise ValueError('cells require unique shaft and bucket pairs')
    return sorted(cells)


def get_study(db, name):
    row = db.execute('SELECT * FROM study_order WHERE study=?', (name,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_study', 'Study order does not exist')
    return row


def latest_receipt(db, study):
    return db.execute('SELECT * FROM promotion_receipt WHERE study=?', (study,)).fetchone()


def receipt_view(row):
    if row is None:
        return None
    return {'study': row['study'], 'edition': row['edition'], 'base_epoch': row['base_epoch'],
            'target_epoch': row['target_epoch'], 'cells': json.loads(row['cells']),
            'total': row['total'], 'decided_at': row['decided_at'], 'status': row['status'],
            'activated_epoch': row['activated_epoch']}


def progress(db, row):
    cells = db.execute('SELECT * FROM study_cell WHERE study=? ORDER BY shaft,bucket',
                       (row['study'],)).fetchall()
    total_adopted = sum(cell['adopted'] for cell in cells)
    total_traffic = sum(cell['traffic'] for cell in cells)
    view = []
    for cell in cells:
        expected = round(total_adopted * cell['traffic'] / total_traffic, 3) if total_traffic else 0.0
        view.append({'shaft': cell['shaft'], 'bucket': cell['bucket'], 'traffic': cell['traffic'],
                     'adopted': cell['adopted'], 'shortfall': max(0, row['min_per_cell'] - cell['adopted']),
                     'expected': expected, 'deviation': round(cell['adopted'] - expected, 3)})
    return {'study': row['study'], 'scope': row['scope'], 'edition': row['edition'],
            'base_epoch': row['base_epoch'], 'opened_at': row['opened_at'],
            'sample_bp': row['sample_bp'], 'min_per_cell': row['min_per_cell'], 'budget': row['budget'],
            'status': row['status'], 'handling': row['handling'], 'cells': view,
            'total_traffic': total_traffic, 'total_adopted': total_adopted,
            'remaining_budget': row['budget'] - total_adopted,
            'receipt': receipt_view(latest_receipt(db, row['study']))}


def open_order(db, data):
    name = identifier(data['study'], 'study')
    scope = identifier(data['scope'], 'scope')
    version = integer(data['edition'], 'edition', 1)
    sample_bp = integer(data['sample_bp'], 'sample_bp', 1, 10000)
    min_per_cell = integer(data['min_per_cell'], 'min_per_cell', 1, 1000)
    budget = integer(data['budget'], 'budget', 1, 100000)
    at = integer(data['at'], 'at')
    cells = parse_cells(data)
    if budget < len(cells) * min_per_cell:
        raise ValueError('budget cannot hold the minimum observations of every cell')
    active = editions.active(db)
    editions.get(db, version)
    if version <= active['edition']:
        raise ServiceError(409, 'not_a_candidate', 'Open the study for a staged candidate edition')
    if at < active['event_time']:
        raise ServiceError(409, 'request_before_head', 'The study predates the active edition')
    conditions = {'study': name, 'scope': scope, 'edition': version, 'base_epoch': active['epoch'],
                  'sample_bp': sample_bp, 'min_per_cell': min_per_cell, 'budget': budget,
                  'cells': [{'shaft': shaft, 'bucket': bucket} for shaft, bucket in cells],
                  'opened_at': at}
    existing = db.execute('SELECT * FROM study_order WHERE study=?', (name,)).fetchone()
    if existing is not None:
        if existing['conditions'] != encode(conditions):
            raise ServiceError(409, 'study_conditions_fixed',
                               'Study conditions are fixed once the order is opened')
        return progress(db, existing)
    db.execute('INSERT INTO study_order VALUES(?,?,?,?,?,?,?,?,?,?,?)',
               (name, scope, version, active['epoch'], sample_bp, min_per_cell, budget,
                'open', None, at, encode(conditions)))
    db.executemany('INSERT INTO study_cell VALUES(?,?,?,?,?)',
                   [(name, shaft, bucket, 0, 0) for shaft, bucket in cells])
    return progress(db, get_study(db, name))


def read(db, data):
    return progress(db, get_study(db, identifier(data['study'], 'study')))


def matched_keys(entries, query):
    return {key for key, entry in entries.items()
            if entry['shaft'] == query['segment']
            and entry['rpm'][0] <= query['rpm'] <= entry['rpm'][1]}


def record_query(db, request, output, active, policy, evaluate):
    """Adopt at most one independent observation per open study for a fresh query."""
    studies = db.execute('''SELECT * FROM study_order WHERE scope=? AND status='open'
        AND base_epoch=? AND opened_at<=?''', (request['scope'], active['epoch'], request['at'])).fetchall()
    if not studies:
        return
    shaft = request['input']['segment']
    bucket = request['input']['rpm'] // RPM_BUCKET
    for study in studies:
        cell = db.execute('SELECT 1 FROM study_cell WHERE study=? AND shaft=? AND bucket=?',
                          (study['study'], shaft, bucket)).fetchone()
        if cell is None:
            continue  # 不在圈定格内的查询不占名额
        db.execute('UPDATE study_cell SET traffic=traffic+1 WHERE study=? AND shaft=? AND bucket=?',
                   (study['study'], shaft, bucket))
        digest = blake2s(f"{study['study']}:{request['receipt']}".encode(), digest_size=8).digest()
        if int.from_bytes(digest, 'big') % 10_000 >= study['sample_bp']:
            continue  # 未抽中的查询不占名额
        selected = output['selected']
        if selected is None:
            continue  # 来源缺失，没有可采用的读数
        source = output['sources'][selected]
        if source['state'] != 'fresh':
            continue  # 查询当时已经过期的坏读数不进入研究
        adopted = db.execute('SELECT COALESCE(SUM(adopted),0) AS total FROM study_cell WHERE study=?',
                             (study['study'],)).fetchone()['total']
        if adopted >= study['budget']:
            continue  # 整项采用的独立观测数不得超出总限额
        reading = (selected, source['generation'], source['sequence'])
        duplicate = db.execute('''SELECT 1 FROM study_observation WHERE study=? AND shaft=? AND bucket=?
            AND item=? AND generation=? AND sequence=?''',
            (study['study'], shaft, bucket, *reading)).fetchone()
        if duplicate is not None:
            continue  # 同一有效帧重查只添一份采用数
        candidate = editions.get(db, study['edition'])
        right = evaluate(db, request, {**candidate, 'epoch': active['epoch']}, policy)
        states = {key: value['state'] for key, value in right['sources'].items()}
        for key, value in output['sources'].items():
            states.setdefault(key, value['state'])
        keys = matched_keys(active['entries'], request['input'])
        keys |= matched_keys(candidate['entries'], request['input'])
        if any(states.get(key) != 'fresh' for key in keys):
            continue  # 来源缺失或坏帧的查询不占名额
        result = policy.compare(output['results'], right['results'], request['input'])
        db.execute('INSERT INTO study_observation VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (study['study'], shaft, bucket, *reading, request['receipt'], request['at'],
                    encode(request['input']), encode(result)))
        db.execute('UPDATE study_cell SET adopted=adopted+1 WHERE study=? AND shaft=? AND bucket=?',
                   (study['study'], shaft, bucket))


def issue(db, data, gate):
    """Generate the promotion receipt once every circled cell passes acceptance."""
    name = identifier(data['study'], 'study')
    epoch = integer(data['epoch'], 'epoch')
    at = integer(data['at'], 'at')
    study = get_study(db, name)
    if study['status'] == 'void':
        raise ServiceError(409, 'study_void', 'The study receipt was voided; open a new study order')
    if study['status'] in ('issued', 'activated'):
        return receipt_view(latest_receipt(db, name))
    active = editions.active(db)
    if epoch != active['epoch'] or epoch != study['base_epoch'] or at < active['event_time']:
        raise ServiceError(409, 'stale_transition', 'Refresh the active publication and event time')
    cells = db.execute('SELECT * FROM study_cell WHERE study=? ORDER BY shaft,bucket', (name,)).fetchall()
    short = {cell_name(cell['shaft'], cell['bucket']): study['min_per_cell'] - cell['adopted']
             for cell in cells if cell['adopted'] < study['min_per_cell']}
    regressed = sorted({cell_name(row['shaft'], row['bucket'])
                        for row in db.execute('SELECT shaft,bucket,comparison FROM study_observation '
                                              'WHERE study=?', (name,))
                        if json.loads(row['comparison'])['unsafe']})
    if short or regressed:
        raise ServiceError(409, 'incomplete_study',
                           f'cells short of minimum: {sorted(short)}; regressing cells: {regressed}')
    total = sum(cell['adopted'] for cell in cells)
    if total > study['budget']:
        raise ServiceError(409, 'incomplete_study', 'Adopted observations exceed the study budget')
    candidate = editions.get(db, study['edition'])
    gate(db, candidate, active, at)  # 原有影子比对通过也不能代替这份研究
    snapshot = {cell_name(cell['shaft'], cell['bucket']): cell['adopted'] for cell in cells}
    db.execute('INSERT INTO promotion_receipt VALUES(?,?,?,?,?,?,?,?,?)',
               (name, study['edition'], study['base_epoch'], epoch + 1, encode(snapshot), total, at,
                'issued', None))
    db.execute("UPDATE study_order SET status='issued' WHERE study=?", (name,))
    return receipt_view(latest_receipt(db, name))


def recheck(db, study, at, policy, evaluate):
    """Re-verify adopted observations against the latest evidence."""
    active = editions.active(db)
    candidate = editions.get(db, study['edition'])
    counts = {}
    for obs in db.execute('SELECT * FROM study_observation WHERE study=?', (study['study'],)):
        state = live_sources.view(db, study['scope'], obs['item'], at, active['ttl'])
        if (state['state'] != 'fresh'
                or (state['generation'], state['sequence']) != (obs['generation'], obs['sequence'])):
            continue  # 迟到的旧报告已取代原读数，或读数已过期，不再计入
        request = {'scope': study['scope'], 'at': at, 'receipt': obs['receipt'],
                   'input': json.loads(obs['query'])}
        left = evaluate(db, request, active, policy)['results']
        right = evaluate(db, request, {**candidate, 'epoch': active['epoch']}, policy)['results']
        if policy.compare(left, right, request['input'])['unsafe']:
            return {'type': 'regressed', 'cell': cell_name(obs['shaft'], obs['bucket']),
                    'receipt': obs['receipt']}
        key = (obs['shaft'], obs['bucket'])
        counts[key] = counts.get(key, 0) + 1
    for cell in db.execute('SELECT shaft,bucket FROM study_cell WHERE study=?', (study['study'],)):
        key = (cell['shaft'], cell['bucket'])
        if counts.get(key, 0) < study['min_per_cell']:
            return {'type': 'short', 'cell': cell_name(*key), 'adopted': counts.get(key, 0)}
    return None


def activate(db, data, policy, evaluate):
    """Bring the candidate generation into effect under the issued promotion receipt."""
    name = identifier(data['study'], 'study')
    epoch = integer(data['epoch'], 'epoch')
    at = integer(data['at'], 'at')
    handling = data['handling']
    if handling not in HANDLING:
        raise ValueError(f'handling must be one of: {", ".join(HANDLING)}')
    study = get_study(db, name)
    if study['status'] == 'void':
        raise ServiceError(409, 'study_void', 'The study receipt was voided; open a new study order')
    receipt = latest_receipt(db, name)
    if receipt is None:
        raise ServiceError(409, 'receipt_not_issued', 'Issue the promotion receipt before activation')
    if study['handling'] is not None and study['handling'] != handling:
        raise ServiceError(409, 'handling_mismatch', 'Late-report handling is fixed for this study')
    if study['status'] == 'activated':
        return {'study': name, 'activated': True, 'void': False, 'handling': study['handling'],
                'edition': receipt['edition'], 'epoch': receipt['activated_epoch']}
    active = editions.active(db)
    if epoch != active['epoch'] or epoch != receipt['base_epoch'] or at < active['event_time']:
        raise ServiceError(409, 'stale_transition', 'Refresh the active publication and event time')
    if handling == 'reverify':
        failure = recheck(db, study, at, policy, evaluate)
        if failure is not None:
            db.execute("UPDATE promotion_receipt SET status='void' WHERE study=?", (name,))
            db.execute("UPDATE study_order SET status='void', handling=? WHERE study=?", (handling, name))
            return {'study': name, 'activated': False, 'void': True, 'handling': handling,
                    'edition': study['edition'], 'epoch': epoch, 'reason': failure}
    # snapshot：按决定时快照继续，窗口内收到的旧报告留给下一次换版
    result = editions.move(db, {'edition': study['edition'], 'epoch': epoch, 'at': at})
    db.execute("UPDATE promotion_receipt SET status='activated', activated_epoch=? WHERE study=?",
               (result['epoch'], name))
    db.execute("UPDATE study_order SET status='activated', handling=? WHERE study=?", (handling, name))
    return {'study': name, 'activated': True, 'void': False, 'handling': handling,
            'edition': result['edition'], 'epoch': result['epoch']}


def read_receipt(db, data):
    name = identifier(data['study'], 'study')
    get_study(db, name)
    receipt = latest_receipt(db, name)
    if receipt is None:
        raise ServiceError(404, 'unknown_receipt', 'No promotion receipt was issued for this study')
    return receipt_view(receipt)


def require_no_pending(db, data):
    """Block a plain promotion while a study order gates the same candidate."""
    version = data.get('edition')
    if type(version) is not int:
        return
    active = editions.active(db, required=False)
    if active['edition'] is None or version == active['edition']:
        return
    row = db.execute('''SELECT study FROM study_order WHERE edition=? AND base_epoch=?
        AND status IN ('open','issued') LIMIT 1''', (version, active['epoch'])).fetchone()
    if row is not None:
        raise ServiceError(409, 'study_acceptance_required',
                           f"Study {row['study']} must accept this candidate before promotion")
