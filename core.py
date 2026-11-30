"""
公共依赖模块 - 全局常量、目录初始化、认证函数、TTS 基础函数、词汇音频工具函数
"""

import os
import re
import json
import secrets
import hashlib
import shutil
import logging
import threading
import time
import requests
import yaml
from datetime import datetime
from functools import wraps
from flask import request, jsonify
from dotenv import load_dotenv

from utils.json_store import save_json_atomic

load_dotenv()

# ==================== 全局常量 ====================

MOTHER_DIR = 'audio_files'
COMBINED_DIR = 'combined_audio'
TOKEN_FILE = 'tokens.json'
USERS_FILE = 'users.json'
READING_DIR = 'reading_exam'
INTENSIVE_DIR = 'intensive_articles'
INTENSIVE_IMAGES_DIR = 'intensive_articles/images'
VOCAB_AUDIO_DIR = 'vocab_audio'
VOCABULARY_BOOK_DIR = 'vocabulary_book'
VOCABULARY_CATEGORIES_DIR = 'vocabulary_book/categories'
VOCABULARY_AUDIO_DIR = 'vocabulary_book/audio'
VOCABULARY_TASKS_DIR = 'vocabulary_book/tasks'
VOCABULARY_CHALLENGE_DIR = 'vocabulary_book/challenges'
MESSAGE_BOARD_DIR = 'message_board'
MESSAGE_IMAGES_DIR = 'message_board/images'
CHALLENGES_DIR = 'challenges'
STUDY_TECHNIQUES_DIR = 'study_techniques'
STUDY_TECHNIQUES_DATA_DIR = 'study_techniques/data'
STUDY_TECHNIQUES_AUDIO_DIR = 'study_techniques/audio'
AUDIO_TRANSCRIPTION_DIR = 'audio_transcriptions'
USER_DATA_DIR = os.path.join(os.path.dirname(__file__), 'user_data')
WRITING_CORRECTION_DIR = 'writing_correction'
WRITING_DATA_DIR = 'writing_correction/data'
WRITING_MD_FILE = 'writing_correction/resource/九分学长雅思写作论证块.md'
WRITING_SMALL_MD_FILE = 'writing_correction/resource/小作文仿写.md'
WRITING_TEMPLATE_FILE = 'writing_correction/resource/写作模板.json'
WRITING_IMAGES_DIR = 'writing_correction/images'
WRITING_CHAT_DIR = 'writing_correction/data/chat_history'
LISTENING_REVIEW_DIR = 'listening_review'
LISTENING_DICTATION_DIR = 'listening_dictation'
PROMPTS_DIR = os.path.join(os.path.dirname(__file__), 'prompts')

# 代理配置（用于访问需要翻墙的外部 API，如 Groq / DeerAPI）
PROXY_URL = os.getenv('PROXY_URL', '').strip()


def get_proxies():
    """返回 requests 库可用的代理字典，若未配置 PROXY_URL 则返回 None"""
    if PROXY_URL:
        return {'http': PROXY_URL, 'https': PROXY_URL}
    return None


def get_openai_http_client(timeout=120.0):
    """返回带代理的 httpx.Client，供 OpenAI SDK 使用；未配置代理时返回 None。

    DeerAPI 等服务在国内机房会区限制，必须经 PROXY_URL 出站。
    """
    if not PROXY_URL:
        return None
    import httpx
    return httpx.Client(proxy=PROXY_URL, timeout=timeout)


# ==================== Prompt 管理 ====================

def load_prompt(name):
    """从 prompts/ 目录加载指定的 YAML prompt 配置（每次读取磁盘，支持热加载）"""
    filepath = os.path.join(PROMPTS_DIR, f'{name}.yaml')
    with open(filepath, 'r', encoding='utf-8') as f:
        return yaml.safe_load(f)


# ==================== 出站 LLM（写作 / 听力精听共用） ====================

# Gemini 统一走 WildAPI 中转的原生接口。
# gemini-3.8-flash 不支持 OpenAI 兼容的 /v1/chat/completions
# （WildAPI 直接返回 "does not support this API (call_methods must include chat)"），
# 只能用 /v1beta/models/<model>:generateContent，请求体和鉴权头都不一样。
WILDAPI_DEFAULT_BASE = 'https://api.gptsapi.net/v1'
# deepseek-* 直连 DeepSeek 官方 API（OpenAI 兼容格式），国内机房可直连
DEEPSEEK_DEFAULT_BASE = 'https://api.deepseek.com'
# aihubmix/<模型>[@思考档位] 走 AIHubMix 的 OpenAI 兼容接口，如 aihubmix/gemini-4-hydrogen@low。
# gemini-4-hydrogen 只开放 /v1/chat/completions；思考关不掉（low/medium/high/xhigh，
# 传 thinking_budget 直接 400），temperature 会被忽略，所以这两样都不发。
AIHUBMIX_DEFAULT_BASE = 'https://aihubmix.com/v1'
AIHUBMIX_PREFIX = 'aihubmix/'
# wild/<模型> 走 WildAPI 的 OpenAI 兼容接口（/v1/chat/completions，Bearer 同一个 WILDAPI_API_KEY），
# 给 Claude / GPT 这类不走 Gemini 原生接口的模型用，如 wild/claude-sonnet-5-5。
WILD_PREFIX = 'wild/'
# 中转偶发 ReadTimeout，实测约一成，重试一次基本能救回来
LLM_ATTEMPTS = 2
LLM_RETRY_WAIT = 1
# 流式调用里这么久没收到新内容就算卡住。正常首段 2–3 秒、之后每段不到 1 秒；
# requests 的 timeout 只管两次收到字节的间隔，中转边发心跳边卡住时一分多钟都不会超时
STREAM_STALL_SECONDS = 15


def _provider(model):
    model = model or ''
    if model.startswith(AIHUBMIX_PREFIX):
        return 'aihubmix'
    if model.startswith(WILD_PREFIX):
        return 'wild'
    if model.startswith('deepseek'):
        return 'deepseek'
    return 'gemini'


def _fallback_cfg(cfg, exc):
    """主模型失败后改用的配置；没配 fallback_model 或和主模型相同就返回 None（照常抛错）。"""
    fallback = cfg.get('fallback_model')
    if not fallback or fallback == cfg.get('model'):
        return None
    logging.warning('%s 调用失败，改用 %s：%s', cfg.get('model'), fallback, exc)
    return {**cfg, 'model': fallback, 'fallback_model': None}


def call_llm(cfg, messages):
    """按 cfg.model 选上游：wild/* 走 WildAPI 的 OpenAI 兼容接口，aihubmix/* 走 AIHubMix，
    deepseek-* 走 DeepSeek 官方 API，其余（gemini-*）走 WildAPI 的 Gemini 原生接口。

    cfg.fallback_model：主模型连重试都失败（余额用完 403、key 没配、超时、5xx……）时
    换这个模型再来一遍，免得一个中转出问题就整个批改不能用。
    """
    try:
        return _call_llm_once(cfg, messages)
    except Exception as exc:
        fallback = _fallback_cfg(cfg, exc)
        if fallback is None:
            raise
    return _call_llm_once(fallback, messages)


def _call_llm_once(cfg, messages):
    provider = _provider(cfg.get('model'))
    if provider == 'wild':
        # WildAPI 把 Claude 的非流式回复转成 OpenAI 格式时会把正文弄丢：content 是空串，
        # usage 里却记着两百多个输出 token（2026-11-15 追问提示词上稳定复现）。
        # 流式没这个问题，所以非流式调用也走流式再拼起来；一个字都没有照样算失败、会重试 / 退回后备。
        return ''.join(_stream_llm_once(cfg, messages))
    if provider in _OPENAI_STYLE:
        label, build = _OPENAI_STYLE[provider]
        url, headers, body = build(cfg, messages)
        return _post_llm(label, url, headers, body, cfg.get('timeout', 60), _openai_extract)
    return call_gemini_llm(cfg, messages)


def _post_llm(label, url, headers, body, timeout, extract):
    """发请求并带一次重试；extract(resp_json) 返回 (回复文本, 结束原因)。"""
    last_error = None
    for attempt in range(LLM_ATTEMPTS):
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=timeout)
            resp.raise_for_status()
            text, finish_reason = extract(resp.json())
            if text:
                return text
            last_error = RuntimeError(f'模型未返回内容（finish_reason={finish_reason}）')
        except requests.exceptions.HTTPError as exc:
            # 4xx 是请求本身的问题，重试没有意义；429 除外，等一下往往就过了
            status = exc.response.status_code if exc.response is not None else None
            if status is not None and 400 <= status < 500 and status != 429:
                raise
            last_error = exc
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError,
                UnicodeDecodeError, json.JSONDecodeError) as exc:
            # WildAPI 前面是 Cloudflare，单次请求超过约 60 秒会被拦腰切断：
            # 运气好收到 504，运气差只收到半截 body——截断点落在中文字符中间时
            # 解码就报 'utf-8' codec can't decode ... unexpected end of data，
            # 落在别处则是 JSON 解析失败。这几种都是传输层被掐，值得重试。
            last_error = exc
        if attempt + 1 < LLM_ATTEMPTS:
            logging.warning('%s 调用失败，准备重试：%s', label, last_error)
            time.sleep(LLM_RETRY_WAIT)

    raise last_error


def _chat_messages(messages):
    return [{'role': m['role'], 'content': m['content']}
            for m in messages if m.get('role') in ('system', 'user', 'assistant') and m.get('content')]


def _openai_extract(data):
    choice = (data.get('choices') or [{}])[0]
    return ((choice.get('message') or {}).get('content') or '').strip(), choice.get('finish_reason')


def _deepseek_request(cfg, messages):
    """DeepSeek 官方 API。官方默认开思考，显式关掉才是最快档；
    response_format=json_object 对应它的 JSON 模式（要求提示词里出现 json 字样）。"""
    body = {
        'model': cfg.get('model') or 'deepseek-flash',
        'messages': _chat_messages(messages),
        'temperature': cfg.get('temperature', 0.3),
        'thinking': {'type': 'disabled'},
    }
    if cfg.get('response_format') == 'json_object':
        body['response_format'] = {'type': 'json_object'}
    if cfg.get('max_output_tokens'):
        body['max_tokens'] = cfg['max_output_tokens']
    base = (os.getenv('DEEPSEEK_BASE_URL') or DEEPSEEK_DEFAULT_BASE).rstrip('/')
    headers = {'Authorization': f"Bearer {os.getenv('DEEPSEEK_API_KEY')}", 'Content-Type': 'application/json'}
    return f'{base}/chat/completions', headers, body


def _aihubmix_request(cfg, messages):
    """AIHubMix。思考档位：模型名后面的 @low / @medium …，没写就看 cfg.reasoning_effort，再没有用 low。"""
    name, _, effort = (cfg.get('model') or '')[len(AIHUBMIX_PREFIX):].partition('@')
    body = {
        'model': name,
        'messages': _chat_messages(messages),
        'reasoning_effort': effort or cfg.get('reasoning_effort') or 'low',
    }
    if cfg.get('response_format') == 'json_object':
        body['response_format'] = {'type': 'json_object'}
    if cfg.get('max_output_tokens'):
        body['max_completion_tokens'] = cfg['max_output_tokens']   # 这个上限把思考 token 也算在内
    base = (os.getenv('AIHUBMIX_BASE_URL') or AIHUBMIX_DEFAULT_BASE).rstrip('/')
    headers = {'Authorization': f"Bearer {os.getenv('AIHUBMIX_API_KEY')}", 'Content-Type': 'application/json'}
    return f'{base}/chat/completions', headers, body


def _wild_chat_request(cfg, messages):
    """WildAPI 的 OpenAI 兼容接口。response_format 不发：Claude 走这条路不一定认，
    认不了就是 400、每次都掉到后备模型；批改提示词本身要求输出 JSON，
    _parse_ai_json 也会剥掉代码块围栏（2026-11-15 实测 claude-sonnet-5-5 直接输出合法 JSON）。"""
    body = {
        'model': (cfg.get('model') or '')[len(WILD_PREFIX):],
        'messages': _chat_messages(messages),
        'temperature': cfg.get('temperature', 0.3),
    }
    if cfg.get('max_output_tokens'):
        body['max_tokens'] = cfg['max_output_tokens']
    base = (os.getenv('WILDAPI_BASE_URL') or WILDAPI_DEFAULT_BASE).rstrip('/')
    headers = {'Authorization': f"Bearer {os.getenv('WILDAPI_API_KEY')}", 'Content-Type': 'application/json'}
    return f'{base}/chat/completions', headers, body


# 走 OpenAI 兼容 /chat/completions 的几家：provider → (日志名, 请求构造函数)
_OPENAI_STYLE = {
    'wild': ('WildAPI', _wild_chat_request),
    'aihubmix': ('AIHubMix', _aihubmix_request),
    'deepseek': ('DeepSeek', _deepseek_request),
}


def _gemini_endpoint(model):
    base = (os.getenv('WILDAPI_BASE_URL') or WILDAPI_DEFAULT_BASE).rstrip('/')
    root = base[:-3].rstrip('/') if base.endswith('/v1') else base
    return f'{root}/v1beta/models/{model}:generateContent'


def _gemini_request(cfg, messages):
    model = cfg.get('model') or 'gemini-3.8-flash'
    system = '\n\n'.join(m['content'] for m in messages
                          if m.get('role') == 'system' and m.get('content'))
    contents = [{'role': 'model' if m['role'] == 'assistant' else 'user',
                 'parts': [{'text': m['content']}]}
                for m in messages if m.get('role') in ('user', 'assistant') and m.get('content')]
    generation_config = {
        'temperature': cfg.get('temperature', 0.3),
        'thinkingConfig': {'thinkingBudget': cfg.get('thinking_budget', 0)},
    }
    if cfg.get('response_format') == 'json_object':
        generation_config['responseMimeType'] = 'application/json'
    if cfg.get('max_output_tokens'):
        generation_config['maxOutputTokens'] = cfg['max_output_tokens']
    body = {'contents': contents, 'generationConfig': generation_config}
    if system:
        body['systemInstruction'] = {'parts': [{'text': system}]}
    headers = {'x-goog-api-key': os.getenv('WILDAPI_API_KEY'), 'Content-Type': 'application/json'}
    return _gemini_endpoint(model), headers, body


_FENCE_RE = re.compile(r'```[A-Za-z]*[ \t]*\n?(.*?)```', re.S)


def parse_llm_json(text):
    """从模型回复里取出 JSON。要了 JSON 也不一定只回 JSON：WildAPI 的 Gemini 现在不理 responseMimeType，
    几乎每次都套 ```json 围栏（2026-11-29 实测），偶尔还有 ```JSON、围栏后面跟一句说明、前面一句开场白。
    依次试：第一个围栏里的内容、整段；每段先整段解析，不行就从第一个 { 或 [ 起解析出一个完整的值（后面多出的字不管）。
    都不行抛 ValueError（json.JSONDecodeError 也是 ValueError），消息里带回复开头，方便查日志。"""
    s = (text or '').strip()
    fence = _FENCE_RE.search(s)
    tries = ([fence.group(1).strip()] if fence else []) + [s]
    decoder = json.JSONDecoder()
    for t in tries:
        try:
            return json.loads(t)
        except ValueError:
            pass
        starts = [i for i in (t.find('{'), t.find('[')) if i >= 0]
        if starts:
            try:
                return decoder.raw_decode(t[min(starts):])[0]
            except ValueError:
                pass
    raise ValueError(f'回复不是 JSON（{len(s)} 字）：{s[:120]!r}')


def call_gemini_llm(cfg, messages):
    """调用 WildAPI 中转的 Gemini 模型并返回回复文本。

    messages 沿用 OpenAI 的 [{'role','content'}] 写法，这里转成 Gemini 的
    systemInstruction + contents（assistant 在 Gemini 里叫 model）。

    thinkingBudget 置 0：gemini-3.8-flash 默认每次要额外思考几百个 token，
    关掉后延迟从中位 10 秒降到 6 秒、长尾也收窄，批改质量没有可见差别，
    还省下思考 token 的费用。需要时可用 cfg.thinking_budget 调回来。

    cfg 里另有两个可选项，给听力精听这种长 JSON 输出用：
    response_format=json_object 会开 responseMimeType，省掉模型自己加的代码块围栏；
    max_output_tokens 抬高输出上限，避免整份字幕被截断成半截 JSON。
    """
    def extract(data):
        candidate = (data.get('candidates') or [{}])[0]
        parts = (candidate.get('content') or {}).get('parts') or []
        return ''.join(part.get('text', '') for part in parts).strip(), candidate.get('finishReason')

    url, headers, body = _gemini_request(cfg, messages)
    return _post_llm('Gemini', url, headers, body, cfg.get('timeout', 60), extract)


def stream_llm(cfg, messages):
    """流式版 call_llm：边生成边 yield 回复片段。三家都走 SSE（每行 data: {json}）。

    Gemini 用 :streamGenerateContent?alt=sse，实测 WildAPI 真的是边生成边发（一次批改十几段）。
    一个字都还没收到就失败的，和 call_llm 一样重试一次；已经吐出一部分再断的直接抛出，
    由调用方整条重来——半截内容没法和重试的结果拼起来。
    超过 STREAM_STALL_SECONDS 没有新内容（心跳不算）按 ReadTimeout 处理。
    重试也失败、一个字都没吐出来时，有 cfg.fallback_model 就换它整条再来（同 call_llm）。
    """
    primary = _stream_llm_once(cfg, messages)
    got_text = False
    try:
        for piece in primary:
            got_text = True
            yield piece
        return
    except Exception as exc:
        fallback = None if got_text else _fallback_cfg(cfg, exc)
        if fallback is None:
            raise
    finally:
        primary.close()   # 调用方提前 close() 时把上游连接一并断开
    yield from _stream_llm_once(fallback, messages)


def _stream_llm_once(cfg, messages):
    provider = _provider(cfg.get('model'))
    # 思考模型先闷头想一阵才出第一个字（hydrogen medium 实测最长 28 秒，期间只有心跳），
    # 第一个字之前按 cfg.timeout 等；出字之后照旧 STREAM_STALL_SECONDS 没新内容算卡住
    # cfg.first_token_wait：别的模型在长提示词上第一个字也可能慢，精读讲解这种后台任务宁可多等
    first_wait = max(STREAM_STALL_SECONDS, cfg.get('timeout', 60)) if provider == 'aihubmix' else STREAM_STALL_SECONDS
    first_wait = max(first_wait, cfg.get('first_token_wait') or 0)
    if provider in _OPENAI_STYLE:
        label, build = _OPENAI_STYLE[provider]
        url, headers, body = build(cfg, messages)
        body['stream'] = True

        def pieces(event):
            return ((event.get('choices') or [{}])[0].get('delta') or {}).get('content') or ''
    else:
        label = 'Gemini'
        url, headers, body = _gemini_request(cfg, messages)
        url = url.replace(':generateContent', ':streamGenerateContent') + '?alt=sse'

        def pieces(event):
            parts = ((event.get('candidates') or [{}])[0].get('content') or {}).get('parts') or []
            return ''.join(p.get('text', '') for p in parts if not p.get('thought'))

    last_error = None
    for attempt in range(LLM_ATTEMPTS):
        got_text = False
        try:
            with requests.post(url, headers=headers, json=body, stream=True,
                               timeout=(cfg.get('timeout', 60), first_wait)) as resp:
                resp.raise_for_status()
                last_text_at = time.monotonic()
                # chunk_size=None：收到多少给多少，不等凑满一块，否则会攒着不发
                for line in resp.iter_lines(chunk_size=None):
                    wait = STREAM_STALL_SECONDS if got_text else first_wait
                    if time.monotonic() - last_text_at > wait:
                        raise requests.exceptions.ReadTimeout(f'{wait} 秒没有新内容')
                    if not line.startswith(b'data:'):
                        continue
                    data = line[5:].strip()
                    if data == b'[DONE]':
                        break
                    text = pieces(json.loads(data))
                    if text:
                        got_text = True
                        yield text
                        last_text_at = time.monotonic()
            if got_text:
                return
            last_error = RuntimeError('模型未返回内容')
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status is not None and 400 <= status < 500 and status != 429:
                raise
            last_error = exc
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError,
                UnicodeDecodeError, json.JSONDecodeError) as exc:
            if got_text:
                raise
            last_error = exc
        if attempt + 1 < LLM_ATTEMPTS:
            logging.warning('%s 流式调用失败，准备重试：%s', label, last_error)
            time.sleep(LLM_RETRY_WAIT)

    raise last_error


# ==================== 路径安全 ====================

def is_safe_path_segment(name):
    """校验用户提供的单段路径名：非空、不含路径分隔符、不为 . / ..，防止路径穿越"""
    if not name or not isinstance(name, str):
        return False
    if name in ('.', '..'):
        return False
    return '/' not in name and '\\' not in name and '\x00' not in name


def uploaded_file_size(file_storage):
    """上传文件的真实字节数。

    multipart 里单个文件分段一般不带 Content-Length，file.content_length 几乎总是 0，
    拿它判断大小等于没判断；这里直接量底层流的长度，量完把读写位置放回原处。
    """
    stream = file_storage.stream
    position = stream.tell()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(position)
    return size


# ==================== 目录初始化 ====================

def init_directories():
    """初始化所有必要的目录"""
    os.makedirs(MOTHER_DIR, exist_ok=True)
    os.makedirs(COMBINED_DIR, exist_ok=True)
    os.makedirs(INTENSIVE_DIR, exist_ok=True)
    os.makedirs(INTENSIVE_IMAGES_DIR, exist_ok=True)
    os.makedirs(VOCAB_AUDIO_DIR, exist_ok=True)
    os.makedirs(VOCABULARY_BOOK_DIR, exist_ok=True)
    os.makedirs(VOCABULARY_CATEGORIES_DIR, exist_ok=True)
    os.makedirs(VOCABULARY_TASKS_DIR, exist_ok=True)
    os.makedirs(VOCABULARY_CHALLENGE_DIR, exist_ok=True)
    # 创建分类音频目录
    for category in ['listening', 'speaking', 'reading', 'writing']:
        os.makedirs(os.path.join(VOCABULARY_AUDIO_DIR, category), exist_ok=True)
    os.makedirs(MESSAGE_BOARD_DIR, exist_ok=True)
    os.makedirs(MESSAGE_IMAGES_DIR, exist_ok=True)
    os.makedirs(CHALLENGES_DIR, exist_ok=True)
    os.makedirs(STUDY_TECHNIQUES_DIR, exist_ok=True)
    os.makedirs(STUDY_TECHNIQUES_DATA_DIR, exist_ok=True)
    os.makedirs(STUDY_TECHNIQUES_AUDIO_DIR, exist_ok=True)
    os.makedirs(AUDIO_TRANSCRIPTION_DIR, exist_ok=True)
    os.makedirs(WRITING_DATA_DIR, exist_ok=True)
    os.makedirs(WRITING_IMAGES_DIR, exist_ok=True)
    os.makedirs(WRITING_CHAT_DIR, exist_ok=True)
    os.makedirs(LISTENING_REVIEW_DIR, exist_ok=True)
    os.makedirs(LISTENING_DICTATION_DIR, exist_ok=True)


# ==================== Token 管理 ====================

def load_tokens():
    """加载token数据"""
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_tokens(tokens):
    """保存token数据。先写临时文件再整体替换：别的请求要么读到旧文件、要么读到新文件，
    不会读到写了一半的内容而把所有人都判成未登录。"""
    save_json_atomic(TOKEN_FILE, tokens)

def generate_token():
    """生成新的token"""
    return secrets.token_urlsafe(32)

def is_token_valid(token):
    """检查token是否有效（token永久有效，只需检查是否存在）"""
    tokens = load_tokens()
    return token in tokens

# 两个人同时登录时，读-改-写 tokens.json 不加锁会丢掉其中一个人的新 token
_TOKENS_LOCK = threading.Lock()

def create_token(username=None):
    """创建新token，同时清理同一用户的旧token（保留最近30个）"""
    token = generate_token()
    with _TOKENS_LOCK:
        tokens = load_tokens()
        # 清理同一用户的旧token，防止tokens.json无限增长
        if username:
            user_tokens = [(k, v) for k, v in tokens.items() if v.get('username') == username]
            user_tokens.sort(key=lambda x: x[1].get('created_time', ''), reverse=True)
            for old_token, _ in user_tokens[30:]:
                del tokens[old_token]
        tokens[token] = {
            'created_time': datetime.now().isoformat(),
            'username': username
        }
        save_tokens(tokens)
    return token


# ==================== 用户管理 ====================

def load_users():
    """加载用户数据"""
    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_users(users):
    """保存用户数据"""
    with open(USERS_FILE, 'w', encoding='utf-8') as f:
        json.dump(users, f, ensure_ascii=False, indent=2)

def authenticate_user(username, password):
    """验证用户凭据"""
    users = load_users()
    if username in users:
        user_data = users[username]
        if user_data.get('password') == password:
            return user_data
    return None


# ==================== 认证辅助函数 ====================

def verify_token_get_username(token):
    """从token中获取用户名"""
    if not token or not is_token_valid(token):
        return None

    tokens = load_tokens()
    return tokens.get(token, {}).get('username')

def verify_token_from_request():
    """从请求中验证token"""
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return False

    token = auth_header.split(' ')[1]
    return is_token_valid(token)

def require_auth(f):
    """装饰器：要求认证"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({'error': 'Missing or invalid token'}), 401

        token = auth_header.split(' ')[1]
        username = verify_token_get_username(token)
        if not username:
            return jsonify({'error': 'Invalid token'}), 401

        # 将username添加到request对象中
        request.username = username
        return f(*args, **kwargs)
    return decorated_function


class AuthStoreError(Exception):
    """tokens.json / users.json 读不出来。这时说不清 token 到底有没有效，不能当成"无效"处理。"""


def _load_auth_json(path):
    """严格读取 tokens.json / users.json：文件不存在当作空表，读不出来就抛 AuthStoreError。

    load_tokens() 读失败会返回 {}，等于告诉调用方"所有 token 都无效"，
    前端据此会把用户踢下线；登录校验这里必须把"读不出来"和"没有这个 token"分开。
    """
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:   # json.JSONDecodeError / UnicodeDecodeError 都是 ValueError
        raise AuthStoreError(f'{path}: {exc}') from exc
    if not isinstance(data, dict):
        raise AuthStoreError(f'{path}: 顶层不是 JSON 对象')
    return data


def resolve_token_user(token):
    """token 有效就返回用户名，否则返回 None。

    有效 = tokens.json 里有这个 token、记录里带着用户名、并且这个用户还在 users.json 里。
    tokens.json / users.json 读不出来时抛 AuthStoreError —— 调用方应该回 503 而不是 401，
    因为前端只在服务器明确说"无效"时才清掉登录状态。
    """
    if not token or not isinstance(token, str):
        return None
    entry = _load_auth_json(TOKEN_FILE).get(token)
    if not isinstance(entry, dict):
        return None
    username = entry.get('username')
    if not username or not isinstance(username, str):
        return None
    if username not in _load_auth_json(USERS_FILE):
        return None
    return username


def get_bearer_token():
    """取请求头 Authorization: Bearer <token> 里的 token，没有就返回空串"""
    auth_header = request.headers.get('Authorization', '')
    if auth_header.startswith('Bearer '):
        return auth_header[len('Bearer '):].strip()
    return ''


# ==================== TTS 基础函数 ====================

def generate_tts(text, folder):
    """生成 TTS 音频并保存到指定文件夹"""
    url = "https://api.deerapi.com/v1/audio/speech"
    payload = json.dumps({
        "model": "tts-1",
        "input": text,
        "voice": "nova"
    })
    headers = {
        'Authorization': f"Bearer {os.getenv('DEER_API_KEY')}",
        'Content-Type': 'application/json'
    }
    response = requests.request("POST", url, headers=headers, data=payload)
    if response.status_code != 200:
        raise Exception(f'TTS API错误: {response.status_code}, 响应: {response.text[:200]}')
    audio_data = response.content
    folder_path = os.path.join(MOTHER_DIR, folder)
    os.makedirs(folder_path, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{folder}_{timestamp}.mp3"
    filepath = os.path.join(folder_path, filename)
    with open(filepath, 'wb') as f:
        f.write(audio_data)
    # 保存同名文本文件
    txt_filename = filename.replace('.mp3', '.txt')
    txt_filepath = os.path.join(folder_path, txt_filename)
    with open(txt_filepath, 'w', encoding='utf-8') as f:
        f.write(text)
    return folder, filename


# ==================== 词汇音频工具函数 ====================

def get_vocab_audio_path(article_id, word):
    """获取词汇音频文件路径"""
    # article_id 会被拼进路径（还会 makedirs），必须是单段安全文件名
    if not is_safe_path_segment(article_id):
        raise ValueError(f'无效的文章ID: {article_id!r}')
    # 只算路径，不建目录：/vocab_audio/<文章>/<词> 不用登录就能访问，
    # 以前每请求一个不存在的文章都会留下一个空文件夹。目录在真正写文件时再建。
    article_audio_dir = os.path.join(VOCAB_AUDIO_DIR, article_id)

    word_hash = hashlib.md5(word.lower().encode('utf-8')).hexdigest()
    filename = f"{word_hash}.mp3"
    return os.path.join(article_audio_dir, filename)

def generate_and_save_vocab_audio(article_id, word):
    """生成并保存词汇音频文件"""
    audio_path = get_vocab_audio_path(article_id, word)

    # 如果文件已存在，直接返回
    if os.path.exists(audio_path):
        return audio_path

    # 生成音频数据
    url = "https://api.deerapi.com/v1/audio/speech"
    payload = json.dumps({
        "model": "tts-1",
        "input": word,
        "voice": "nova"
    })
    headers = {
        'Authorization': f"Bearer {os.getenv('DEER_API_KEY')}",
        'Content-Type': 'application/json'
    }

    try:
        response = requests.post(url, headers=headers, data=payload, timeout=10)
        if response.status_code == 200:
            os.makedirs(os.path.dirname(audio_path), exist_ok=True)
            with open(audio_path, 'wb') as f:
                f.write(response.content)
            print(f"Generated audio for word '{word}' in article '{article_id}'")
            return audio_path
        else:
            print(f"TTS API error for word '{word}': {response.status_code}")
            return None
    except Exception as e:
        print(f"Error generating pronunciation for '{word}': {e}")
        return None

def delete_vocab_audio(article_id, word):
    """删除特定词汇的音频文件"""
    if not is_safe_path_segment(article_id):
        print(f"拒绝删除词汇音频：无效的文章ID {article_id!r}")
        return
    audio_path = get_vocab_audio_path(article_id, word)
    if os.path.exists(audio_path):
        try:
            os.remove(audio_path)
            print(f"Deleted audio for word '{word}' in article '{article_id}'")
        except Exception as e:
            print(f"Error deleting audio for word '{word}': {e}")

def delete_article_vocab_audio(article_id):
    """删除整篇文章的所有词汇音频"""
    # 下面是 rmtree：article_id 若是 ../ 或绝对路径，会删到 vocab_audio 之外去
    if not is_safe_path_segment(article_id):
        print(f"拒绝删除词汇音频目录：无效的文章ID {article_id!r}")
        return
    article_audio_dir = os.path.join(VOCAB_AUDIO_DIR, article_id)
    if os.path.exists(article_audio_dir):
        try:
            shutil.rmtree(article_audio_dir)
            print(f"Deleted all vocab audio for article '{article_id}'")
        except Exception as e:
            print(f"Error deleting vocab audio for article '{article_id}': {e}")

def delete_article_audio_files(article_id):
    """删除文章的整体音频文件（包括完整音频和临时文件）"""
    if not is_safe_path_segment(article_id):
        print(f"拒绝删除文章音频：无效的文章ID {article_id!r}")
        return
    article_audio_dir = os.path.join(VOCAB_AUDIO_DIR, 'articles', article_id)

    if os.path.exists(article_audio_dir):
        try:
            deleted_files = []
            deleted_dirs = []

            for item in os.listdir(article_audio_dir):
                item_path = os.path.join(article_audio_dir, item)

                if os.path.isfile(item_path):
                    if item.endswith(('.mp3', '.txt')):
                        os.remove(item_path)
                        deleted_files.append(item)
                elif os.path.isdir(item_path):
                    if item.startswith('audio_') or item.startswith('temp_'):
                        shutil.rmtree(item_path)
                        deleted_dirs.append(item)

            if not os.listdir(article_audio_dir):
                os.rmdir(article_audio_dir)
                deleted_dirs.append(os.path.basename(article_audio_dir))

            print(f"Deleted article audio for '{article_id}': {len(deleted_files)} files, {len(deleted_dirs)} directories")

        except Exception as e:
            print(f"Error deleting article audio for '{article_id}': {e}")

def generate_vocab_audio_async(article_id, word):
    """异步生成词汇音频"""
    def _generate():
        try:
            generate_and_save_vocab_audio(article_id, word)
            print(f"异步生成音频成功: {word} (文章: {article_id})")
        except Exception as e:
            print(f"异步生成音频失败: {word} (文章: {article_id}), 错误: {e}")

    thread = threading.Thread(target=_generate, daemon=True)
    thread.start()

def generate_challenge_vocab_audio(challenge_id, word):
    """为挑战生成词汇音频（使用challenge_id作为文章ID）"""
    return generate_and_save_vocab_audio(f"challenge_{challenge_id}", word)


# ==================== MP3 时长（零依赖 + 磁盘缓存） ====================
# 话题列表要显示「6 条 · 4:18」，pydub 解码整段太慢（每页要解几百个文件），
# 这里只读 MP3 的第一个帧头：OpenAI TTS 出的是 CBR，按码率反推即可 O(1) 拿到时长；
# 万一遇到 VBR（Xing/Info 头），就用头里的帧数算，两种情况都不用解码音频。

_MP3_BITRATES = {
    # (version_id, layer) -> 码率表，单位 kbps，索引 0 与 15 无效
    (3, 1): [0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0],
    (3, 2): [0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0],
    (3, 3): [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0],
    (2, 1): [0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256, 0],
    (2, 2): [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0],
}
_MP3_BITRATES[(2, 3)] = _MP3_BITRATES[(2, 2)]
_MP3_SAMPLE_RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}
_MP3_SAMPLES_PER_FRAME = {(3, 1): 384, (3, 2): 1152, (3, 3): 1152,
                          (2, 1): 384, (2, 2): 1152, (2, 3): 576,
                          (0, 1): 384, (0, 2): 1152, (0, 3): 576}


def _mp3_duration_seconds(path):
    """读 MP3 首帧头估算时长（秒）。解析不出来返回 0。"""
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as f:
            head = f.read(4096)
            if not head:
                return 0.0
            offset = 0
            # 跳过 ID3v2 标签
            if head[:3] == b'ID3' and len(head) >= 10:
                tag_size = ((head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 |
                            (head[8] & 0x7F) << 7 | (head[9] & 0x7F))
                offset = 10 + tag_size
                f.seek(offset)
                head = f.read(4096)
                if not head:
                    return 0.0
            # 找同步字
            sync = -1
            for i in range(len(head) - 4):
                if head[i] == 0xFF and (head[i + 1] & 0xE0) == 0xE0:
                    sync = i
                    break
            if sync < 0:
                return 0.0
            b1, b2 = head[sync + 1], head[sync + 2]
            version_id = (b1 >> 3) & 0x03          # 3=MPEG1, 2=MPEG2, 0=MPEG2.5
            layer_bits = (b1 >> 1) & 0x03          # 1=LayerIII, 2=LayerII, 3=LayerI
            if version_id == 1 or layer_bits == 0:
                return 0.0
            layer = 4 - layer_bits
            bitrates = _MP3_BITRATES.get((3 if version_id == 3 else 2, layer))
            rates = _MP3_SAMPLE_RATES.get(version_id)
            if not bitrates or not rates:
                return 0.0
            bitrate = bitrates[(b2 >> 4) & 0x0F] * 1000
            rate_index = (b2 >> 2) & 0x03
            if bitrate <= 0 or rate_index == 3:
                return 0.0
            sample_rate = rates[rate_index]
            spf = _MP3_SAMPLES_PER_FRAME.get((version_id, layer), 1152)

            # VBR：Xing / Info 头就在首帧的边信息之后
            frame_start = offset + sync
            tail = head[sync:sync + 200]
            for tag in (b'Xing', b'Info'):
                pos = tail.find(tag)
                if pos >= 0 and len(tail) >= pos + 12:
                    flags = int.from_bytes(tail[pos + 4:pos + 8], 'big')
                    if flags & 0x01:
                        frames = int.from_bytes(tail[pos + 8:pos + 12], 'big')
                        if frames > 0:
                            return round(frames * spf / sample_rate, 2)
            # CBR：按码率反推
            audio_bytes = size - frame_start
            if audio_bytes <= 0:
                return 0.0
            return round(audio_bytes * 8 / bitrate, 2)
    except Exception:
        return 0.0


_DURATION_CACHE_FILE = os.path.join(MOTHER_DIR, '.durations.json')
_duration_cache = None
_duration_cache_lock = threading.Lock()


def _load_duration_cache():
    global _duration_cache
    if _duration_cache is None:
        try:
            with open(_DURATION_CACHE_FILE, 'r', encoding='utf-8') as f:
                _duration_cache = json.load(f)
        except Exception:
            _duration_cache = {}
    return _duration_cache


def get_audio_duration(folder, filename):
    """取单个音频时长（秒），按「文件大小」判断缓存是否还有效。"""
    path = os.path.join(MOTHER_DIR, folder, filename)
    key = f'{folder}/{filename}'
    with _duration_cache_lock:
        cache = _load_duration_cache()
        entry = cache.get(key)
        try:
            size = os.path.getsize(path)
        except OSError:
            return 0.0
        if isinstance(entry, list) and len(entry) == 2 and entry[0] == size:
            return entry[1]
        duration = _mp3_duration_seconds(path)
        cache[key] = [size, duration]
        return duration


def flush_duration_cache():
    """把新算出来的时长落盘。写临时文件再替换，避免半截文件。"""
    with _duration_cache_lock:
        if _duration_cache is None:
            return
        try:
            tmp = _DURATION_CACHE_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(_duration_cache, f)
            os.replace(tmp, _DURATION_CACHE_FILE)
        except Exception:
            pass
