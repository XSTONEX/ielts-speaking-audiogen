"""听写词的词根词缀拆分：答错时正确拼写里用浅色「·」把词块隔开（con·ven·ient）。

拆分存在 listening_dictation/morph.json（运行时数据，gitignore，本机和线上各自补齐）：
    {"version": 1, "words": {"convenient": [["con", "前缀", "一起"], ["ven", "词根", "来"], ["ient", "后缀", "形容词"]],
                             "soup": []}}
空数组表示「看过了，不拆」，和「还没拆」（不在 words 里）区分开。

不用手动操作：路由每次读词表都会调 ensure()，发现有没拆过的词就开一个后台线程，
一批批调模型（prompts/dictation_morph.yaml，DeepSeek Flash），拆完一批存一次盘；还没拆好的词照常显示、只是没有点。
模型回复逐个校验，块拼起来和原词不一样的当「不拆」。请求失败的过一阵再试，不影响听写。
.env 里 DICTATION_MORPH_LLM=off 可以关掉后台调用（本机临时验证时用）。
"""

import logging
import os
import re
import threading
import time

from core import call_llm, load_prompt, parse_llm_json
from utils.json_store import load_json, save_json_atomic

FILE_NAME = 'morph.json'
PROMPT = 'dictation_morph'
BATCH = 40
MIN_LEN = 4             # 三个字母以内的词不拆，也不去问
MAX_SEGMENTS = 5
GIVE_UP_AFTER = 2       # 同一个词连着几次不在回复里，就当「不拆」，免得一直问
RETRY_AFTER = 600       # 请求失败后隔多久再试（秒）
KINDS = ('前缀', '词根', '后缀', '词')
TOKEN = re.compile(r'[A-Za-z]+')

_lock = threading.RLock()
_cache = {}             # path -> (mtime, words)
_state = {'running': False, 'failed_at': 0.0, 'misses': {}}


def _path(base_dir):
    return os.path.join(base_dir, FILE_NAME)


def tokens_of(words):
    """词表里要拆的词：常规词的每种写法拆成单词，只要纯字母、四个字母以上的，统一小写。"""
    out = set()
    for w in words:
        if w.get('category') != 'regular':
            continue
        for spelling in w.get('accepted') or [w.get('word') or '']:
            out.update(t.lower() for t in TOKEN.findall(spelling) if len(t) >= MIN_LEN)
    return sorted(out)


def load(base_dir):
    path = _path(base_dir)
    stamp = os.path.getmtime(path) if os.path.exists(path) else None
    with _lock:
        hit = _cache.get(path)
        if not hit or hit[0] != stamp:
            data = load_json(path, {}) if stamp else {}
            hit = (stamp, dict((data or {}).get('words') or {}))
            _cache[path] = hit
        return hit[1]


def lookup(base_dir, spellings):
    """这个词各种写法里出现的单词 → 拆分；只给拆了的（空数组的不给）。"""
    words = load(base_dir)
    out = {}
    for spelling in spellings:
        for t in TOKEN.findall(spelling or ''):
            segs = words.get(t.lower())
            if segs:
                out[t.lower()] = segs
    return out


def validate(token, segs):
    """模型给的拆分合不合格：合格返回整理过的块列表（[] 表示不拆），不合格返回 None。"""
    if segs == []:
        return []
    if not isinstance(segs, list) or not 2 <= len(segs) <= MAX_SEGMENTS:
        return None
    out = []
    for seg in segs:
        if not (isinstance(seg, list) and len(seg) == 3 and all(isinstance(x, str) for x in seg)):
            return None
        text, kind, meaning = seg[0], seg[1].strip(), seg[2].strip()[:12]
        if not text or kind not in KINDS:
            return None
        out.append([text.lower(), kind, meaning])
    if ''.join(s[0] for s in out) != token.lower():
        return None
    return out


def pending(base_dir, tokens):
    words = load(base_dir)
    return [t for t in tokens if t not in words]


def _save(base_dir, updates):
    with _lock:
        words = dict(load(base_dir))
        words.update(updates)
        save_json_atomic(_path(base_dir), {'version': 1, 'words': dict(sorted(words.items()))})


def fill(base_dir, tokens, llm=call_llm, cfg=None):
    """同步把 tokens 里没拆过的词拆完，一批存一次盘。请求出错直接抛（后台线程会记下失败时间）。"""
    cfg = cfg or load_prompt(PROMPT)
    todo = pending(base_dir, tokens)
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        messages = [{'role': 'system', 'content': cfg['system_prompt']},
                    {'role': 'user', 'content': cfg['user_prompt'].format(words='\n'.join(batch))}]
        reply = parse_llm_json(llm(cfg, messages))
        got = reply.get('words') if isinstance(reply, dict) else None
        got = got if isinstance(got, dict) else {}
        got = {str(k).lower(): v for k, v in got.items()}
        updates, bad = {}, []
        for t in batch:
            if t in got:
                segs = validate(t, got[t])
                if segs is None:
                    bad.append(t)
                updates[t] = segs or []
                _state['misses'].pop(t, None)
            else:
                misses = _state['misses'][t] = _state['misses'].get(t, 0) + 1
                if misses >= GIVE_UP_AFTER:
                    updates[t] = []
        if bad:
            logging.info('听写拆词：%d 个词的拆分没通过校验，当不拆处理：%s', len(bad), ', '.join(bad[:20]))
        if updates:
            _save(base_dir, updates)
    return len(todo)


def enabled(cfg=None):
    if (os.getenv('DICTATION_MORPH_LLM') or '').strip().lower() in ('off', '0', 'false', 'no'):
        return False
    cfg = cfg or load_prompt(PROMPT)

    def has_key(model):
        model = model or ''
        env = ('AIHUBMIX_API_KEY' if model.startswith('aihubmix/') else
               'DEEPSEEK_API_KEY' if model.startswith('deepseek') else 'WILDAPI_API_KEY')
        return bool(os.getenv(env))
    return has_key(cfg.get('model')) or has_key(cfg.get('fallback_model'))


def ensure(base_dir, tokens, llm=call_llm):
    """有没拆过的词就在后台补拆；已经在跑、刚失败过、没配模型都直接返回。返回是不是新开了线程。"""
    if not tokens or not pending(base_dir, tokens):
        return False
    with _lock:
        if _state['running'] or time.time() - _state['failed_at'] < RETRY_AFTER:
            return False
        try:
            cfg = load_prompt(PROMPT)
        except OSError:
            return False
        if not enabled(cfg):
            return False
        _state['running'] = True

    def work():
        try:
            n = fill(base_dir, tokens, llm, cfg)
            logging.info('听写拆词：补拆了 %d 个词', n)
        except Exception as exc:
            _state['failed_at'] = time.time()
            logging.warning('听写拆词失败，%d 秒后再试：%s', RETRY_AFTER, exc)
        finally:
            _state['running'] = False

    threading.Thread(target=work, name='dictation-morph', daemon=True).start()
    return True
