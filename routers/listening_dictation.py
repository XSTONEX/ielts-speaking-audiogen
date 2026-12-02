"""听力填空听写：一屏一个词，听音频写拼写。

词表 listening_dictation/words.json 由 script/import_dictation_words.py 从原平台导出的 JSON 生成，所有人共用。
每个用户一份记录 listening_dictation/{user}_records.json：
- words[key].attempts：每次作答（时间、答案、对错、重播次数、来自哪里）。source 为 import 的是原平台导入的，
  只给错词复习打底，不算进这里的进度和正确率。
- sessions：一轮听写（一组 50 个词打乱顺序，答到第几个、每个的结果）；active[组] 指向这组没做完的那一轮。
  新开的一轮要答了第一个词才记进 active：误点进去、一个没答就退出，首页还是原来的样子。
  没做完的一轮可以取消：这一轮和它答过的词一起删掉，像没开始过一样。
- best[组]：这组完整听完的各轮里对得最多的那一轮（right / total），首页卡片按它画绿红比例；错词重练不算。
- settings：发音、每日错词复习的各项参数。
- review：今天的复习队列（顺序、写错的词什么时候再出现）。每日错词复习的作答也记在 words[key].attempts 里，
  mode 为 review；谁在错词池、谁熟练了都不存，由作答记录现算，规则在 utils/dictation_review.py。

集合 = 按某个维度（Part / 首字母 / 题型）分出来的一类词；集合按字母顺序每 50 个词一组，最后一组是剩下的（74 个 → 50 + 24）。
"""

import math
import os
import random
import re
import threading
import time
import uuid
import json
from datetime import datetime

from flask import Blueprint, jsonify, request, send_file

from core import LISTENING_DICTATION_DIR, is_token_valid, load_tokens
from utils.json_store import load_json, save_json_atomic
from utils.cos_sign import hour_window, signed_get_url
from utils.listening_grade import text_matches
from utils import dictation_morph
from utils import dictation_review as rv

listening_dictation_bp = Blueprint('listening_dictation', __name__)

GROUP_SIZE = 50
KEEP_FINISHED_SESSIONS = 300
_lock = threading.RLock()

CATEGORY_LABELS = {
    'regular': '常规词',
    'temporal': '时间',
    'numeric_value': '数值',
    'name_spelling': '拼写',
    'identifier_string': '字符串',
}
# 按字母分时只放单词（常规词），这四类各自单独一个集合排在 Z 后面，和「按题型」里是同一批组、进度共用
SPECIAL_CATEGORIES = ('identifier_string', 'name_spelling', 'numeric_value', 'temporal')
# 发音：九分（原平台真人录音）/ 有道英音 / 有道美音。存在每个用户的记录里，手机电脑一致。
# 有道只用在常规词上，上面四类一直用九分（真人按考试的读法念编号、人名、数字）；有道发音由页面直接请求、预载下一个，不存储。
VOICES = rv.VOICES
# 特殊题型在听之前先给场景标签（考试里空格前面就写着「邮编」「金额」）。数字、人名、编号三类原平台的中文释义
# 本身就是标签；日期时间类的释义常常就是答案的翻译（四月、一世纪、30-40分钟），只有下面这几个算标签，其余显示「时间」。
# 常规词不给提示，中文答完才显示。
LABEL_GLOSS_CATEGORIES = {'numeric_value', 'name_spelling', 'identifier_string'}
TEMPORAL_LABELS = {'日期', '时间', '年份', '月'}


def _cue(word):
    category, gloss = word['category'], word.get('gloss') or ''
    if category in LABEL_GLOSS_CATEGORIES:
        return gloss or CATEGORY_LABELS[category]
    if category == 'temporal':
        return gloss if gloss in TEMPORAL_LABELS else CATEGORY_LABELS[category]
    return ''

_words_cache = {'mtime': None, 'words': [], 'by_key': {}, 'dims': []}


# ==================== 词表与分组 ====================

def _words_path():
    return os.path.join(LISTENING_DICTATION_DIR, 'words.json')


def _split(keys):
    """按字母顺序每 50 个一组，剩下的放最后一组：74 个 → 50 + 24，724 个 → 14 组 50 个 + 24。"""
    return [keys[i:i + GROUP_SIZE] for i in range(0, len(keys), GROUP_SIZE)] or [[]]


def _build_dims(words):
    def sets_for(dim, values, pick, label):
        out = []
        for value in values:
            keys = [w['key'] for w in words if pick(w, value)]
            if not keys:
                continue
            set_id = f'{dim}-{value}'
            out.append({
                'id': set_id, 'label': label(value), 'count': len(keys),
                'groups': [{'id': f'{set_id}:{i + 1}', 'index': i + 1, 'keys': g} for i, g in enumerate(_split(keys))],
            })
        return out

    letters = [chr(c) for c in range(ord('A'), ord('Z') + 1)]
    types = sets_for('type', list(CATEGORY_LABELS), lambda w, v: w['category'] == v, lambda v: CATEGORY_LABELS[v])
    by_type = {s['id']: s for s in types}
    return [
        {'id': 'part', 'label': '按 Part',
         'sets': sets_for('part', '1234', lambda w, v: v in w['parts'], lambda v: f'Part {v}')},
        {'id': 'letter', 'label': '按字母',
         'sets': sets_for('letter', letters, lambda w, v: w['category'] == 'regular' and w['letter'] == v, lambda v: v)
                 + [by_type[f'type-{c}'] for c in SPECIAL_CATEGORIES if f'type-{c}' in by_type]},
        {'id': 'type', 'label': '按题型', 'sets': types},
    ]


def _catalog():
    """词表按文件修改时间缓存；重新导入后自动换新。"""
    path = _words_path()
    mtime = (path, os.path.getmtime(path)) if os.path.exists(path) else None
    with _lock:
        if _words_cache['mtime'] != mtime:
            words = (load_json(path, {}) or {}).get('words', []) if mtime else []
            groups = {}
            dims = _build_dims(words)
            for dim in dims:
                for s in dim['sets']:
                    for g in s['groups']:
                        groups[g['id']] = {'set': s, 'group': g}
            _words_cache.update(mtime=mtime, words=words, by_key={w['key']: w for w in words}, dims=dims, groups=groups,
                                morph_tokens=dictation_morph.tokens_of(words))
    # 有新词没拆过就在后台补拆（词根词缀的「·」），不用手动跑什么；拆好之前照常显示、只是没有点
    dictation_morph.ensure(LISTENING_DICTATION_DIR, _words_cache.get('morph_tokens') or [])
    return _words_cache


# ==================== 音频 ====================
# 三个来源，按 .env 的 DICTATION_AUDIO_SOURCE 选（cos / local / origin）；留空就自动挑：
# 桶里有这个文件且配了密钥 → COS 签名链接；本机缓存里有 → 本站接口；都没有 → 原平台链接。
# audio_manifest.json（下载脚本写）：原平台地址 → 内容 sha256；audio_cos.json（上传脚本写）：桶里已有的 sha256。
AUDIO_NAME = re.compile(r'^[0-9a-f]{64}\.mp3$')
_audio_cache = {}


def _cached_json(name):
    path = os.path.join(LISTENING_DICTATION_DIR, name)
    stamp = (path, os.path.getmtime(path)) if os.path.exists(path) else None
    hit = _audio_cache.get(name)
    if not hit or hit[0] != stamp:
        hit = (stamp, load_json(path, {}) if stamp else {})
        _audio_cache[name] = hit
    return hit[1]


def _cos_settings():
    names = ('COS_SECRET_ID', 'COS_SECRET_KEY', 'COS_REGION', 'COS_BUCKET')
    values = [(os.getenv(n) or '').strip() for n in names]
    return values if all(values) else None


def _audio_url(word, now=None):
    src = word.get('audio_src')
    sha = (_cached_json('audio_manifest.json').get(src) or {}).get('sha256')
    if not sha:
        return src
    mode = (os.getenv('DICTATION_AUDIO_SOURCE') or '').strip().lower()
    if mode in ('', 'cos'):
        cos = _cos_settings()
        uploaded = _cached_json('audio_cos.json')
        if cos and uploaded.get('bucket') == cos[3] and sha in set(uploaded.get('uploaded') or []):
            start, end = hour_window(now or time.time())
            return signed_get_url(cos[3], cos[2], cos[0], cos[1], (uploaded.get('prefix') or 'dictation/audio/') + sha + '.mp3', start, end)
    if mode in ('', 'cos', 'local') and os.path.exists(os.path.join(LISTENING_DICTATION_DIR, 'audio', sha + '.mp3')):
        return f'/api/listening_dictation/audio/{sha}.mp3'
    return src


def _word_payload(word):
    return {
        'key': word['key'],
        'word': word['word'],
        'accepted': word['accepted'],
        'gloss': word['gloss'],
        'hint': word.get('hint'),
        'category': word['category'],
        'category_label': CATEGORY_LABELS.get(word['category'], ''),
        'cue': _cue(word),
        'parts': word['parts'],
        'audio': _audio_url(word),
        # 答错时正确拼写按词根词缀用浅色「·」隔开：小写单词 → [[块, 类型, 含义], ...]，只给拆了的
        'morph': dictation_morph.lookup(LISTENING_DICTATION_DIR, word['accepted']) if word['category'] == 'regular' else {},
    }


# ==================== 用户记录 ====================

def _username():
    token = request.headers.get('Authorization', '').replace('Bearer ', '').strip()
    if not token or not is_token_valid(token):
        return None
    return load_tokens().get(token, {}).get('username')


def _records_path(username):
    return os.path.join(LISTENING_DICTATION_DIR, f'{username}_records.json')


def _load(username):
    records = load_json(_records_path(username), {}) or {}
    records.setdefault('words', {})
    records.setdefault('sessions', {})
    records.setdefault('active', {})
    records.setdefault('best', {})
    return records


def _save(username, records):
    finished = sorted((s for s in records['sessions'].values() if s.get('finished_at')),
                      key=lambda s: s['finished_at'])
    for s in finished[:-KEEP_FINISHED_SESSIONS]:
        records['sessions'].pop(s['id'], None)
    save_json_atomic(_records_path(username), records)


def _levenshtein(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _closest(answer, accepted):
    """答错时拿来逐字母对比的那个标准写法：和你写的最像的一个。"""
    low = answer.strip().lower()
    return min(accepted, key=lambda a: _levenshtein(low, a.lower()))


def _clock():
    return datetime.now()


def _now():
    return _clock().isoformat(timespec='seconds')


def _today():
    """今天是哪个复习日（凌晨 4 点前算前一天）。"""
    return rv.day_of(_clock())


def _session_view(session, catalog):
    words = [_word_payload(catalog['by_key'][k]) for k in session['keys'] if k in catalog['by_key']]
    return {
        'id': session['id'],
        'group': session['group'],
        'title': session['title'],
        'mode': session['mode'],
        'pos': session['pos'],
        'total': len(session['keys']),
        'results': session['results'],
        'started_at': session['started_at'],
        'finished_at': session.get('finished_at'),
        'next_group': session.get('next_group'),
        'words': words,
    }


def _group_title(entry):
    s, g = entry['set'], entry['group']
    return s['label'] if len(s['groups']) == 1 else f"{s['label']} · 第 {g['index']} 组"


# ==================== 页面 ====================

@listening_dictation_bp.route('/listening_review/dictation')
def dictation_page():
    return send_file('templates/listening_dictation.html')


@listening_dictation_bp.route('/api/listening_dictation/audio/<name>')
def serve_audio(name):
    """本机缓存的听写音频（没配 COS 时用）。只读、文件名就是内容的 sha256，和别的音频接口一样不要求登录。"""
    if not AUDIO_NAME.match(name):
        return jsonify({'error': '没有这个音频'}), 404
    path = os.path.join(LISTENING_DICTATION_DIR, 'audio', name)
    if not os.path.exists(path):
        return jsonify({'error': '没有这个音频'}), 404
    return send_file(os.path.abspath(path), mimetype='audio/mpeg', conditional=True, max_age=31536000)


# ==================== 接口 ====================

@listening_dictation_bp.route('/api/listening_dictation/overview', methods=['GET'])
def overview():
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    catalog = _catalog()
    if not catalog['words']:
        return jsonify({'success': True, 'empty': True, 'dims': [], 'stats': {}})

    with _lock:
        records = _load(username)
        review = _review(username, records, catalog)
    # 各组进度和正确率只看按组听写；每日复习的作答只算进「今天」的次数
    latest_own = {}
    today = datetime.now().date().isoformat()
    today_count = 0
    for key, entry in records['words'].items():
        own = [a for a in entry.get('attempts', []) if a.get('source') != 'import']
        today_count += sum(1 for a in own if str(a.get('at', '')).startswith(today))
        grouped = [a for a in own if a.get('mode') != 'review']
        if grouped:
            latest_own[key] = grouped[-1]['ok']
    wrong_pool = review['counts']['todo']

    dims = []
    for dim in catalog['dims']:
        sets = []
        for s in dim['sets']:
            groups = []
            for g in s['groups']:
                keys = g['keys']
                done = sum(1 for k in keys if k in latest_own)
                right = sum(1 for k in keys if latest_own.get(k))
                sid = records['active'].get(g['id'])
                active = records['sessions'].get(sid) if sid else None
                groups.append({
                    'id': g['id'], 'index': g['index'], 'size': len(keys),
                    'first': catalog['by_key'][keys[0]]['word'], 'last': catalog['by_key'][keys[-1]]['word'],
                    'done': done, 'right': right,
                    'best': records['best'].get(g['id']),
                    'session': {'pos': active['pos'], 'total': len(active['keys'])} if active else None,
                })
            sets.append({'id': s['id'], 'label': s['label'], 'count': s['count'],
                         'done': sum(g['done'] for g in groups), 'groups': groups})
        dims.append({'id': dim['id'], 'label': dim['label'], 'sets': sets})

    resume = None
    live = [records['sessions'][sid] for sid in records['active'].values() if sid in records['sessions']]
    if live:
        last = max(live, key=lambda s: s.get('updated_at') or s['started_at'])
        resume = {'group': last['group'], 'title': last['title'], 'pos': last['pos'], 'total': len(last['keys'])}

    done_total = len([k for k in latest_own if k in catalog['by_key']])
    right_total = sum(1 for k, ok in latest_own.items() if ok and k in catalog['by_key'])
    return jsonify({
        'success': True,
        'dims': dims,
        'resume': resume,
        'review': review['today'],
        'stats': {
            'total': len(catalog['words']),
            'done': done_total,
            'accuracy': round(right_total * 100 / done_total) if done_total else None,
            'wrong_pool': wrong_pool,
            'today': today_count,
        },
    })


@listening_dictation_bp.route('/api/listening_dictation/session', methods=['POST'])
def start_session():
    """开始（或继续）某一组。这组有没做完的一轮就接着做；restart 为真时丢掉它重新开始。"""
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    body = request.get_json(silent=True) or {}
    catalog = _catalog()
    entry = catalog['groups'].get(str(body.get('group') or ''))
    if not entry:
        return jsonify({'error': '没有这一组'}), 404

    with _lock:
        records = _load(username)
        group_id = entry['group']['id']
        sid = records['active'].get(group_id)
        session = records['sessions'].get(sid) if sid else None
        if session and body.get('restart'):
            records['sessions'].pop(sid, None)
            records['active'].pop(group_id, None)
            session = None
        if not session:
            _drop_unstarted(records)
            keys = list(entry['group']['keys'])
            random.shuffle(keys)
            session = {
                'id': uuid.uuid4().hex[:12], 'group': group_id, 'title': _group_title(entry), 'mode': 'first',
                'keys': keys, 'pos': 0, 'results': [], 'started_at': _now(), 'updated_at': _now(),
            }
            records['sessions'][session['id']] = session   # 答了第一个词才记进 active
            _save(username, records)
    return jsonify({'success': True, 'session': _session_view(session, catalog)})


def _drop_unstarted(records):
    """开过但一个词都没答就走了的轮次（不在 active 里）没有用，开新一轮前清掉。"""
    live = set(records['active'].values())
    for sid in [sid for sid, s in records['sessions'].items()
                if not s.get('finished_at') and not s['results'] and sid not in live]:
        records['sessions'].pop(sid)


@listening_dictation_bp.route('/api/listening_dictation/session/<sid>/cancel', methods=['POST'])
def cancel_session(sid):
    """取消没做完的一轮：这一轮和它答过的词都删掉，首页回到开这一轮之前的样子（最好成绩不受影响）。"""
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    with _lock:
        records = _load(username)
        session = records['sessions'].get(sid)
        if not session:
            return jsonify({'error': '这一轮记录不在了'}), 404
        if session.get('finished_at'):
            return jsonify({'error': '这一轮已经做完了'}), 409
        for key in {r['key'] for r in session['results']}:
            entry = records['words'].get(key)
            if not entry:
                continue
            entry['attempts'] = [a for a in entry.get('attempts', []) if a.get('session') != sid]
            if not entry['attempts'] and set(entry) == {'attempts'}:
                records['words'].pop(key)
        records['sessions'].pop(sid)
        if records['active'].get(session['group']) == sid:
            records['active'].pop(session['group'])
        _save(username, records)
    return jsonify({'success': True})


@listening_dictation_bp.route('/api/listening_dictation/session/<sid>/redo', methods=['POST'])
def redo_wrong(sid):
    """把这一轮答错的词再听一遍：新开一轮，只有错词，打乱顺序。"""
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    catalog = _catalog()
    with _lock:
        records = _load(username)
        src = records['sessions'].get(sid)
        if not src:
            return jsonify({'error': '这一轮记录不在了'}), 404
        keys = list(dict.fromkeys(r['key'] for r in src['results'] if not r['ok']))
        if not keys:
            return jsonify({'error': '这一轮没有错词'}), 400
        random.shuffle(keys)
        session = {
            'id': uuid.uuid4().hex[:12], 'group': src['group'], 'title': src['title'] + ' · 错词', 'mode': 'redo',
            'keys': keys, 'pos': 0, 'results': [], 'started_at': _now(), 'updated_at': _now(),
            'next_group': src.get('next_group'),
        }
        records['sessions'][session['id']] = session
        _save(username, records)
    return jsonify({'success': True, 'session': _session_view(session, catalog)})


@listening_dictation_bp.route('/api/listening_dictation/session/<sid>/answer', methods=['POST'])
def answer(sid):
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    body = request.get_json(silent=True) or {}
    text = str(body.get('answer') or '')[:200]
    if not text.strip():
        return jsonify({'error': '还没写答案'}), 400
    try:
        replays = max(0, min(int(body.get('replays') or 0), 99))
    except (TypeError, ValueError):
        replays = 0
    catalog = _catalog()

    with _lock:
        records = _load(username)
        session = records['sessions'].get(sid)
        if not session:
            return jsonify({'error': '这一轮记录不在了'}), 404
        if session.get('finished_at') or session['pos'] >= len(session['keys']):
            return jsonify({'error': '这一轮已经做完了'}), 409
        key = session['keys'][session['pos']]
        if body.get('key') != key:
            return jsonify({'error': '题目对不上，刷新一下页面'}), 409
        word = catalog['by_key'].get(key)
        if not word:
            return jsonify({'error': '词表里没有这个词了'}), 409

        ok = text_matches(text, '|'.join(word['accepted']))
        result = {'key': key, 'answer': text, 'ok': ok, 'replays': replays}
        if not ok:
            result['closest'] = _closest(text, word['accepted'])
        session['results'].append(result)
        if session['mode'] == 'first' and session['pos'] == 0:
            records['active'][session['group']] = sid   # 答了第一个词，这一轮才算开始
        session['pos'] += 1
        session['updated_at'] = _now()
        records['words'].setdefault(key, {'attempts': []})['attempts'].append({
            'at': _now(), 'answer': text, 'ok': ok, 'replays': replays,
            'source': 'self', 'mode': session['mode'], 'session': sid,
        })
        if session['pos'] >= len(session['keys']):
            session['finished_at'] = _now()
            if records['active'].get(session['group']) == sid:
                records['active'].pop(session['group'], None)
            session['next_group'] = session.get('next_group') or _next_group(catalog, session['group'])
            if session['mode'] == 'first':
                right = sum(1 for r in session['results'] if r['ok'])
                best = records['best'].get(session['group'])
                if not best or right > best['right']:
                    records['best'][session['group']] = {'right': right, 'total': len(session['keys']), 'at': _now()}
        _save(username, records)
    return jsonify({'success': True, 'result': result, 'pos': session['pos'],
                    'finished': bool(session.get('finished_at')), 'next_group': session.get('next_group')})


def _next_group(catalog, group_id):
    entry = catalog['groups'].get(group_id)
    if not entry:
        return None
    groups = entry['set']['groups']
    i = entry['group']['index']
    if i < len(groups):
        nxt = groups[i]
        return {'id': nxt['id'], 'title': _group_title({'set': entry['set'], 'group': nxt})}
    return None


@listening_dictation_bp.route('/api/listening_dictation/settings', methods=['GET', 'PUT'])
def settings():
    """听写设置：发音、每日错词复习的参数、答对答错后停多久。GET 读；PUT 只带要改的项，改了立刻生效。"""
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    with _lock:
        records = _load(username)
        current = records.setdefault('settings', {})
        if request.method == 'PUT':
            error = rv.update_settings(current, request.get_json(silent=True) or {})
            if error:
                return jsonify({'error': error}), 400
            _save(username, records)
        review = _review(username, records, _catalog())
    # pool：设置面板里「每日上限」滑动条的刻度（未熟练词数）和「今天复习 N 个」
    return jsonify({'success': True, 'settings': review['settings'],
                    'pool': {'todo': review['counts']['todo'], 'today': review['queue']['total'], 'full': review['queue']['full']}})


@listening_dictation_bp.route('/api/listening_dictation/session/<sid>', methods=['GET'])
def get_session(sid):
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    with _lock:
        session = _load(username)['sessions'].get(sid)
    if not session:
        return jsonify({'error': '这一轮记录不在了'}), 404
    return jsonify({'success': True, 'session': _session_view(session, _catalog())})


# ==================== 每日错词复习 ====================
# 规则都在 utils/dictation_review.py；这里只管读写记录、拼接口。

def _review(username, records, catalog):
    """按最新的作答和设置算出每个词的状态、今天的队列。队列（顺序、下一个是谁）变了就存下来。要在 _lock 里调。"""
    settings = rv.clean_settings(records.get('settings'))
    today = _today()
    states = {key: rv.word_state(entry.get('attempts', []), settings, today)
              for key, entry in records['words'].items() if key in catalog['by_key']}
    before = json.dumps(records.get('review'), sort_keys=True)
    queue = rv.sync_queue(records.setdefault('review', {}), states, settings, today)
    if json.dumps(records['review'], sort_keys=True) != before:
        _save(username, records)
    pool = [s for s in states.values() if s['times'] > 0]
    first_total = sum(1 for s in pool if s['today'])
    first_ok = sum(1 for s in pool if s['today'] == 'ok')
    return {
        'settings': settings, 'day': today, 'states': states, 'queue': queue,
        'counts': {'todo': sum(1 for s in pool if not s['mastered']),
                   'mastered': sum(1 for s in pool if s['mastered']), 'all': len(pool)},
        'today': {
            'day': today, 'total': queue['total'], 'passed': queue['passed'], 'left': queue['left'],
            'retrying': queue['retrying'], 'first_total': first_total, 'first_ok': first_ok,
            'rate': round(first_ok * 100 / first_total) if first_total else None,
            'new_mastered': sum(1 for s in pool if s['mastered'] and s['today'] == 'ok'),
            'done': queue['total'] > 0 and queue['left'] == 0,
        },
    }


def _review_word(catalog, review, key):
    """复习里要听写的一个词：词本身 + 今天写错过的话，连对到第几次了。"""
    if not key or key not in catalog['by_key']:
        return None
    payload = _word_payload(catalog['by_key'][key])
    state = review['states'][key]
    payload['retry'] = ({'need': review['settings']['streak'], 'have': state['run']}
                        if state['today'] == 'retry' else None)
    return payload


def _review_next(catalog, review):
    queue = review['queue']
    return {'today': review['today'], 'next': _review_word(catalog, review, queue['next']),
            'upcoming': _review_word(catalog, review, queue['upcoming'])}


@listening_dictation_bp.route('/listening_review/dictation/review')
def review_page():
    """错词复习和按组听写是同一个页面文件（共用听写那一屏），页面脚本按地址决定显示哪一块。"""
    return send_file('templates/listening_dictation.html')


@listening_dictation_bp.route('/api/listening_dictation/review', methods=['GET'])
def review_overview():
    """错词复习页：今天的进度 + 错词表（错过的词都在，熟练的也在）。"""
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    catalog = _catalog()
    with _lock:
        review = _review(username, _load(username), catalog)
    need = review['settings']['days']
    rows = []
    for key, state in review['states'].items():
        if not state['times']:
            continue
        word = catalog['by_key'][key]
        rows.append({
            'key': key, 'word': word['word'], 'gloss': word.get('gloss') or CATEGORY_LABELS.get(word['category'], ''),
            'category': word['category'], 'times': state['times'],
            'progress': min(state['progress'], need), 'mastered': state['mastered'], 'today': state['today'],
            'last_at': state['last_at'], 'mine': state['mine'],
            'right': _closest(state['mine'], word['accepted']) if state['mine'] else None,
            # 上次那样写属于哪种错法：统计页点「错法分布」的柱子时按它筛
            'kind': rv.classify(state['mine'], word['accepted']) if state['mine'] else None,
        })
    # 错次多的在前；错次相同的，最近作答的在前
    rows.sort(key=lambda r: r['last_at'] or '', reverse=True)
    rows.sort(key=lambda r: -r['times'])
    return jsonify({
        'success': True, 'today': review['today'], 'counts': review['counts'], 'settings': review['settings'],
        'categories': [{'id': c, 'label': CATEGORY_LABELS[c]} for c in CATEGORY_LABELS],
        'rows': rows,
    })


@listening_dictation_bp.route('/api/listening_dictation/review/next', methods=['GET'])
def review_next():
    """今天接下来要听写的词（没有就是都过关了）。"""
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    catalog = _catalog()
    with _lock:
        review = _review(username, _load(username), catalog)
    return jsonify({'success': True, 'settings': review['settings'], **_review_next(catalog, review)})


@listening_dictation_bp.route('/api/listening_dictation/review/answer', methods=['POST'])
def review_answer():
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    body = request.get_json(silent=True) or {}
    text = str(body.get('answer') or '')[:200]
    if not text.strip():
        return jsonify({'error': '还没写答案'}), 400
    try:
        replays = max(0, min(int(body.get('replays') or 0), 99))
    except (TypeError, ValueError):
        replays = 0
    catalog = _catalog()

    with _lock:
        records = _load(username)
        review = _review(username, records, catalog)
        key = review['queue']['next']
        if not key:
            return jsonify({'error': '今天的错词都过关了'}), 409
        if body.get('key') != key:
            return jsonify({'error': '题目对不上，刷新一下页面'}), 409
        word = catalog['by_key'][key]
        ok = text_matches(text, '|'.join(word['accepted']))
        result = {'key': key, 'answer': text, 'ok': ok, 'replays': replays}
        if not ok:
            result['closest'] = _closest(text, word['accepted'])
        records['words'].setdefault(key, {'attempts': []})['attempts'].append({
            'at': _now(), 'answer': text, 'ok': ok, 'replays': replays,
            'source': 'self', 'mode': 'review', 'day': review['day'], 'session': 'review',
        })
        queue = records['review']
        queue['step'] += 1
        queue['last'] = key
        state = rv.word_state(records['words'][key]['attempts'], review['settings'], review['day'])
        if state['today'] == 'retry':
            # 写错了，或者重练中答对了但还没连对够：隔几个词再出现
            queue['due'][key] = queue['step'] + rv.next_gap(review['settings'], state['run'])
        else:
            queue['due'].pop(key, None)
        _save(username, records)
        review = _review(username, records, catalog)
    # 这个词答完以后的状态：ok 首答对 / retry 还要再来 / pass 连对够了
    result['status'] = state['today']
    result['retry'] = {'need': review['settings']['streak'], 'have': state['run']} if state['today'] != 'ok' else None
    return jsonify({'success': True, 'result': result, **_review_next(catalog, review)})


def _today_wrongs(entry, day):
    return [a['answer'] for a in entry.get('attempts', [])
            if a.get('mode') == 'review' and a.get('day') == day and not a.get('ok') and a.get('answer')]


@listening_dictation_bp.route('/api/listening_dictation/review/summary', methods=['GET'])
def review_summary():
    """今日小结：首答正确率（和上一个复习日比）、新熟练、进度清零、明天要复习多少、今天错得最多的 10 个词。"""
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    catalog = _catalog()
    with _lock:
        records = _load(username)
        review = _review(username, records, catalog)
    day, states = review['day'], review['states']

    # 进度清零：今天首答错、而且来之前已经有进度的词
    reset = 0
    for key, state in states.items():
        if state['today'] not in ('retry', 'pass'):
            continue
        for step in rv.walk(records['words'][key].get('attempts', [])):
            if step['review'] and step['first'] and step['day'] == day:
                reset += 1 if step['before_progress'] >= 1 else 0
                break

    attempts = {key: records['words'][key].get('attempts', []) for key in states}
    previous = [r for r in rv.history(attempts, review['settings'], day) if r['day'] < day and r['first']]
    last_rate = round(previous[-1]['first_ok'] * 100 / previous[-1]['first']) if previous else None

    hardest = sorted((k for k, s in states.items() if s['today_wrongs']),
                     key=lambda k: (-states[k]['today_wrongs'], -states[k]['times'], k))[:10]
    top = []
    for key in hardest:
        word = catalog['by_key'][key]
        top.append({'key': key, 'word': word['word'], 'gloss': word.get('gloss') or '',
                    'wrongs': states[key]['today_wrongs'],
                    'answers': list(dict.fromkeys(_today_wrongs(records['words'][key], day)))})
    return jsonify({
        'success': True, 'today': review['today'], 'counts': review['counts'],
        'last_rate': last_rate, 'reset': reset, 'top': top,
        # 明天要复习多少：没熟练的都算，设了每日上限就到上限为止
        'tomorrow': min(review['counts']['todo'], review['settings']['cap'] or review['counts']['todo']),
    })


@listening_dictation_bp.route('/api/listening_dictation/review/stats', methods=['GET'])
def review_stats():
    """统计页签的 6 张图。range = 7 / 14 / all，对按天的图和错法分布生效；错次分布是现在的状态。"""
    username = _username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    catalog = _catalog()
    with _lock:
        records = _load(username)
        review = _review(username, records, catalog)
    settings, states = review['settings'], review['states']
    attempts = {key: records['words'][key].get('attempts', []) for key in states}
    rows = rv.history(attempts, settings, review['day'], lambda key: catalog['by_key'][key]['accepted'])
    span = request.args.get('range') or '14'
    shown = rows if span == 'all' else rows[-(7 if span == '7' else 14):]

    kinds = {k: 0 for k in rv.KINDS}
    for row in shown:
        for kind, count in row['kinds'].items():
            kinds[kind] = kinds.get(kind, 0) + count
    times = [{'label': str(n) if n < 6 else '6+', 'todo': 0, 'mastered': 0} for n in range(1, 7)]
    for state in states.values():
        if state['times']:
            times[min(state['times'], 6) - 1]['mastered' if state['mastered'] else 'todo'] += 1
    return jsonify({
        'success': True, 'need': settings['days'], 'counts': review['counts'],
        'forecast': rv.forecast(rows, review['day']),
        'review_from': next((r['day'] for r in rows if r['first']), None),
        'days': [{k: v for k, v in row.items() if k != 'kinds'} for row in shown],
        'times': times,
        'kinds': [{'id': k, 'label': rv.KIND_LABELS[k], 'count': kinds[k]} for k in rv.KINDS],
    })


@listening_dictation_bp.route('/api/listening_dictation/word', methods=['GET'])
def one_word():
    """一个词的发音地址和拼写：错词表里点播放时现取（COS 链接两小时过期，不随整张表一起发）。"""
    if not _username():
        return jsonify({'error': '未登录或token无效'}), 401
    word = _catalog()['by_key'].get(request.args.get('key') or '')
    if not word:
        return jsonify({'error': '词表里没有这个词'}), 404
    return jsonify({'success': True, 'word': _word_payload(word)})
