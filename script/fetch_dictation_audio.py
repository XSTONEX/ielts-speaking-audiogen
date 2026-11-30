"""把听写词表里的 mp3 从原平台下载到本机：listening_dictation/audio/<内容的 sha256>.mp3。

用法（在项目根目录）：
    python3 -I script/fetch_dictation_audio.py

- 清单写在 listening_dictation/audio_manifest.json：{原平台地址: {sha256, size}}。已经下过、文件还在的跳过，可以反复跑。
- 每个文件都要像 mp3（ID3 头或 MPEG 帧同步头）、大小在 1KB–2MB 之间，否则不收。
- 只用标准库：下载来的是外站文件，按约定用 python -I 跑，不加载项目里的模块。
- 上传到 COS 是另一个脚本 script/upload_dictation_audio.py，要密钥，由你自己跑。
"""

import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'listening_dictation')
AUDIO_DIR = os.path.join(DATA, 'audio')
MANIFEST = os.path.join(DATA, 'audio_manifest.json')
ALLOWED_PREFIX = 'https://static.9fnnn.com/'
MIN_SIZE, MAX_SIZE = 1024, 2 * 1024 * 1024
WORKERS = 6


def looks_like_mp3(data):
    return data[:3] == b'ID3' or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)


def fetch(url):
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read(MAX_SIZE + 1)
            if not (MIN_SIZE <= len(data) <= MAX_SIZE):
                raise ValueError(f'大小不对：{len(data)} 字节')
            if not looks_like_mp3(data):
                raise ValueError('不像 mp3')
            return data
        except Exception as e:  # noqa: BLE001 —— 网络错误、HTTP 错误、校验失败都重试两次
            last = e
            time.sleep(1 + attempt)
    raise last


def save_atomic(path, data, binary=False):
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.', dir=os.path.dirname(path))
    with os.fdopen(fd, 'wb' if binary else 'w', **({} if binary else {'encoding': 'utf-8'})) as f:
        f.write(data if binary else json.dumps(data, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def main():
    with open(os.path.join(DATA, 'words.json'), encoding='utf-8') as f:
        words = json.load(f)['words']
    urls = sorted({w['audio_src'] for w in words})
    bad = [u for u in urls if not u.startswith(ALLOWED_PREFIX)]
    if bad:
        sys.exit(f'有 {len(bad)} 个音频地址不是原平台的，先检查词表')
    os.makedirs(AUDIO_DIR, exist_ok=True)
    manifest = {}
    if os.path.exists(MANIFEST):
        with open(MANIFEST, encoding='utf-8') as f:
            manifest = json.load(f)

    todo = [u for u in urls if not (u in manifest and os.path.exists(os.path.join(AUDIO_DIR, manifest[u]['sha256'] + '.mp3')))]
    print(f'共 {len(urls)} 个音频，已有 {len(urls) - len(todo)} 个，要下载 {len(todo)} 个')
    failed = []
    done = 0
    with ThreadPoolExecutor(WORKERS) as pool:
        futures = {pool.submit(fetch, u): u for u in todo}
        for fut in as_completed(futures):
            url = futures[fut]
            try:
                data = fut.result()
            except Exception as e:  # noqa: BLE001
                failed.append((url, str(e)))
                continue
            sha = hashlib.sha256(data).hexdigest()
            path = os.path.join(AUDIO_DIR, sha + '.mp3')
            if not os.path.exists(path):
                save_atomic(path, data, binary=True)
            manifest[url] = {'sha256': sha, 'size': len(data)}
            done += 1
            if done % 200 == 0:
                save_atomic(MANIFEST, manifest)
                print(f'  已下载 {done} / {len(todo)}')
    save_atomic(MANIFEST, manifest)

    total = sum(v['size'] for v in manifest.values())
    files = len({v['sha256'] for v in manifest.values()})
    print(f'完成：清单 {len(manifest)} 条，{files} 个不同的文件，共 {total / 1024 / 1024:.1f} MB')
    if failed:
        print(f'失败 {len(failed)} 个，再跑一次会只补这些：')
        for url, err in failed[:10]:
            print('  ', url.rsplit('/', 1)[-1], err)
        sys.exit(1)


if __name__ == '__main__':
    main()
