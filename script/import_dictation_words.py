"""把原平台导出的「听力填空词表」JSON 整理成听写模块用的词表。

用法（在项目根目录）：
    python3 -I script/import_dictation_words.py page-01.json page-02.json
    python3 -I script/import_dictation_words.py page-01.json page-02.json --history-user KaidaOcea

- 词表写到 listening_dictation/words.json（所有人共用）。
- 加 --history-user 时，把原平台的对错记录导进这个用户的听写记录，标成「来自原平台」：
  只用来给错词复习打底，不算进这里的进度和正确率。重复运行会先清掉上次导入的那些，再重新导。
- 只用标准库：原始 JSON 是下载来的文件，按约定用 python -I 跑，不加载项目里的模块。
"""

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, 'listening_dictation')

CATEGORIES = ('regular', 'temporal', 'numeric_value', 'name_spelling', 'identifier_string')
STATES = {'latest_correct': True, 'latest_wrong': False}
AUDIO_URL = re.compile(r'^https://static\.9fnnn\.com/[\w./-]+\.mp3$')
USERNAME = re.compile(r'^[\w-]{1,64}$')


def fail(msg):
    sys.exit(f'导入失败：{msg}')


def text(value, field, limit=200):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        fail(f'{field} 不是合法的文字：{value!r}')
    return value.strip()


def clean_hint(hint, word):
    """原平台的讲解：{label, lines: [[{type: text|code, value}]]}，原样保留，只校验形状。"""
    if hint is None:
        return None
    if not isinstance(hint, dict) or not isinstance(hint.get('lines'), list):
        fail(f'{word} 的 hint 形状不对')
    lines = []
    for line in hint['lines']:
        if not isinstance(line, list):
            fail(f'{word} 的 hint 行不是列表')
        segs = []
        for seg in line:
            if not isinstance(seg, dict) or seg.get('type') not in ('text', 'code') or not isinstance(seg.get('value'), str):
                fail(f'{word} 的 hint 片段不对')
            segs.append({'type': seg['type'], 'value': seg['value'][:500]})
        lines.append(segs)
    return {'label': str(hint.get('label') or '')[:20], 'lines': lines}


def load_words(paths):
    raw = []
    for path in paths:
        with open(path, encoding='utf-8') as f:
            doc = json.load(f)
        if str(doc.get('code')) != '200' or not isinstance(doc.get('data', {}).get('words'), list):
            fail(f'{path} 不是词表导出文件')
        raw += doc['data']['words']
    return raw


def build(raw):
    words, history, seen = [], {}, set()
    for w in raw:
        key = text(w.get('key'), 'key', 300)
        if key in seen:
            continue
        seen.add(key)
        word = text(w.get('word'), 'word')
        accepted = [text(a, f'{word} 的 acceptedAnswers') for a in (w.get('acceptedAnswers') or [])]
        if not accepted:
            fail(f'{word} 没有标准答案')
        if w.get('category') not in CATEGORIES:
            fail(f'{word} 的题型不认识：{w.get("category")!r}')
        parts = sorted({str(p) for p in (w.get('parts') or [])})
        if not parts or any(p not in '1234' for p in parts):
            fail(f'{word} 的 Part 不对：{parts!r}')
        letter = str(w.get('letter') or '')
        if not re.fullmatch(r'[A-Z#]', letter):
            fail(f'{word} 的首字母不对：{letter!r}')
        audio = str(w.get('answerAudioUrl') or '')
        if not AUDIO_URL.match(audio):
            fail(f'{word} 的音频地址不是原平台的 mp3：{audio!r}')
        words.append({
            'key': key,
            'word': word,
            'accepted': accepted,
            'gloss': str(w.get('glossZh') or '')[:80],
            'hint': clean_hint(w.get('hint'), word),
            'category': w['category'],
            'parts': parts,
            'letter': letter,
            'audio_src': audio,
        })
        if w.get('state') in STATES:
            history[key] = {
                'ok': STATES[w['state']],
                'answer': str(w.get('latestUserAnswer') or '')[:200],
                'at': str(w.get('latestAt') or ''),
                'wrong_count': int(w.get('wrongHistoryCount') or 0),
            }
    words.sort(key=lambda x: (x['word'].lower(), x['key']))
    return words, history


def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.', suffix='.tmp', dir=os.path.dirname(path))
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def import_history(username, history):
    path = os.path.join(OUT_DIR, f'{username}_records.json')
    records = {}
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            records = json.load(f)
    entries = records.setdefault('words', {})
    for entry in entries.values():
        entry['attempts'] = [a for a in entry.get('attempts', []) if a.get('source') != 'import']
    for key, h in history.items():
        entries.setdefault(key, {'attempts': []})['attempts'].insert(0, {
            'at': h['at'], 'answer': h['answer'], 'ok': h['ok'], 'source': 'import',
            'wrong_count': h['wrong_count'],
        })
    records['words'] = {k: v for k, v in entries.items() if v['attempts']}
    records.setdefault('sessions', {})
    records['imported_at'] = datetime.now().isoformat(timespec='seconds')
    save(path, records)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('files', nargs='+')
    parser.add_argument('--history-user')
    args = parser.parse_args()

    words, history = build(load_words(args.files))
    save(os.path.join(OUT_DIR, 'words.json'), {
        'version': 1, 'imported_at': datetime.now().isoformat(timespec='seconds'), 'words': words,
    })
    print(f'词表：{len(words)} 个词 → listening_dictation/words.json')

    if args.history_user:
        if not USERNAME.match(args.history_user):
            fail('用户名不对')
        path = import_history(args.history_user, history)
        right = sum(1 for h in history.values() if h['ok'])
        print(f'原平台记录：对 {right}、错 {len(history) - right} → {os.path.relpath(path, ROOT)}')


if __name__ == '__main__':
    main()
