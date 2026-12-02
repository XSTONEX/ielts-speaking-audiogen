"""每日错词复习的规则：纯计算，不读写文件。需求文档 docs/dictation-wrong-review-prd.md。

名词
- 错词池：错过、还没熟练的词。错次 = 原平台累计错次 + 本站每一次答错（复习里反复出现时的错也算）。
- 复习日：从凌晨 4 点算起的一天。
- 首答：一个词在某个复习日里的第一次复习作答。
- 熟练进度：连续多少个复习日首答正确。任何地方答错都清零；到了「熟练天数」就算熟练，不再出现。
  某天没复习到这个词：不加也不清零。
- 过关：这个词今天的复习做完了——首答对，或者错了以后连续答对够「连对次数」。

熟练、过关都不存，每次由作答记录按当前设置现算：改设置不丢数据，改回去就恢复原样。
"""

import math
import random
from collections import Counter
from datetime import date, datetime, timedelta

DAY_START_HOUR = 4
VOICES = ('jiufen', 'youdao_uk', 'youdao_us')
DEFAULTS = {
    'streak': 2,          # 连对次数：当天写错的词要连续答对几次才过关
    'days': 3,            # 熟练天数：连续几个复习日首答正确才算熟练
    'cap': 0,             # 每日上限：每天最多复习多少个词，0 = 不限
    'gap_mode': 'fixed',  # 重现间隔：fixed 固定（每连对一次翻倍）/ random 每次在范围里随机取
    'gap': 3,
    'gap_min': 3,
    'gap_max': 6,
    'order': 'times',     # 出题顺序：times 错次多的先 / random 随机
    'ok_pause': 1.2,      # 答对后停几秒再跳
    'bad_pause': 2.2,     # 答错后停几秒再跳
    'voice': 'jiufen',
}
_INT_RANGES = {'streak': (1, 5), 'days': (1, 7), 'cap': (0, 5000), 'gap': (1, 10), 'gap_min': (1, 10), 'gap_max': (1, 10)}
_FLOAT_RANGES = {'ok_pause': (0.5, 5.0), 'bad_pause': (0.5, 10.0)}
_CHOICES = {'gap_mode': ('fixed', 'random'), 'order': ('times', 'random'), 'voice': VOICES}
_NAMES = {'streak': '连对次数', 'days': '熟练天数', 'cap': '每日上限', 'gap': '重现间隔', 'gap_min': '重现间隔',
          'gap_max': '重现间隔', 'ok_pause': '答对停留', 'bad_pause': '答错停留', 'gap_mode': '重现间隔',
          'order': '出题顺序', 'voice': '发音'}


# ==================== 设置 ====================

def _clean_one(key, value):
    """合法就返回整理好的值，不合法返回 None。"""
    if key in _INT_RANGES:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
            return None
        lo, hi = _INT_RANGES[key]
        return int(value) if lo <= value <= hi else None
    if key in _FLOAT_RANGES:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        lo, hi = _FLOAT_RANGES[key]
        return round(float(value), 1) if lo <= value <= hi else None
    if key in _CHOICES:
        return value if value in _CHOICES[key] else None
    return None


def clean_settings(raw):
    """存着的设置 + 默认值。存坏了的项用默认值顶上。"""
    out = dict(DEFAULTS)
    for key, value in (raw or {}).items():
        if key in DEFAULTS:
            cleaned = _clean_one(key, value)
            if cleaned is not None:
                out[key] = cleaned
    if out['gap_min'] > out['gap_max']:
        out['gap_min'], out['gap_max'] = out['gap_max'], out['gap_min']
    return out


def update_settings(stored, body):
    """把 body 里认识的项改进 stored（原地改）。返回出错的说明，没错返回 None；有一项不合法就一项都不改。"""
    changes = {}
    for key, value in (body or {}).items():
        if key not in DEFAULTS:
            continue
        cleaned = _clean_one(key, value)
        if cleaned is None:
            return f'{_NAMES[key]}的值不对'
        changes[key] = cleaned
    merged = clean_settings({**(stored or {}), **changes})
    if 'gap_min' in changes and 'gap_max' in changes and changes['gap_min'] > changes['gap_max']:
        return '重现间隔的范围不对'
    stored.update({key: merged[key] for key in changes})
    if 'gap_min' in changes or 'gap_max' in changes:
        stored['gap_min'], stored['gap_max'] = merged['gap_min'], merged['gap_max']
    return None


# ==================== 复习日 ====================

def _parse(at):
    if isinstance(at, datetime):
        return at
    try:
        return datetime.fromisoformat(str(at).strip().replace(' ', 'T')[:19])
    except ValueError:
        return None


def day_of(at):
    """一个时刻算在哪个复习日：凌晨 4 点前算前一天。"""
    moment = _parse(at)
    if not moment:
        return str(at)[:10]
    return (moment - timedelta(hours=DAY_START_HOUR)).date().isoformat()


def days_between(first, last):
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    return [(start + timedelta(days=i)).isoformat() for i in range(max((end - start).days, -1) + 1)]


# ==================== 一个词的状态 ====================

def walk(attempts):
    """按先后走一遍一个词的作答，每一步给出这一步之后的错次和熟练进度。原平台导入的排在最前。"""
    imported = [a for a in attempts if a.get('source') == 'import']
    own = [a for a in attempts if a.get('source') != 'import']
    times = progress = 0
    first_done = set()
    for a in imported + own:
        is_import = a.get('source') == 'import'
        ok = bool(a.get('ok'))
        if is_import:
            try:
                wrong = max(int(a.get('wrong_count') or 0), 0 if ok else 1)
            except (TypeError, ValueError):
                wrong = 0 if ok else 1
        else:
            wrong = 0 if ok else 1
        review = not is_import and a.get('mode') == 'review'
        day = (a.get('day') or day_of(a.get('at'))) if review else day_of(a.get('at'))
        first = review and day not in first_done
        if review:
            first_done.add(day)
        before_times, before_progress = times, progress
        times += wrong
        if wrong:
            progress = 0
        elif first:
            progress += 1
        yield {'a': a, 'day': day, 'import': is_import, 'review': review, 'first': first, 'wrong': wrong,
               'times': times, 'progress': progress, 'before_times': before_times, 'before_progress': before_progress}


def today_status(oks, streak):
    """今天复习里的作答（按先后的对错）→ (状态, 已经连对几次)。
    None 还没复习到；ok 首答对；retry 错了正在反复出现；pass 错过但已经连对够次数。"""
    if not oks:
        return None, 0
    if oks[0]:
        return 'ok', 0
    run = 0
    for ok in reversed(oks):
        if not ok:
            break
        run += 1
    return ('pass' if run >= streak else 'retry'), run


def word_state(attempts, settings, today):
    times = progress = 0
    last_at = mine = None
    oks = []
    for step in walk(attempts):
        times, progress = step['times'], step['progress']
        a = step['a']
        if step['import']:
            continue
        last_at = a.get('at')
        if not a.get('ok') and a.get('answer'):
            mine = a['answer']
        if step['review'] and step['day'] == today:
            oks.append(bool(a.get('ok')))
    status, run = today_status(oks, settings['streak'])
    return {
        'times': times,                      # 错次；0 = 不在错词池
        'progress': progress,
        'mastered': times > 0 and progress >= settings['days'],
        'last_at': last_at,                  # 最近一次在本站作答
        'mine': mine,                        # 最近一次写错时写的
        'today': status,
        'run': run,
        'today_wrongs': sum(1 for ok in oks if not ok),
    }


# ==================== 今天的队列 ====================

def sync_queue(review, states, settings, today, rng=random):
    """把今天的队列对齐到最新的状态和设置，挑出下一个词。review 是存着的队列，原地改。

    review = {day, order: [词...], due: {词: 到第几次作答时再出现}, step: 今天已经答了几次, last: 上一个答的词, mode: 排序方式}
    返回 {total, full, passed, retrying, left, next, upcoming}。
    """
    if review.get('day') != today:
        review.clear()
        review.update(day=today, order=[], due={}, step=0, last=None, mode=None)
    for name, empty in (('order', []), ('due', {}), ('step', 0), ('last', None), ('mode', None)):
        review.setdefault(name, empty)

    # 今天要过的词：池里没熟练的，加上今天已经复习过的（首答对当场熟练的也算今天的）
    todo = {k for k, s in states.items() if s['times'] > 0 and (not s['mastered'] or s['today'])}
    answered = lambda k: states[k]['today'] is not None   # noqa: E731
    order = [k for k in review['order'] if k in todo]
    known = set(order)
    fresh = [k for k in todo if k not in known]

    def arrange(keys):
        rng.shuffle(keys)
        if settings['order'] == 'times':
            keys.sort(key=lambda k: -states[k]['times'])   # 稳定排序：错次相同的保持打乱的顺序
        return keys

    if review['mode'] != settings['order']:
        # 第一次排，或者换了出题顺序：没答过的重新排，答过的不动
        order = [k for k in order if answered(k)] + arrange([k for k in order if not answered(k)] + fresh)
        review['mode'] = settings['order']
    else:
        order += arrange(fresh)   # 今天新错的词排到队尾
    review['order'] = order

    done = [k for k in order if answered(k)]
    unseen = [k for k in order if not answered(k)]
    full = len(done) + len(unseen)          # 不设上限时今天要过多少个
    if settings['cap']:
        unseen = unseen[:max(settings['cap'] - len(done), 0)]

    retry = [k for k in done if states[k]['today'] == 'retry']
    step = review['step']
    review['due'] = {k: review['due'].get(k, step) for k in retry}
    ready = sorted((review['due'][k], k) for k in retry if review['due'][k] <= step)
    if ready:
        nxt = ready[0][1]
    elif unseen:
        nxt = unseen[0]
    elif retry:
        # 没有新词可以隔开了：间隔自动缩短，挑最早该出现的；能不连着出同一个就不连着出
        waiting = sorted((review['due'][k], k) for k in retry)
        others = [k for _, k in waiting if k != review['last']]
        nxt = others[0] if others else waiting[0][1]
    else:
        nxt = None
    upcoming = next((k for k in unseen if k != nxt), None)

    passed = sum(1 for k in done if states[k]['today'] in ('ok', 'pass'))
    total = len(done) + len(unseen)
    return {'total': total, 'full': full, 'passed': passed, 'retrying': len(retry), 'left': total - passed,
            'next': nxt, 'upcoming': upcoming}


def next_gap(settings, run, rng=random):
    """写错（或重练中答对但还没过关）后隔几个词再出现。run = 已经连对几次。"""
    if settings['gap_mode'] == 'random':
        return rng.randint(settings['gap_min'], settings['gap_max'])
    return settings['gap'] * (2 ** min(run, 6))


# ==================== 错法 ====================

KINDS = ('near', 'far', 'lost', 'plural', 'space')
KIND_LABELS = {'near': '差 1–2 个字母', 'far': '差 3 个以上字母', 'lost': '基本没写出来',
               'plural': '只差单复数', 'space': '只差空格或连字符'}


def _levenshtein(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def classify(answer, accepted):
    """一次答错属于哪种错法：和最像的那个标准写法比。"""
    mine = ' '.join(str(answer).lower().split())
    options = [' '.join(str(a).lower().split()) for a in accepted if a] or ['']
    best = min(options, key=lambda a: _levenshtein(mine, a))
    squash = lambda s: s.replace(' ', '').replace('-', '')   # noqa: E731
    if squash(mine) == squash(best):
        return 'space'
    if mine + 's' == best or best + 's' == mine or mine + 'es' == best or best + 'es' == mine:
        return 'plural'
    distance = _levenshtein(mine, best)
    if distance <= 2:
        return 'near'
    return 'far' if distance <= max(3, len(best) // 2) else 'lost'


# ==================== 按天的历史（统计图表、小结） ====================

def history(all_attempts, settings, today, accepted_of=None):
    """每个复习日一行：这天结束时错词池里各熟练进度的词数，这天进出多少词，答了多少次。

    all_attempts: {词: [作答...]}；accepted_of(词) 给出标准写法，用来给答错归类。
    返回 [{day, pool: [0/N, 1/N, …, 已熟练], new, back, out, first, first_ok, retry, group, secs, kinds}]，
    从第一次在本站作答那天到今天，中间没作答的日子也有一行。
    """
    need = settings['days']
    per_day = {}

    def at_day(day):
        return per_day.setdefault(day, {'new': 0, 'back': 0, 'out': 0, 'first': 0, 'first_ok': 0,
                                        'retry': 0, 'group': 0, 'secs': 0, 'kinds': Counter()})

    timelines = {}
    stamps = []
    for key, attempts in all_attempts.items():
        line = []   # [(复习日, 这天结束时的档位)]；原平台导入的记在 '' 这一天，排在所有日子前面
        for step in walk(attempts):
            bucket = None if not step['times'] else (need if step['progress'] >= need else step['progress'])
            day = '' if step['import'] else step['day']
            if line and line[-1][0] == day:
                line[-1] = (day, bucket)
            else:
                line.append((day, bucket))
            if step['import']:
                continue
            row, a = at_day(day), step['a']
            if step['review']:
                if step['first']:
                    row['first'] += 1
                    row['first_ok'] += 1 if a.get('ok') else 0
                else:
                    row['retry'] += 1
            else:
                row['group'] += 1
            if step['wrong']:
                if not step['before_times']:
                    row['new'] += 1          # 第一次错，进池
                elif step['before_progress'] >= need:
                    row['back'] += 1         # 熟练以后又错，回池
                if accepted_of and a.get('answer'):
                    row['kinds'][classify(a['answer'], accepted_of(key))] += 1
            elif step['before_progress'] < need <= step['progress']:
                row['out'] += 1              # 新熟练
            moment = _parse(a.get('at'))
            if moment:
                stamps.append((moment, day))
        timelines[key] = line

    # 当天净用时：相邻两次作答隔不到两分钟的才算连着在做
    stamps.sort(key=lambda s: s[0])
    for (t0, d0), (t1, d1) in zip(stamps, stamps[1:]):
        gap = (t1 - t0).total_seconds()
        if d0 == d1 and 0 < gap < 120:
            per_day[d1]['secs'] += gap

    if not per_day:
        return []
    days = days_between(min(per_day), max(today, max(per_day)))
    pools = {d: [0] * (need + 1) for d in days}
    for line in timelines.values():
        i, cur = 0, None
        for d in days:
            while i < len(line) and line[i][0] <= d:
                cur = line[i][1]
                i += 1
            if cur is not None:
                pools[d][cur] += 1
    out = []
    for d in days:
        row = per_day.get(d) or at_day(d)
        out.append({'day': d, 'pool': pools[d], **{k: v for k, v in row.items() if k != 'kinds'},
                    'secs': round(row['secs']), 'kinds': dict(row['kinds'])})
    return out


def forecast(rows, today):
    """按最近 3 个完整的复习日每天净减少的未熟练词数，估还要几天；数据不够或者池子没在变小返回 None。"""
    full = [r for r in rows if r['day'] < today]
    if len(full) < 4 or not any(r['first'] for r in full[-3:]):
        return None
    todo = [sum(r['pool'][:-1]) for r in full[-4:]]
    drop = (todo[0] - todo[-1]) / 3
    left = sum(rows[-1]['pool'][:-1])
    if drop <= 0:
        return None
    return math.ceil(left / drop) if left else 0
