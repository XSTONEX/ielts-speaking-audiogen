from flask import Blueprint, request, jsonify, send_file
import os, json, re, uuid, threading, shutil, requests, time, html, logging
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from datetime import datetime
from openai import OpenAI
from core import (
    LISTENING_REVIEW_DIR, is_token_valid, load_tokens, get_proxies,
    get_openai_http_client, load_prompt, is_safe_path_segment, call_gemini_llm, parse_llm_json, call_llm,
)
from utils.audio_segment import transcribe_segmented, probe_duration
from utils.json_store import save_json_atomic
from utils import jiufen_listening, listening_grade
from utils.jiufen_import import JiufenFormatError

listening_review_bp = Blueprint('listening_review', __name__)

# 转录线程和请求会同时读改写 {user}_projects.json / data.json, 统一用这把锁串行;
# 生产是单进程 (python app.py), 线程锁就够
_store_lock = threading.RLock()
# 本进程里正在跑的转录任务 {project_id: Thread}; 服务重启后为空,
# 列表里还标着转录中/翻译中却不在这里的项目, 就是被重启打断的
_active_jobs = {}
BUSY_STATUSES = ('downloading', 'processing', 'translating')
INTERRUPTED_ERROR = '服务器重启打断了处理，点重试继续'
# 九分学长 JSON 预解析的结果先放在内存里，点「导入」时按 key 取，不用再传一遍几 MB 的 JSON
# {key: {'user', 'at', 'parsed'}}; 服务重启就没了, 前端提示重新粘贴
_jiufen_previews = {}
PREVIEW_TTL = 2 * 3600
PREVIEWS_PER_USER = 3

ALLOWED_EXTENSIONS = {'.mp3', '.wav', '.m4a', '.flac', '.ogg', '.mp4', '.webm'}
MAX_FILE_SIZE = 25 * 1024 * 1024  # 25MB
# 收藏句错误分类 A–E; JSON 对象键一律转成字符串
ERROR_TAG_KEYS = ('locate', 'vocab', 'phonetic', 'spelling', 'distractor')
# 旧 id 并入 A–E; 同义替换默认 A(定位), 数字错误默认 C(辨音)
LEGACY_ERROR_TAG_MAP = {
    'preview': 'locate',
    'attention': 'locate',
    'synonym': 'locate',
    'liaison': 'phonetic',
    'number': 'phonetic',
}


# ==================== Helper Functions ====================

def _user_projects_path(username):
    return os.path.join(LISTENING_REVIEW_DIR, f'{username}_projects.json')

def _load_user_projects(username):
    path = _user_projects_path(username)
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            return []
    return []

def _save_user_projects(username, projects):
    # 先写临时文件再替换: 写到一半时别的请求读到空文件会当成没有项目, 再一保存就全丢了
    save_json_atomic(_user_projects_path(username), projects)

def _project_dir(project_id):
    return os.path.join(LISTENING_REVIEW_DIR, project_id)

def _project_data_path(project_id):
    return os.path.join(_project_dir(project_id), 'data.json')

def _transcript_path(project_id):
    """转录成功后先存一份原始字幕, 只是润色翻译失败时重试直接用它, 不再花钱重新转录"""
    return os.path.join(_project_dir(project_id), 'transcript.json')

def _exam_path(project_id):
    """九分学长导入的篇：题目 + 每次做题记录（答案、划线）; 和 data.json 分开存, 处理中也能合并新的做题记录"""
    return os.path.join(_project_dir(project_id), 'exam.json')

def _load_exam(project_id):
    path = _exam_path(project_id)
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            exam = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return exam if isinstance(exam, dict) else None

def _load_saved_transcript(project_id):
    path = _transcript_path(project_id)
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            saved = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(saved, dict) or not isinstance(saved.get('segments'), list) or not saved['segments']:
        return None
    return saved

def _load_project_data(project_id):
    path = _project_data_path(project_id)
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            return None
    return None

def _save_project_data(project_id, data):
    save_json_atomic(_project_data_path(project_id), data)

def _generate_project_id():
    return f"lr_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{str(uuid.uuid4())[:8]}"

def _get_auth_username():
    """Extract and validate token, return username or None."""
    token = request.headers.get('Authorization', '').replace('Bearer ', '')
    if not token:
        token = request.args.get('token', '')
    if not token or not is_token_valid(token):
        return None
    tokens = load_tokens()
    return tokens.get(token, {}).get('username')

def _find_user_project(username, project_id):
    """Find a project by id in user's project list. Returns (projects, index) or (projects, -1)."""
    projects = _load_user_projects(username)
    for i, p in enumerate(projects):
        if p['id'] == project_id:
            return projects, i
    return projects, -1


def _recover_interrupted_projects(username):
    """
    把被服务重启打断的项目 (还标着转录中/翻译中, 但本进程没有对应线程) 改成失败, 好让用户点重试
    字幕已经存下来的记成润色失败, 重试时直接从翻译开始
    """
    with _store_lock:
        projects = _load_user_projects(username)
        changed = False
        for p in projects:
            if p.get('status') in BUSY_STATUSES and p['id'] not in _active_jobs:
                has_transcript = _load_saved_transcript(p['id']) is not None
                if p.get('status') == 'downloading':
                    phase = 'download'
                elif has_transcript or p.get('status') == 'translating':
                    phase = 'polish'
                else:
                    phase = 'transcribe'
                p.update(
                    status='error',
                    error=INTERRUPTED_ERROR,
                    error_phase=phase,
                    updated_at=datetime.now().isoformat(),
                )
                changed = True
        if changed:
            _save_user_projects(username, projects)
        return projects


def _start_job(project_id, audio_path, username, reuse_transcript=False):
    """登记并启动转录线程; 调用方要在同一次持锁里先把状态存成转录中/翻译中"""
    return _start_thread(project_id, _transcribe_async, (project_id, audio_path, username, reuse_transcript))


def _start_thread(project_id, target, args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    with _store_lock:
        _active_jobs[project_id] = thread
    thread.start()
    return thread


def _serialized(view):
    """整个请求持锁执行: 读改写项目文件的接口都要串行, 不然并发时会丢一次修改"""
    @wraps(view)
    def wrapper(*args, **kwargs):
        with _store_lock:
            return view(*args, **kwargs)
    return wrapper


def _canonical_error_tag(tag):
    """
    新分类原样返回; 旧分类按对照表并入; 未知返回 None
    """
    if not isinstance(tag, str):
        return None
    if tag in ERROR_TAG_KEYS:
        return tag
    return LEGACY_ERROR_TAG_MAP.get(tag)


def _normalize_error_tags(raw):
    """
    把 error_tags 收成 {segment_id: [合法 tag, ...]}
    旧分类按对照表并入; 未知 tag 丢弃; 空列表的句子不保留
    """
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        if not isinstance(value, list):
            continue
        present = set()
        for tag in value:
            mapped = _canonical_error_tag(tag)
            if mapped:
                present.add(mapped)
        ordered = [tag for tag in ERROR_TAG_KEYS if tag in present]
        if ordered:
            out[str(key)] = ordered
    return out


def _persist_migrated_error_tags(project_id, data):
    """
    读到旧分类时当场改写并落盘, 避免下次再看到旧 id
    """
    if not isinstance(data, dict):
        return data
    raw = data.get('error_tags', {})
    migrated = _normalize_error_tags(raw)
    if migrated != (raw if isinstance(raw, dict) else {}):
        data['error_tags'] = migrated
        _save_project_data(project_id, data)
    return data


def _segment_exists(data, segment_id):
    for seg in data.get('segments') or []:
        if seg.get('id') == segment_id or str(seg.get('id')) == str(segment_id):
            return True
    return False


# ==================== 题目栏：划词、三击查词、题目译文 ====================
# 页面上的下标是 JS 字符串下标（UTF-16 码元），这里按同样的口径算

def _u16_len(text):
    return len(text.encode('utf-16-le')) // 2


def _u16_slice(text, start, end):
    return text.encode('utf-16-le')[start * 2:end * 2].decode('utf-16-le', errors='replace')


class _LayoutText(HTMLParser):
    """原题版式（content_html）的纯文字：空格框（ir-blank）里的题号不算，去掉标签不补空格，
    和页面上去掉空格框后的 textContent 一样，划词的下标按它算。cuts 记着每个块（一行笔记、一个格子）从哪开始，取上下文用。"""
    BLOCKS = {'p', 'li', 'td', 'th', 'div', 'tr', 'br', 'dt', 'dd', 'caption', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}

    def __init__(self, raw):
        super().__init__(convert_charrefs=True)
        self.text, self.cuts, self._blank = '', [0], 0
        self.feed(raw or '')
        self.close()
        self.cuts.append(len(self.text))

    def handle_starttag(self, tag, attrs):
        if self._blank:
            self._blank += tag == 'span'
        elif tag == 'span' and 'ir-blank' in (dict(attrs).get('class') or '').split():
            self._blank = 1
        elif tag in self.BLOCKS:
            self.cuts.append(len(self.text))

    def handle_endtag(self, tag):
        if self._blank:
            self._blank -= tag == 'span'
        elif tag in self.BLOCKS:
            self.cuts.append(len(self.text))

    def handle_data(self, data):
        if not self._blank:
            self.text += data

    def lines_around(self, at, spread=1):
        """at 所在的块，前后各带 spread 块（表格里一个格子太短，带上同一行的邻居才看得懂）"""
        cuts = sorted(set(self.cuts))
        spans = [(a, b) for a, b in zip(cuts, cuts[1:]) if self.text[a:b].strip()]
        hit = next((k for k, (a, b) in enumerate(spans) if a <= at < b), None)
        if hit is None:
            return ''
        picked = spans[max(0, hit - spread):hit + spread + 1]
        return ' | '.join(' '.join(self.text[a:b].split()) for a, b in picked)


def _question_blocks(exam):
    """题目里能划词的每一段文字：{块名: (文字, 是不是原题版式)}。块名和页面上的 data-qk 一一对应：
    g<组>.title 题组小标题、g<组>.o<字母> 题组公共选项框、g<组>.layout 原题版式（笔记 / 表格 / 表单）、
    g<组>.q<题号> 题干、g<组>.q<题号>.<字母> 这道题的选项"""
    blocks = {}
    for gi, g in enumerate((exam or {}).get('groups') or []):
        if not isinstance(g, dict):
            continue
        if str(g.get('title') or '').strip():
            blocks[f'g{gi}.title'] = (g['title'], False)
        for o in g.get('options') or []:
            if isinstance(o, dict) and str(o.get('text') or '').strip():
                blocks[f"g{gi}.o{o.get('key')}"] = (o['text'], False)
        if g.get('content_html'):
            blocks[f'g{gi}.layout'] = (_LayoutText(g['content_html']).text, True)
        for q in g.get('questions') or []:
            if not isinstance(q, dict):
                continue
            if str(q.get('text') or '').strip():
                blocks[f"g{gi}.q{q.get('num')}"] = (q['text'], False)
            for o in q.get('options') or []:
                if isinstance(o, dict) and str(o.get('text') or '').strip():
                    blocks[f"g{gi}.q{q.get('num')}.{o.get('key')}"] = (o['text'], False)
    return blocks


def _question_range_ok(exam, qk, start, end, word):
    """题目里的一段：块要在、范围在块里、存下的词和那段文字对得上。
    原题版式宽松一点（页面排版和存的 HTML 可能差几个空白）：词在版式里、范围没出界就算。"""
    block = _question_blocks(exam).get(qk) if isinstance(qk, str) else None
    if not block or not word or not (0 <= start < end):
        return False
    body, is_layout = block
    if is_layout:
        return end <= _u16_len(body) + 200 and ' '.join(word.split()) in ' '.join(body.split())
    return end <= _u16_len(body) and _u16_slice(body, start, end) == word


def _question_context(exam, qk, start, word):
    """题目里一个词的上下文：题干 / 选项就是那一句（选项前面带上题干）；版式是那一行，表格带上左右的格子"""
    groups = (exam or {}).get('groups') or []
    m = re.match(r'^g(\d+)\.(?:q([^.]+)(?:\.(.+))?|o(.+)|title|layout)$', qk or '')
    if not m or int(m.group(1)) >= len(groups):
        return ''
    g = groups[int(m.group(1))]
    if qk.endswith('.layout'):
        lay = _LayoutText(g.get('content_html'))
        at = lay.text.find(word, max(0, start - 40))
        return lay.lines_around(at if at >= 0 else max(0, lay.text.find(word)), spread=2)
    body = _question_blocks(exam).get(qk, ('', False))[0]
    if m.group(3):   # 选项：前面带上题干
        q = next((q for q in g.get('questions') or [] if str(q.get('num')) == m.group(2)), {})
        stem = str(q.get('text') or '').strip()
        return f'{stem} → {body}' if stem else body
    return body


def _question_where(exam, qk):
    """笔记本里写在题目生词旁边的「第 N 题 · 哪里」和跳过去用的题号"""
    groups = (exam or {}).get('groups') or []
    m = re.match(r'^g(\d+)\.(?:q([^.]+)(?:\.(.+))?|o(.+)|(title)|(layout))$', qk or '')
    if not m or int(m.group(1)) >= len(groups):
        return None, '题目'
    g = groups[int(m.group(1))]
    first = next((str(q.get('num')) for q in g.get('questions') or [] if isinstance(q, dict)), None)
    rng = str(g.get('range') or '').strip()
    if m.group(2):
        return m.group(2), f'第 {m.group(2)} 题 · 选项 {m.group(3)}' if m.group(3) else f'第 {m.group(2)} 题'
    if m.group(4):
        return first, f'{rng or "这组题"} · 选项 {m.group(4)}'
    return first, rng or '题目'


def _vocab_context(data, exam, segment_id, qk, start, end, word):
    """AI 释义用的上下文；范围对不上返回 None。字幕里是那一句，句子太短就带上前后句"""
    if qk is not None:
        if not _question_range_ok(exam, qk, start, end, word):
            return None
        return _question_context(exam, qk, start, word)
    segs = (data or {}).get('segments') or []
    k = next((i for i, s in enumerate(segs) if str(s.get('id')) == str(segment_id)), None)
    if k is None:
        return None
    text = segs[k].get('text') or ''
    if not (0 <= start < end <= _u16_len(text)) or (_u16_slice(text, start, end) != word and word not in text):
        return None
    if len(text) < 60:
        text = ' '.join(s.get('text') or '' for s in segs[max(0, k - 1):k + 2])
    return text


LOOKUP_WORD_CHARS = 80
LOOKUP_CONTEXT_CHARS = 600
LOOKUP_MEANING_CHARS = 60
QZH_MAX_ITEMS = 400
QZH_MAX_CHARS = 600
_QZH_BLANK = re.compile(r'\[\d+\]')


def _qzh_key(text):
    return ' '.join(str(text or '').split())


def _question_texts(exam):
    """页面上会要译文的题目文字（和页面算法一样）：题组小标题、选项框、题干（空格 ____ 写成 [题号]）、选项。
    原题版式的每一行由页面拆好发过来，这里只核对它确实在版式里。"""
    texts, layouts = set(), []
    for g in (exam or {}).get('groups') or []:
        if not isinstance(g, dict):
            continue
        for t in [g.get('title')] + [o.get('text') for o in g.get('options') or [] if isinstance(o, dict)]:
            if t:
                texts.add(_qzh_key(t))
        if g.get('content_html'):
            layouts.append(re.sub(r'\s+', '', _LayoutText(g['content_html']).text))
        for q in g.get('questions') or []:
            if not isinstance(q, dict):
                continue
            if q.get('text'):
                texts.add(_qzh_key(re.sub(r'_{2,}', f"[{q.get('num')}]", str(q['text']))))
            for o in q.get('options') or []:
                if isinstance(o, dict) and o.get('text'):
                    texts.add(_qzh_key(o['text']))
    return texts, layouts


def _qzh_allowed(text, texts, layouts):
    if text in texts:
        return True
    # 页面把空格框写成 [题号]、<br> 写成空格；版式的纯文字里空格框不占位置。空白全去掉再比
    bare = re.sub(r'\s+', '', _QZH_BLANK.sub('', text))
    return bool(bare) and any(bare in lay for lay in layouts)


def _translate_question_batch(cfg, batch, retry=True):
    """翻一批 [{id, en}]；返回 {id: 译文}。回复解析不出来就重试一次，再不行对半拆开，拆到单条还不行就留空"""
    reply = call_llm(cfg, [
        {'role': 'system', 'content': cfg['system_prompt']},
        {'role': 'user', 'content': cfg['user_prompt'].format(items_json=json.dumps(batch, ensure_ascii=False))},
    ])
    try:
        parsed = parse_llm_json(reply)
    except ValueError as e:
        logging.warning('[listening_question_translate] %d 条的回复解析失败：%s', len(batch), e)
        if retry:
            return _translate_question_batch(cfg, batch, retry=False)
        if len(batch) == 1:
            return {}
        out = {}
        for half in (batch[:len(batch) // 2], batch[len(batch) // 2:]):
            out.update(_translate_question_batch(cfg, half, retry=False))
        return out
    rows = parsed.get('items') if isinstance(parsed, dict) else parsed
    wanted = {b['id'] for b in batch}
    got = {str(r.get('id')): ' '.join(str(r.get('zh') or '').split()) for r in rows or [] if isinstance(r, dict)}
    return {k: v for k, v in got.items() if k in wanted and v}


def _translate_questions(texts):
    """[英文] → {英文: 译文}；接口本身出错（没 key、超时、5xx）抛出去，个别条目没翻出来就缺着"""
    if not texts:
        return {}
    cfg = load_prompt('listening_question_translate')
    items = [{'id': f't{i}', 'en': t} for i, t in enumerate(texts)]
    size = max(1, int(cfg.get('batch_size') or 40))
    batches = [items[i:i + size] for i in range(0, len(items), size)]
    workers = min(len(batches), max(1, int(cfg.get('batch_concurrency') or 3)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda b: _translate_question_batch(cfg, b), batches))
    by_id = {k: v for r in results for k, v in r.items()}
    return {it['en']: by_id[it['id']] for it in items if by_id.get(it['id'])}


def _parse_transcription_response(result, provider_label):
    """从 verbose_json 转录结果解析 segments + duration。"""
    segments = []
    for i, seg in enumerate(result.get('segments', [])):
        segments.append({
            'id': i,
            'start': seg['start'],
            'end': seg['end'],
            'text': seg.get('text', '').strip()
        })
    duration = result.get('duration', 0)
    if not segments and not (result.get('text') or '').strip():
        return None, f'{provider_label}: empty transcription'
    return {'segments': segments, 'duration': duration}, None


# 这些状态码重试前必须退避；其余非 2xx 立刻失败或按原逻辑走
RETRY_AFTER_BACKOFF = (429, 500, 502, 503, 504)


def _post_audio_transcription(url, api_key, model, audio_file_path, proxies, max_retries, provider_label):
    """通用 OpenAI 兼容 audio/transcriptions 调用（verbose_json + segment）。"""
    for attempt in range(max_retries):
        try:
            with open(audio_file_path, 'rb') as audio_file:
                files = {'file': (os.path.basename(audio_file_path), audio_file)}
                data = {
                    'model': model,
                    'response_format': 'verbose_json',
                    'timestamp_granularities[]': 'segment',
                    'temperature': '0'
                }
                headers = {'Authorization': f'Bearer {api_key}'}
                # 连接/上传/读回：tuple 的第一项也会约束 body 写出时间。
                # 8MB+ 音频在弱网上 (10, 300) 会触发 write timeout，故放宽到 60s 连接/上传、10min 读。
                response = requests.post(
                    url, headers=headers, files=files, data=data,
                    timeout=(60, 600), proxies=proxies,
                )

                if response.status_code == 200:
                    return _parse_transcription_response(response.json(), provider_label)

                error_msg = f'{provider_label} API error: HTTP {response.status_code}'
                try:
                    detail = response.json()
                    if 'error' in detail:
                        msg = detail['error'].get('message', detail['error']) if isinstance(detail['error'], dict) else detail['error']
                        error_msg += f' - {msg}'
                except Exception:
                    error_msg += f' - {response.text[:200]}'

                if response.status_code in [400, 401, 403, 413]:
                    return None, error_msg
                if attempt == max_retries - 1:
                    return None, error_msg
                # 限流/网关错误必须退避后再来。WildAPI 背后是 Azure S0，实测约 3 个
                # 请求就会被限一次；这里不 sleep 的话三次重试会在几毫秒内烧完。
                if response.status_code in RETRY_AFTER_BACKOFF:
                    time.sleep(min(30, 3 * (attempt + 1)))

        except requests.exceptions.Timeout:
            if attempt == max_retries - 1:
                return None, '请求超时'
            time.sleep(2 ** attempt)
        except requests.exceptions.ConnectionError as e:
            if attempt == max_retries - 1:
                return None, f'连接错误: {e}'
            time.sleep(2 ** attempt)
        except Exception as e:
            if attempt == max_retries - 1:
                return None, str(e)
            time.sleep(2 ** attempt)

    return None, f'转录失败，已重试 {max_retries} 次'


def _call_groq_transcription(audio_file_path, max_retries=6):
    """Call Groq Whisper API with verbose_json to get timestamped segments."""
    api_key = os.getenv('GROQ_API_KEY')
    if not api_key:
        return None, 'GROQ_API_KEY not configured'

    return _post_audio_transcription(
        url='https://api.groq.com/openai/v1/audio/transcriptions',
        api_key=api_key,
        model='whisper-large-v3-turbo',
        audio_file_path=audio_file_path,
        proxies=get_proxies(),
        max_retries=max_retries,
        provider_label='Groq',
    )


def _call_wildapi_transcription(audio_file_path, max_retries=6):
    """Call WildAPI Whisper (whisper-1) with verbose_json segments. 国内可直连。"""
    api_key = os.getenv('WILDAPI_API_KEY')
    if not api_key:
        return None, 'WILDAPI_API_KEY not configured'

    base = (os.getenv('WILDAPI_BASE_URL') or 'https://api.gptsapi.net/v1').rstrip('/')
    return _post_audio_transcription(
        url=f'{base}/audio/transcriptions',
        api_key=api_key,
        model=os.getenv('LISTENING_ASR_MODEL') or 'whisper-1',
        audio_file_path=audio_file_path,
        proxies=None,  # WildAPI 实测国内直连可用
        max_retries=max_retries,
        provider_label='WildAPI',
    )


def _call_transcription(audio_file_path):
    """按 LISTENING_ASR_PROVIDER 调度 ASR（默认 wildapi，可回切 groq）。"""
    provider = (os.getenv('LISTENING_ASR_PROVIDER') or 'wildapi').strip().lower()
    if provider == 'groq':
        return _call_groq_transcription(audio_file_path)
    if provider != 'wildapi':
        return None, f'Unknown LISTENING_ASR_PROVIDER: {provider}'
    return _call_wildapi_transcription(audio_file_path)


def _transcribe(audio_file_path):
    """转录入口：按长静音切段后逐段转录。

    整篇直接送会让 Whisper 在雅思的「看题静音」处崩坏成重复循环（见
    utils/audio_segment 的说明）。ffmpeg 不可用或音频没有长静音时，
    transcribe_segmented 自己会回退成整篇调用。
    """
    if (os.getenv('LISTENING_ASR_SEGMENT') or '1').strip().lower() in ('0', 'false', 'no'):
        return _call_transcription(audio_file_path)
    try:
        return transcribe_segmented(audio_file_path, _call_transcription)
    except Exception as e:
        print(f'切段转录异常，回退整篇: {e}')
        return _call_transcription(audio_file_path)


def _parse_polish_result(content, model_name):
    """解析润色 LLM 返回的 JSON（支持 {segments:[...]} 或顶层数组）。"""
    if not content or not content.strip():
        return None, f'{model_name} returned empty content'
    try:
        result = parse_llm_json(content)
    except ValueError as e:
        return None, f'{model_name} returned invalid JSON: {e}'

    if isinstance(result, dict) and 'segments' in result:
        return result['segments'], None
    if isinstance(result, list):
        return result, None
    return None, f'Unexpected {model_name} response structure'


def _polish_and_translate_with_client(client, segments, model_name, temperature, response_format):
    """用给定 OpenAI 兼容 client 执行润色+翻译。"""
    cfg = load_prompt('listening_polish_translate')
    segments_json = json.dumps(segments, ensure_ascii=False)
    user_prompt = cfg['user_prompt'].format(segments_json=segments_json)

    try:
        kwargs = {
            'model': model_name,
            'messages': [
                {'role': 'system', 'content': cfg['system_prompt']},
                {'role': 'user', 'content': user_prompt}
            ],
            'temperature': temperature,
        }
        if response_format:
            kwargs['response_format'] = {'type': response_format}

        response = client.chat.completions.create(**kwargs)
        content = (response.choices[0].message.content or '')
        return _parse_polish_result(content, model_name)
    except Exception as e:
        # JSON 错误已在 _parse_polish_result 处理；这里兜底 API 异常
        if isinstance(e, json.JSONDecodeError):
            return None, f'{model_name} returned invalid JSON: {e}'
        return None, f'{model_name} API error: {e}'


def _polish_and_translate_deerapi(segments):
    """Call LLM via DeerAPI to polish ASR text and add Chinese translation."""
    api_key = os.getenv('DEER_API_KEY')
    if not api_key:
        return None, 'DEER_API_KEY not configured'

    cfg = load_prompt('listening_polish_translate')
    # 经 PROXY_URL 出站，避免 DeerAPI 区限制
    client = OpenAI(
        base_url='https://api.deerapi.com/v1',
        api_key=api_key,
        http_client=get_openai_http_client(),
    )
    # YAML 里的 model 是 Gemini 原生模型名，OpenAI 兼容口用不了，回切时请指定 LISTENING_LLM_MODEL
    model_name = os.getenv('LISTENING_LLM_MODEL') or 'gemini-2.5-flash'
    return _polish_and_translate_with_client(
        client, segments, model_name, cfg['temperature'], cfg.get('response_format'),
    )


def _polish_and_translate_wildapi(segments):
    """Call Gemini via WildAPI (国内可直连) to polish ASR text and translate.

    走 Gemini 原生 generateContent 而非 OpenAI 兼容接口：gemini-3.8-flash 在
    WildAPI 上不支持 /v1/chat/completions（同 core.call_gemini_llm 的注释）。
    """
    if not os.getenv('WILDAPI_API_KEY'):
        return None, 'WILDAPI_API_KEY not configured'

    cfg = load_prompt('listening_polish_translate')
    model_name = os.getenv('LISTENING_LLM_MODEL') or cfg['model']
    segments_json = json.dumps(segments, ensure_ascii=False)
    try:
        content = call_gemini_llm({**cfg, 'model': model_name}, [
            {'role': 'system', 'content': cfg['system_prompt']},
            {'role': 'user', 'content': cfg['user_prompt'].format(segments_json=segments_json)},
        ])
    except Exception as e:
        return None, f'{model_name} API error: {e}'
    return _parse_polish_result(content, model_name)


def _polish_one_batch(segments):
    """按 LISTENING_LLM_PROVIDER 调度单批润色翻译（默认 wildapi，可回切 deerapi）。"""
    provider = (os.getenv('LISTENING_LLM_PROVIDER') or 'wildapi').strip().lower()
    if provider == 'deerapi':
        return _polish_and_translate_deerapi(segments)
    if provider != 'wildapi':
        return None, f'Unknown LISTENING_LLM_PROVIDER: {provider}'
    return _polish_and_translate_wildapi(segments)


def _polish_and_translate(segments):
    """分批润色翻译，再按 id 合并。

    WildAPI 前面是 Cloudflare，单次请求跑满约 60 秒就会被掐断（504，或者更难看的
    半截 body 导致 utf-8 解码失败）。一段 6 分半的音频整篇一次出就要 38 秒，10 分钟
    的必炸，所以这里按 batch_size 切开，让每次请求都远离那条红线；批之间并发几路，
    总耗时反而比原来整篇一次出更短。
    """
    if not segments:
        return [], None

    cfg = load_prompt('listening_polish_translate')
    batch_size = max(1, int(cfg.get('batch_size') or 40))
    batches = [segments[i:i + batch_size] for i in range(0, len(segments), batch_size)]
    if len(batches) == 1:
        return _polish_one_batch(batches[0])

    workers = min(len(batches), max(1, int(cfg.get('batch_concurrency') or 3)))
    merged, errors = [], []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result, error in pool.map(_polish_one_batch, batches):
            if error:
                errors.append(error)
            elif result:
                merged.extend(result)

    if errors:
        # 任一批失败就整体失败：缺一段的稿子不如不给，用户点重试即可
        return None, f'{len(errors)}/{len(batches)} 批润色失败: {errors[0]}'

    got = {s.get('id') for s in merged}
    missing = [s['id'] for s in segments if s['id'] not in got]
    if missing:
        return None, f'润色结果缺 {len(missing)} 句（首个缺失 id={missing[0]}）'
    return merged, None


def _download_audio_from_url(url_str, save_path):
    """Download audio from a direct URL. Returns (path, None) or (None, error)."""
    try:
        head = requests.head(url_str, timeout=10, allow_redirects=True)
        cl = head.headers.get('Content-Length')
        if cl and int(cl) > MAX_FILE_SIZE:
            return None, '文件大小超过25MB限制'
    except:
        pass

    try:
        resp = requests.get(url_str, stream=True, timeout=60)
        resp.raise_for_status()
    except requests.exceptions.HTTPError as e:
        # 原始异常里带着整条链接, 太长; 只报状态码
        return None, f'下载失败: HTTP {e.response.status_code if e.response is not None else "错误"}'
    except Exception as e:
        return None, f'下载失败: {e}'

    downloaded = 0
    with open(save_path, 'wb') as f:
        for chunk in resp.iter_content(chunk_size=8192):
            downloaded += len(chunk)
            if downloaded > MAX_FILE_SIZE:
                f.close()
                os.remove(save_path)
                return None, '文件大小超过25MB限制'
            f.write(chunk)

    return save_path, None


def _update_project_status(username, project_id, **fields):
    """Update a project's fields in the user projects list and save. 项目已被删除时返回 False"""
    with _store_lock:
        projects, idx = _find_user_project(username, project_id)
        if idx == -1:
            return False
        projects[idx].update(fields, updated_at=datetime.now().isoformat())
        _save_user_projects(username, projects)
        return True


def _transcribe_async(project_id, audio_path, username, reuse_transcript=False):
    """Run transcription + LLM polish/translate in background thread."""
    try:
        result = _load_saved_transcript(project_id) if reuse_transcript else None
        if result is None:
            # Phase 1: ASR transcription（默认 WildAPI，可 LISTENING_ASR_PROVIDER=groq 回切）
            # 按长静音切段送，避免 Whisper 在看题停顿处崩成重复循环
            result, error = _transcribe(audio_path)
            if not result:
                _update_project_status(username, project_id, status='error',
                                       error=error, error_phase='transcribe')
                return

            with _store_lock:
                # 转录期间项目被删了就别再写回文件, 免得把目录又建出来
                if _find_user_project(username, project_id)[1] == -1:
                    return
                save_json_atomic(_transcript_path(project_id), result)
                # Mark translating and save duration
                _update_project_status(username, project_id, status='translating', duration=result['duration'])

        # Phase 2: LLM polish + translate（默认 WildAPI，可 LISTENING_LLM_PROVIDER=deerapi 回切）
        polished_segments, translate_error = _polish_and_translate(result['segments'])
        if not polished_segments:
            # 转录本身已经成功，别再让前端笼统报成 transcription failed
            _update_project_status(username, project_id, status='error',
                                   error=translate_error or 'Translation failed',
                                   error_phase='polish')
            return

        # Merge polished text/translation into original segments (preserve start/end from Whisper)
        polished_map = {s['id']: s for s in polished_segments}
        for seg in result['segments']:
            polished = polished_map.get(seg['id'])
            if polished:
                seg['text'] = polished.get('text', seg['text'])
                seg['translation'] = polished.get('translation', '')

        with _store_lock:
            if _find_user_project(username, project_id)[1] == -1:
                return
            _save_project_data(project_id, {
                'segments': result['segments'],
                'starred_segments': [],
                'vocab_annotations': [],
                'notes': [],
                'error_tags': {},
            })
            _update_project_status(username, project_id, status='completed', error_phase=None)
        print(f"Listening review done: {project_id}")

    except Exception as e:
        print(f"Listening review failed: {e}")
        _update_project_status(username, project_id, status='error', error=str(e), error_phase='unknown')
    finally:
        with _store_lock:
            # 重试可能已经登记了新线程, 只摘掉自己
            if _active_jobs.get(project_id) is threading.current_thread():
                del _active_jobs[project_id]


# ==================== 九分学长 JSON 导入 ====================

def _download_error_text(error):
    text = (error or '').replace('下载失败: ', '', 1)
    if re.search(r'HTTP (403|404|410)\b', text):
        text += '，可能是链接过期了'
    return text


def _audio_matches(audio_path, transcript):
    """JSON 里的字幕和下载的音频长度对得上才直接用; 查不了时长 (没装 ffprobe) 就当对得上"""
    try:
        duration = probe_duration(audio_path)
    except Exception:
        return True
    if not duration:
        return True
    last_end = transcript['segments'][-1]['end']
    return last_end <= duration + 3 and duration <= last_end + 90


def _jiufen_async(project_id, username):
    """下载 JSON 里的音频 → 字幕直接用 JSON 的逐句字幕 (导入时已存成 transcript.json) → 只做润色翻译"""
    try:
        with _store_lock:
            projects, idx = _find_user_project(username, project_id)
            if idx == -1:
                return
            record = dict(projects[idx])
        audio_path = os.path.join(_project_dir(project_id), record['audio_filename'])
        if not os.path.exists(audio_path):
            partial = audio_path + '.part'
            _, error = _download_audio_from_url(record.get('source_url') or '', partial)
            if error:
                _update_project_status(username, project_id, status='error',
                                       error=_download_error_text(error), error_phase='download')
                return
            os.replace(partial, audio_path)

        transcript = _load_saved_transcript(project_id)
        if transcript and not _audio_matches(audio_path, transcript):
            # 音频和字幕对不上: 字幕作废、改成重新转录; 句子编号不再是 JSON 里的, 题目出处也就不往字幕上标了
            with _store_lock:
                os.remove(_transcript_path(project_id))
                exam = _load_exam(project_id)
                if exam:
                    exam['aligned'] = False
                    save_json_atomic(_exam_path(project_id), exam)
            transcript = None
        if transcript:
            _update_project_status(username, project_id, status='translating', duration=transcript['duration'])
        else:
            _update_project_status(username, project_id, status='processing')
        _transcribe_async(project_id, audio_path, username, reuse_transcript=True)
    except Exception as e:
        print(f"Listening jiufen import failed: {e}")
        _update_project_status(username, project_id, status='error', error=str(e), error_phase='unknown')
    finally:
        with _store_lock:
            if _active_jobs.get(project_id) is threading.current_thread():
                del _active_jobs[project_id]


def _jiufen_source_dir():
    return os.path.join(LISTENING_REVIEW_DIR, '_jiufen_source')


def _save_jiufen_source(raw):
    """导入时粘贴的九分学长 JSON 原样存进 listening_review/_jiufen_source/，返回文件名；存不了不影响导入"""
    if not raw:
        return None
    name = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}.json"
    try:
        os.makedirs(_jiufen_source_dir(), exist_ok=True)
        with open(os.path.join(_jiufen_source_dir(), name), 'w', encoding='utf-8') as f:
            f.write(raw)
    except OSError as e:
        logging.warning('[jiufen import] 原始 JSON 没存下：%s', e)
        return None
    return name


def _prune_previews(username):
    now = time.time()
    for key in [k for k, v in _jiufen_previews.items() if now - v['at'] > PREVIEW_TTL]:
        del _jiufen_previews[key]
    mine = sorted((v['at'], k) for k, v in _jiufen_previews.items() if v['user'] == username)
    for _, key in mine[:max(0, len(mine) - PREVIEWS_PER_USER + 1)]:
        del _jiufen_previews[key]


def _imported_project(projects, part_id):
    """同一个九分学长 Part 导入过的那篇 (导入过几次就取最新的一篇)"""
    if not part_id:
        return None
    found = [p for p in projects if p.get('source_type') == 'jiufen' and p.get('jiufen_part_id') == part_id]
    return max(found, key=lambda p: p.get('created_at', '')) if found else None


def _attempt_record(part):
    return dict(part['attempt'], imported_at=datetime.now().isoformat())


def _score(attempts):
    latest = attempts[-1] if attempts else {}
    return {'correct': latest.get('correct', 0), 'total': latest.get('total', 0)}


def _sort_attempts(attempts):
    attempts.sort(key=lambda a: (a.get('submitted_at') or '', a.get('imported_at') or ''))


def _project_title(part, name):
    name = re.sub(r'\s+', ' ', str(name or '')).strip()
    label = part['label']
    if not name:
        return label
    if name.lower().startswith(label.lower()):
        return name
    return f'{label} · {name}'


def _create_jiufen_project(username, part, title):
    project_id = _generate_project_id()
    os.makedirs(_project_dir(project_id), exist_ok=True)
    attempts = [_attempt_record(part)]
    save_json_atomic(_exam_path(project_id), {
        'source': 'jiufen',
        'part_id': part['part_id'],
        'label': part['label'],
        'aligned': bool(part['segments']),
        'groups': part['groups'],
        'attempts': attempts,
    })
    if part['segments']:
        save_json_atomic(_transcript_path(project_id), {'segments': part['segments'], 'duration': part['duration']})
    from urllib.parse import urlparse, unquote
    ext = os.path.splitext(urlparse(unquote(part['audio_url'])).path)[1].lower()
    now = datetime.now().isoformat()
    return {
        'id': project_id,
        'title': title,
        'username': username,
        'status': 'downloading',
        'created_at': now,
        'updated_at': now,
        'duration': part['duration'],
        'audio_filename': f"original{ext if ext in ALLOWED_EXTENSIONS else '.mp3'}",
        'source_type': 'jiufen',
        'source_url': part['audio_url'],
        'error': None,
        'jiufen_part_id': part['part_id'],
        'score': _score(attempts),
        'attempt_count': 1,
    }


def _merge_jiufen_attempt(record, part):
    """把这次的做题记录并进导入过的那篇: 同一次记录换成新的答案和划线, 新的一次记成第 N 次。
    字幕、笔记、生词、收藏句、听错原因都不动。返回 'replaced' / 'added'"""
    project_id = record['id']
    exam = _load_exam(project_id) or {
        'source': 'jiufen', 'part_id': part['part_id'], 'label': part['label'], 'aligned': False, 'attempts': [],
    }
    attempts = [a for a in exam.get('attempts') or [] if isinstance(a, dict)]
    new = _attempt_record(part)
    same = next((k for k, a in enumerate(attempts) if new['id'] and a.get('id') == new['id']), None)
    if same is None:
        attempts.append(new)
    else:
        attempts[same] = new
    _sort_attempts(attempts)
    exam['attempts'] = attempts
    exam['groups'] = part['groups']
    save_json_atomic(_exam_path(project_id), exam)
    record.update(score=_score(attempts), attempt_count=len(attempts), updated_at=datetime.now().isoformat())
    return 'added' if same is None else 'replaced'


# ==================== Routes ====================

@listening_review_bp.route('/listening_review')
def listening_review_page():
    return send_file('templates/listening.html')


@listening_review_bp.route('/listening_review/notes')
def listening_notes_page():
    return send_file('templates/listening_notes.html')


@listening_review_bp.route('/api/listening_review/upload', methods=['POST'])
def upload_audio():
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    if 'file' not in request.files:
        return jsonify({'error': '没有上传文件'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': '没有选择文件'}), 400

    title = request.form.get('title', '').strip() or os.path.splitext(file.filename)[0]

    file_ext = os.path.splitext(file.filename)[1].lower()
    if file_ext not in ALLOWED_EXTENSIONS:
        return jsonify({'error': f'不支持的音频格式，支持: {", ".join(ALLOWED_EXTENSIONS)}'}), 400

    # Read file to check size
    file_data = file.read()
    if len(file_data) > MAX_FILE_SIZE:
        return jsonify({'error': '文件大小不能超过25MB'}), 400

    project_id = _generate_project_id()
    proj_dir = _project_dir(project_id)
    os.makedirs(proj_dir, exist_ok=True)

    audio_filename = f"original{file_ext}"
    audio_path = os.path.join(proj_dir, audio_filename)
    with open(audio_path, 'wb') as f:
        f.write(file_data)

    project_record = {
        'id': project_id,
        'title': title,
        'username': username,
        'status': 'processing',
        'created_at': datetime.now().isoformat(),
        'updated_at': datetime.now().isoformat(),
        'duration': None,
        'audio_filename': audio_filename,
        'source_type': 'upload',
        'source_url': None,
        'error': None
    }

    with _store_lock:
        projects = _load_user_projects(username)
        projects.append(project_record)
        _save_user_projects(username, projects)
        _start_job(project_id, audio_path, username)

    return jsonify({'success': True, 'project_id': project_id, 'message': '音频上传成功，正在转录中...'})


@listening_review_bp.route('/api/listening_review/url', methods=['POST'])
def download_url_audio():
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    body = request.get_json(silent=True) or {}
    url_str = body.get('url', '').strip()
    title = body.get('title', '').strip()

    if not url_str:
        return jsonify({'error': '请提供音频URL'}), 400

    # Determine extension from URL
    from urllib.parse import urlparse, unquote
    parsed = urlparse(unquote(url_str))
    path_ext = os.path.splitext(parsed.path)[1].lower()
    if path_ext not in ALLOWED_EXTENSIONS:
        path_ext = '.mp3'  # fallback

    if not title:
        title = os.path.splitext(os.path.basename(parsed.path))[0] or 'Untitled'

    project_id = _generate_project_id()
    proj_dir = _project_dir(project_id)
    os.makedirs(proj_dir, exist_ok=True)

    audio_filename = f"original{path_ext}"
    audio_path = os.path.join(proj_dir, audio_filename)

    # Download in the request handler so we can report errors immediately
    _, dl_error = _download_audio_from_url(url_str, audio_path)
    if dl_error:
        shutil.rmtree(proj_dir, ignore_errors=True)
        return jsonify({'error': dl_error}), 400

    project_record = {
        'id': project_id,
        'title': title,
        'username': username,
        'status': 'processing',
        'created_at': datetime.now().isoformat(),
        'updated_at': datetime.now().isoformat(),
        'duration': None,
        'audio_filename': audio_filename,
        'source_type': 'url',
        'source_url': url_str,
        'error': None
    }

    with _store_lock:
        projects = _load_user_projects(username)
        projects.append(project_record)
        _save_user_projects(username, projects)
        _start_job(project_id, audio_path, username)

    return jsonify({'success': True, 'project_id': project_id, 'message': '音频下载成功，正在转录中...'})


@listening_review_bp.route('/api/listening_review/jiufen/preview', methods=['POST'])
def jiufen_preview():
    """预解析九分学长 JSON: 请求体就是整段 JSON 原文 (几 MB 也直接发, 不再包一层)"""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    raw = request.get_data(as_text=True)
    if request.is_json:
        raw = (request.get_json(silent=True) or {}).get('raw') or ''
    if not raw.strip():
        return jsonify({'error': '没有内容：把九分学长的 JSON 粘贴进来，或者选一个 .json 文件'}), 400
    try:
        parsed = jiufen_listening.parse(raw)
    except JiufenFormatError as e:
        return jsonify({'error': str(e), 'format_error': True}), 400

    key = uuid.uuid4().hex
    with _store_lock:
        _prune_previews(username)
        _jiufen_previews[key] = {'user': username, 'at': time.time(), 'parsed': parsed, 'raw': raw}
        projects = _load_user_projects(username)

    parts = []
    for k, part in enumerate(parsed['parts']):
        summary = dict(jiufen_listening.summarize(part), index=k)
        existing = _imported_project(projects, part['part_id'])
        if existing:
            exam = _load_exam(existing['id']) or {}
            attempts = exam.get('attempts') or []
            summary['existing'] = {
                'id': existing['id'],
                'title': existing.get('title'),
                'created_at': existing.get('created_at'),
                'status': existing.get('status'),
                'attempt_count': len(attempts),
                'previous': _score(attempts) if attempts else existing.get('score'),
                'same_attempt': bool(part['attempt']['id']) and any(a.get('id') == part['attempt']['id'] for a in attempts),
            }
        parts.append(summary)
    return jsonify({
        'success': True,
        'key': key,
        'kind': parsed['kind'],
        'submitted_at': parsed['submitted_at'],
        'elapsed_seconds': parsed['elapsed_seconds'],
        'parts': parts,
    })


@listening_review_bp.route('/api/listening_review/jiufen/import', methods=['POST'])
def jiufen_import_parts():
    """按预解析的结果导入: 新的 Part 各建一篇 (后台下载音频、翻译), 导入过的 Part 把这次的做题记录并进原来那篇"""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    body = request.get_json(silent=True) or {}
    choices = [c for c in body.get('parts') or [] if isinstance(c, dict)]
    with _store_lock:
        entry = _jiufen_previews.get(body.get('key') or '')
        if not entry or entry['user'] != username:
            return jsonify({'error': '预解析已经过期了（服务器可能重启过），请重新粘贴或选文件', 'expired': True}), 410
        parts = entry['parsed']['parts']
        projects = _load_user_projects(username)
        created, updated, skipped = [], [], []
        for choice in choices:
            try:
                part = parts[int(choice.get('index'))]
            except (TypeError, ValueError, IndexError):
                continue
            existing = _imported_project(projects, part['part_id']) if choice.get('mode') == 'update' else None
            if existing:
                how = _merge_jiufen_attempt(existing, part)
                updated.append({'id': existing['id'], 'label': part['label'], 'how': how,
                                'attempt_count': existing['attempt_count']})
            elif not part['audio_url']:
                skipped.append(part['label'])
            else:
                record = _create_jiufen_project(username, part, _project_title(part, choice.get('title')))
                projects.append(record)
                created.append({'id': record['id'], 'label': part['label']})
        if not created and not updated:
            return jsonify({'error': '没有可以导入的 Part' + (f'（{"、".join(skipped)} 的 JSON 里没有音频链接）' if skipped else '')}), 400
        # 粘贴的原文原样留一份：以后九分学长的 JSON 变了样（比如开始带题目译文）可以回头查
        source = _save_jiufen_source(entry.get("raw"))
        if source:
            touched = {item['id'] for item in created + updated}
            for p in projects:
                if p['id'] in touched:
                    p['source_json'] = source
        _save_user_projects(username, projects)
        for item in created:
            _start_thread(item['id'], _jiufen_async, (item['id'], username))
        _jiufen_previews.pop(body.get('key'), None)

    return jsonify({'success': True, 'created': created, 'updated': updated, 'skipped': skipped})


@listening_review_bp.route('/api/listening_review/list', methods=['GET'])
def list_projects():
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects = _recover_interrupted_projects(username)
    projects.sort(key=lambda x: x.get('created_at', ''), reverse=True)

    for p in projects:
        data = _load_project_data(p['id'])
        p['vocab_count'] = len(data.get('vocab_annotations', [])) if data else 0
        p['note_count'] = len(data.get('notes', [])) if data else 0

    return jsonify({'success': True, 'projects': projects})


def _question_vocab_entry(v, exam, data):
    """听力笔记本里的一条题目生词：sentence 是那段题目文字（原题版式取那一行），offset 对着这段文字；
    qnum 是跳过去用的题号，where 是「第 27 题 · 选项 B」；start/end 是那道题出处的时间，没有就是 None"""
    qk, word = v['qk'], v.get('word', '')
    qnum, where = _question_where(exam, qk)
    body, is_layout = _question_blocks(exam).get(qk, ('', False))
    sentence, s_off, e_off = body, v.get('start_offset', 0), v.get('end_offset', 0)
    if is_layout:
        m = re.match(r'^g(\d+)\.layout$', qk)
        groups = exam.get('groups') or []
        lay = _LayoutText(groups[int(m.group(1))].get('content_html') if m and int(m.group(1)) < len(groups) else '')
        at = lay.text.find(word, max(0, (s_off or 0) - 40))
        sentence = lay.lines_around(at if at >= 0 else max(0, lay.text.find(word)), spread=0) or word
        s_off = max(0, sentence.find(word))
        e_off = s_off + len(word)
    start = end = None
    q = next((q for g in exam.get('groups') or [] for q in g.get('questions') or []
              if isinstance(q, dict) and str(q.get('num')) == str(qnum)), None)
    ev = q.get('evidence') if q else None
    if ev and exam.get('aligned') is not False:
        segs = [s for s in data.get('segments') or [] if ev[0] <= s.get('id', -1) <= ev[1]]
        if segs:
            start, end = min(s['start'] for s in segs), max(s['end'] for s in segs)
    return {
        'kind': 'vocab', 'id': v['id'], 'segment_id': None, 'qk': qk, 'qnum': qnum, 'where': where,
        'sentence': sentence, 'start': start, 'end': end,
        'quote': word, 'body': v.get('meaning', ''),
        'start_offset': s_off, 'end_offset': e_off, 'created_at': '',
    }


@listening_review_bp.route('/api/listening_review/all_notes', methods=['GET'])
def all_notes():
    """Aggregate every note + vocab annotation across all of a user's projects,
    each carrying its original sentence for context-first review."""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects = _load_user_projects(username)
    projects.sort(key=lambda x: x.get('created_at', ''), reverse=True)

    articles = []
    total_notes = 0
    total_vocab = 0

    for p in projects:
        data = _load_project_data(p['id'])
        if not data:
            continue
        seg_map = {s['id']: s for s in data.get('segments', [])}

        entries = []
        for n in data.get('notes', []):
            seg = seg_map.get(n['segment_id'], {})
            entries.append({
                'kind': 'note', 'id': n['id'],
                'segment_id': n['segment_id'], 'sentence': seg.get('text', ''),
                'start': seg.get('start', 0), 'end': seg.get('end', 0),
                'quote': n['quote'], 'body': n['note'],
                'start_offset': n['start_offset'], 'end_offset': n['end_offset'],
                'created_at': n.get('created_at', '')
            })
        exam = None
        for v in data.get('vocab_annotations', []):
            if v.get('qk'):
                # 题目上的生词：句子是那段题目文字，时间是那道题出处的时间（没有出处就排在最后、不能播）
                if exam is None:
                    exam = _load_exam(p['id']) or {}
                entries.append(_question_vocab_entry(v, exam, data))
                continue
            seg = seg_map.get(v.get('segment_id'), {})
            entries.append({
                'kind': 'vocab', 'id': v['id'],
                'segment_id': v.get('segment_id'), 'sentence': seg.get('text', ''),
                'start': seg.get('start', 0), 'end': seg.get('end', 0),
                'quote': v['word'], 'body': v['meaning'],
                'start_offset': v['start_offset'], 'end_offset': v['end_offset'],
                'created_at': ''
            })

        if not entries:
            continue

        entries.sort(key=lambda e: (e['start'] if e['start'] is not None else float('inf'), e['start_offset'] or 0))
        note_n = sum(1 for e in entries if e['kind'] == 'note')
        vocab_n = len(entries) - note_n
        total_notes += note_n
        total_vocab += vocab_n

        articles.append({
            'project_id': p['id'],
            'title': p.get('title', 'Untitled'),
            'created_at': p.get('created_at', ''),
            'audio_filename': p.get('audio_filename'),
            'note_count': note_n,
            'vocab_count': vocab_n,
            'entries': entries
        })

    return jsonify({
        'success': True,
        'articles': articles,
        'total_notes': total_notes,
        'total_vocab': total_vocab,
        'article_count': len(articles)
    })


@listening_review_bp.route('/api/listening_review/project/<project_id>', methods=['GET'])
@_serialized
def get_project(project_id):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    project = projects[idx]
    data = _load_project_data(project_id)
    if data is not None:
        data = _persist_migrated_error_tags(project_id, data)
    exam = _load_exam(project_id)
    if exam:
        # 地图题、多选题按现在的规则再认一遍，以前导入的篇也一样显示
        exam['groups'] = listening_grade.normalize_groups(exam.get('groups'))

    return jsonify({
        'success': True,
        'project': project,
        'data': data,  # may be None if still processing
        'exam': exam,  # 九分学长导入的篇才有: 题目 + 每次做题记录
    })


@listening_review_bp.route('/api/listening_review/project/<project_id>/attempts', methods=['POST'])
@_serialized
def submit_attempt(project_id):
    """「重做」交卷: 按题目里的答案判分, 存成新的一次做题记录 (source: self), 和导入的记录放在一起"""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404
    exam = _load_exam(project_id)
    if not exam or not exam.get('groups'):
        return jsonify({'error': '这一篇没有题目，不能交卷'}), 400

    body = request.get_json(silent=True) or {}
    submitted = body.get('answers')
    if not isinstance(submitted, dict):
        return jsonify({'error': '没收到答案'}), 400
    try:
        elapsed = max(0, min(int(body.get('elapsed_seconds') or 0), 6 * 3600))
    except (TypeError, ValueError):
        elapsed = 0

    result = listening_grade.grade(exam['groups'], submitted)
    attempt = {
        'id': f'self-{uuid.uuid4().hex[:12]}',
        'source': 'self',
        'submitted_at': datetime.now().isoformat(timespec='seconds'),
        'elapsed_seconds': elapsed or None,
        'correct': result['correct'],
        'total': result['total'],
        'answers': result['answers'],
        'marks': [],
    }
    attempts = [a for a in exam.get('attempts') or [] if isinstance(a, dict)]
    attempts.append(attempt)
    _sort_attempts(attempts)
    exam['attempts'] = attempts
    save_json_atomic(_exam_path(project_id), exam)

    record = projects[idx]
    record.update(score=_score(attempts), attempt_count=len(attempts), updated_at=datetime.now().isoformat())
    _save_user_projects(username, projects)
    return jsonify({
        'success': True,
        'attempt': attempt,
        'attempts': attempts,
        'index': attempts.index(attempt),
        'score': record['score'],
        'attempt_count': record['attempt_count'],
    })


@listening_review_bp.route('/api/listening_review/project/<project_id>/attempts/<attempt_id>', methods=['DELETE'])
@_serialized
def delete_attempt(project_id, attempt_id):
    """删掉一次本站做的记录; 九分学长导入的不能删 (再导入同一个 Part 还会回来)"""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404
    exam = _load_exam(project_id)
    attempts = [a for a in (exam or {}).get('attempts') or [] if isinstance(a, dict)]
    target = next((a for a in attempts if a.get('id') == attempt_id), None)
    if not target:
        return jsonify({'error': '这次记录不存在'}), 404
    if target.get('source') != 'self':
        return jsonify({'error': '九分学长导入的记录不能在这里删'}), 400

    attempts.remove(target)
    exam['attempts'] = attempts
    save_json_atomic(_exam_path(project_id), exam)
    record = projects[idx]
    record.update(score=_score(attempts), attempt_count=len(attempts), updated_at=datetime.now().isoformat())
    _save_user_projects(username, projects)
    return jsonify({'success': True, 'attempts': attempts, 'score': record['score'],
                    'attempt_count': record['attempt_count']})


@listening_review_bp.route('/api/listening_review/project/<project_id>', methods=['DELETE'])
@_serialized
def delete_project(project_id):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    # Remove project directory
    proj_dir = _project_dir(project_id)
    if os.path.exists(proj_dir):
        shutil.rmtree(proj_dir)

    projects.pop(idx)
    _save_user_projects(username, projects)

    return jsonify({'success': True, 'message': '项目已删除'})


@listening_review_bp.route('/api/listening_review/project/<project_id>/retry', methods=['POST'])
@_serialized
def retry_transcription(project_id):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    # 被重启打断、还卡在转录中的项目先改成失败, 才能重试
    _recover_interrupted_projects(username)
    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    project = projects[idx]
    if project['status'] != 'error':
        return jsonify({'error': '只能重试失败的项目'}), 400

    audio_path = os.path.join(_project_dir(project_id), project['audio_filename'])
    if project.get('source_type') == 'jiufen' and not os.path.exists(audio_path):
        # 九分学长导入的篇音频还没下好: 重新下载, 下好后接着用 JSON 里的字幕翻译
        projects[idx].update(status='downloading', error=None, updated_at=datetime.now().isoformat())
        _save_user_projects(username, projects)
        _start_thread(project_id, _jiufen_async, (project_id, username))
        return jsonify({'success': True, 'phase': 'download', 'message': '重新下载已开始'})
    if not os.path.exists(audio_path):
        return jsonify({'error': '原始音频文件不存在'}), 404

    # 字幕已经存过就只重做润色翻译, 不再花钱重新转录
    reuse = _load_saved_transcript(project_id) is not None
    projects[idx]['status'] = 'translating' if reuse else 'processing'
    projects[idx]['error'] = None
    projects[idx]['updated_at'] = datetime.now().isoformat()
    _save_user_projects(username, projects)
    _start_job(project_id, audio_path, username, reuse_transcript=reuse)

    return jsonify({
        'success': True,
        'phase': 'polish' if reuse else 'transcribe',
        'message': '重新翻译已开始' if reuse else '重新转录已开始',
    })


@listening_review_bp.route('/api/listening_review/project/<project_id>/mastered', methods=['PUT'])
@_serialized
def toggle_mastered(project_id):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    projects[idx]['mastered'] = not projects[idx].get('mastered', False)
    projects[idx]['updated_at'] = datetime.now().isoformat()
    _save_user_projects(username, projects)

    return jsonify({'success': True, 'mastered': projects[idx]['mastered']})


@listening_review_bp.route('/api/listening_review/project/<project_id>/checkin', methods=['POST'])
@_serialized
def checkin_project(project_id):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    now = datetime.now().isoformat()
    projects[idx]['checkin_count'] = projects[idx].get('checkin_count', 0) + 1
    # 记下每次打卡的时间，首页才算得出「本周打卡几次」；只留最近 200 次
    projects[idx]['checkins'] = (projects[idx].get('checkins') or [])[-199:] + [now]
    projects[idx]['updated_at'] = now
    _save_user_projects(username, projects)

    return jsonify({'success': True, 'checkin_count': projects[idx]['checkin_count']})


@listening_review_bp.route('/api/listening_review/project/<project_id>/star', methods=['PUT'])
@_serialized
def toggle_star(project_id):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    body = request.get_json(silent=True) or {}
    segment_id = body.get('segment_id')
    if segment_id is None:
        return jsonify({'error': '缺少 segment_id'}), 400

    data = _load_project_data(project_id)
    if not data:
        return jsonify({'error': '项目数据不存在'}), 404

    starred = data.get('starred_segments', [])
    if segment_id in starred:
        starred.remove(segment_id)
    else:
        starred.append(segment_id)
    data['starred_segments'] = starred
    _save_project_data(project_id, data)

    return jsonify({'success': True, 'starred_segments': starred})


@listening_review_bp.route('/api/listening_review/project/<project_id>/error_tag', methods=['PUT'])
@_serialized
def toggle_error_tag(project_id):
    """
    切换某句的一个错误分类
    取消收藏不删分类, 再次收藏仍能看到
    """
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    body = request.get_json(silent=True) or {}
    segment_id = body.get('segment_id')
    tag = _canonical_error_tag(body.get('tag'))
    if segment_id is None or not body.get('tag'):
        return jsonify({'error': '缺少 segment_id 或 tag'}), 400
    if not tag:
        return jsonify({'error': '无效的错误分类'}), 400

    data = _load_project_data(project_id)
    if not data:
        return jsonify({'error': '项目数据不存在'}), 404
    if not _segment_exists(data, segment_id):
        return jsonify({'error': '句子不存在'}), 404

    error_tags = _normalize_error_tags(data.get('error_tags', {}))
    key = str(segment_id)
    current = set(error_tags.get(key, []))
    if tag in current:
        current.remove(tag)
    else:
        current.add(tag)
    ordered = [item for item in ERROR_TAG_KEYS if item in current]
    if ordered:
        error_tags[key] = ordered
    else:
        error_tags.pop(key, None)

    data['error_tags'] = error_tags
    _save_project_data(project_id, data)

    return jsonify({
        'success': True,
        'error_tags': error_tags,
        'segment_id': segment_id,
        'tags': ordered,
    })


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _vocab_anchor(body):
    """生词挂在哪：字幕的一句（segment_id）或题目里的一段文字（qk，见 _question_blocks）。返回 (segment_id, qk) 或 None"""
    qk = body.get('qk')
    if qk is not None:
        return (None, qk) if isinstance(qk, str) and qk else None
    seg = body.get('segment_id')
    return (seg, None) if seg is not None else None


def _same_vocab(a, segment_id, qk, start, end):
    if qk is not None:
        return a.get('qk') == qk and a.get('start_offset') == start and a.get('end_offset') == end
    return (not a.get('qk') and str(a.get('segment_id')) == str(segment_id)
            and a.get('start_offset') == start and a.get('end_offset') == end)


def _new_vocab(segment_id, qk, word, meaning, start, end):
    ann = {'id': f"v_{str(uuid.uuid4())[:6]}", 'segment_id': segment_id, 'word': word, 'meaning': meaning,
           'start_offset': start, 'end_offset': end}
    if qk is not None:
        ann['qk'] = qk   # 题目上的生词：segment_id 是 None
    return ann


@listening_review_bp.route('/api/listening_review/project/<project_id>/vocab', methods=['PUT'])
@_serialized
def add_vocab(project_id):
    """加一个生词（字幕里的给 segment_id，题目里的给 qk），或者带 id 改已有生词的释义"""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    body = request.get_json(silent=True) or {}
    word = str(body.get('word') or '').strip()
    meaning = str(body.get('meaning') or '').strip()
    if not meaning:
        return jsonify({'error': '缺少必要参数'}), 400

    data = _load_project_data(project_id)
    if not data:
        return jsonify({'error': '项目数据不存在'}), 404
    annotations = data.get('vocab_annotations', [])

    existing_id = body.get('id')
    if existing_id:
        ann = next((a for a in annotations if a['id'] == existing_id), None)
        if not ann:
            return jsonify({'error': '这个生词已经删掉了'}), 404
        ann['meaning'] = meaning
    else:
        anchor = _vocab_anchor(body)
        start, end = _int_or_none(body.get('start_offset')), _int_or_none(body.get('end_offset'))
        if anchor is None or not word or start is None or end is None:
            return jsonify({'error': '缺少必要参数'}), 400
        segment_id, qk = anchor
        if qk is not None and not _question_range_ok(_load_exam(project_id), qk, start, end, word):
            return jsonify({'error': '选择范围无效'}), 400
        annotations.append(_new_vocab(segment_id, qk, word, meaning, start, end))

    data['vocab_annotations'] = annotations
    _save_project_data(project_id, data)

    return jsonify({'success': True, 'data': data})


@listening_review_bp.route('/api/listening_review/project/<project_id>/vocab/ai', methods=['POST'])
def ai_vocab(project_id):
    """三击查词 / 工具条「AI 释义」：拿选中的词和它所在的句子问模型（prompts/listening_lookup.yaml），
    写好直接存成本篇生词，回 {meaning, annotation, data}。同一处已经有生词了就不再查，直接回那条。
    等模型的时候不拿锁，别的请求照常走。"""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    body = request.get_json(silent=True) or {}
    word = str(body.get('word') or '').strip()
    anchor = _vocab_anchor(body)
    start, end = _int_or_none(body.get('start_offset')), _int_or_none(body.get('end_offset'))
    if anchor is None or not word or start is None or end is None:
        return jsonify({'error': '缺少必要参数'}), 400
    if len(word) > LOOKUP_WORD_CHARS or not re.search(r'[A-Za-z]', word):
        return jsonify({'error': 'AI 释义只查英文单词和短语'}), 400
    segment_id, qk = anchor

    with _store_lock:
        projects, idx = _find_user_project(username, project_id)
        if idx == -1:
            return jsonify({'error': '项目不存在'}), 404
        data = _load_project_data(project_id)
        if not data:
            return jsonify({'error': '项目数据不存在'}), 404
        same = next((a for a in data.get('vocab_annotations', []) if _same_vocab(a, segment_id, qk, start, end)), None)
        if same:
            return jsonify({'success': True, 'meaning': same['meaning'], 'annotation': same, 'data': data, 'existing': True})
        context = _vocab_context(data, _load_exam(project_id) if qk is not None else None, segment_id, qk, start, end, word)
    if context is None:
        return jsonify({'error': '选择范围无效'}), 400
    if len(context) > LOOKUP_CONTEXT_CHARS:
        at = max(0, context.find(word))
        lo = max(0, at - LOOKUP_CONTEXT_CHARS // 2)
        context = context[lo:lo + LOOKUP_CONTEXT_CHARS]

    cfg = load_prompt('listening_lookup')
    try:
        reply = call_llm(cfg, [
            {'role': 'system', 'content': cfg['system_prompt']},
            {'role': 'user', 'content': cfg['user_prompt'].format(word=word, context=context)},
        ])
        meaning = parse_llm_json(reply).get('meaning')
    except Exception as e:
        logging.warning('[listening_lookup] %r: %s', word, e)
        return jsonify({'error': 'AI 释义暂时取不到'}), 502
    meaning = ' '.join(str(meaning or '').split())[:LOOKUP_MEANING_CHARS]
    if not meaning:
        return jsonify({'error': 'AI 没给出释义'}), 502

    with _store_lock:
        data = _load_project_data(project_id)
        if not data:
            return jsonify({'error': '项目数据不存在'}), 404
        annotations = data.setdefault('vocab_annotations', [])
        ann = next((a for a in annotations if _same_vocab(a, segment_id, qk, start, end)), None)
        if ann is None:   # 等模型的时候没有别的请求存过同一处
            ann = _new_vocab(segment_id, qk, word, meaning, start, end)
            annotations.append(ann)
            _save_project_data(project_id, data)
    return jsonify({'success': True, 'meaning': ann['meaning'], 'annotation': ann, 'data': data})


@listening_review_bp.route('/api/listening_review/project/<project_id>/question_zh', methods=['POST'])
def question_zh(project_id):
    """题目译文：页面把还没有译文的题目文字发过来 {texts: [...]}，这里核对确实是这篇的题目（不白给别的文字翻译），
    没翻过的交给模型（prompts/listening_question_translate.yaml），存进 exam.json 的 question_zh {英文: 中文}，
    回 {zh: {英文: 中文}}（只回问到的）。以前导入的篇、新导入的篇都走这里，重新导入同一个 Part 不会冲掉译文。"""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401
    body = request.get_json(silent=True) or {}
    raw = body.get('texts')
    if not isinstance(raw, list):
        return jsonify({'error': '缺少必要参数'}), 400
    asked = []
    for t in raw[:QZH_MAX_ITEMS]:
        key = _qzh_key(t) if isinstance(t, str) else ''
        if key and len(key) <= QZH_MAX_CHARS and re.search(r'[A-Za-z]{2,}', key) and key not in asked:
            asked.append(key)

    with _store_lock:
        projects, idx = _find_user_project(username, project_id)
        if idx == -1:
            return jsonify({'error': '项目不存在'}), 404
        exam = _load_exam(project_id)
        if not exam:
            return jsonify({'error': '这篇没有题目'}), 404
        known = exam.get('question_zh') if isinstance(exam.get('question_zh'), dict) else {}
        texts, layouts = _question_texts(exam)
    allowed = [t for t in asked if _qzh_allowed(t, texts, layouts)]
    missing = [t for t in allowed if not known.get(t)]
    if missing:
        try:
            got = _translate_questions(missing)
        except Exception as e:
            logging.warning('[listening_question_translate] %s: %s', project_id, e)
            return jsonify({'error': '题目译文没生成出来'}), 502
        if got:
            with _store_lock:
                exam = _load_exam(project_id)
                if exam:
                    stored = exam.get('question_zh') if isinstance(exam.get('question_zh'), dict) else {}
                    for k, v in got.items():
                        stored.setdefault(k, v)
                    exam['question_zh'] = stored
                    save_json_atomic(_exam_path(project_id), exam)
                    known = stored
    return jsonify({'success': True, 'zh': {t: known[t] for t in allowed if known.get(t)},
                    'missing': [t for t in allowed if not known.get(t)]})


@listening_review_bp.route('/api/listening_review/project/<project_id>/vocab/<word_id>', methods=['DELETE'])
@_serialized
def delete_vocab(project_id, word_id):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    data = _load_project_data(project_id)
    if not data:
        return jsonify({'error': '项目数据不存在'}), 404

    annotations = data.get('vocab_annotations', [])
    data['vocab_annotations'] = [a for a in annotations if a['id'] != word_id]
    _save_project_data(project_id, data)

    return jsonify({'success': True, 'data': data})


@listening_review_bp.route('/api/listening_review/project/<project_id>/note', methods=['PUT'])
@_serialized
def add_note(project_id):
    """Add a new note (on a word or sentence) or update an existing note's body."""
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    body = request.get_json(silent=True) or {}
    note_text = (body.get('note') or '').strip()
    existing_id = body.get('id')

    data = _load_project_data(project_id)
    if not data:
        return jsonify({'error': '项目数据不存在'}), 404

    notes = data.get('notes', [])

    if existing_id:
        # Update an existing note's body
        if not note_text:
            return jsonify({'error': '笔记内容不能为空'}), 400
        found = False
        for n in notes:
            if n['id'] == existing_id:
                n['note'] = note_text
                n['updated_at'] = datetime.now().isoformat()
                found = True
                break
        if not found:
            return jsonify({'error': '笔记不存在'}), 404
    else:
        # Create a new note anchored to a span within a segment
        segment_id = body.get('segment_id')
        quote = (body.get('quote') or '').strip()
        start_offset = body.get('start_offset')
        end_offset = body.get('end_offset')
        if segment_id is None or not quote or not note_text or start_offset is None or end_offset is None:
            return jsonify({'error': '缺少必要参数'}), 400
        notes.append({
            'id': f"n_{str(uuid.uuid4())[:6]}",
            'segment_id': segment_id,
            'quote': quote,
            'note': note_text,
            'start_offset': start_offset,
            'end_offset': end_offset,
            'created_at': datetime.now().isoformat()
        })

    data['notes'] = notes
    _save_project_data(project_id, data)

    return jsonify({'success': True, 'data': data})


@listening_review_bp.route('/api/listening_review/project/<project_id>/note/<note_id>', methods=['DELETE'])
@_serialized
def delete_note(project_id, note_id):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未登录或token无效'}), 401

    projects, idx = _find_user_project(username, project_id)
    if idx == -1:
        return jsonify({'error': '项目不存在'}), 404

    data = _load_project_data(project_id)
    if not data:
        return jsonify({'error': '项目数据不存在'}), 404

    notes = data.get('notes', [])
    data['notes'] = [n for n in notes if n['id'] != note_id]
    _save_project_data(project_id, data)

    return jsonify({'success': True, 'data': data})


@listening_review_bp.route('/api/listening_review/audio/<project_id>/<filename>')
def serve_audio(project_id, filename):
    username = _get_auth_username()
    if not username:
        return jsonify({'error': '未授权'}), 401

    if not is_safe_path_segment(project_id) or not is_safe_path_segment(filename):
        return jsonify({'error': '无效的路径'}), 400

    # 只给项目主人放出这个项目的音频; 同目录下的 data.json 等文件不对外
    projects, idx = _find_user_project(username, project_id)
    if idx == -1 or filename != projects[idx].get('audio_filename'):
        return jsonify({'error': '文件不存在'}), 404

    proj_dir = _project_dir(project_id)
    file_path = os.path.join(proj_dir, filename)

    if not os.path.exists(file_path):
        return jsonify({'error': '文件不存在'}), 404

    return send_file(file_path)
