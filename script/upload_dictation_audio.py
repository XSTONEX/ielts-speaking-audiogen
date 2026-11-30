"""把本机缓存的听写音频传到腾讯云 COS 私有桶。要用 .env 里子账号的密钥，由你自己在终端运行。

先下载：python3 -I script/fetch_dictation_audio.py（文件在 listening_dictation/audio/）。然后在项目根目录：

    uv run python script/upload_dictation_audio.py --check   # 先确认桶和子账号的权限对不对
    uv run python script/upload_dictation_audio.py           # 上传，可以反复跑，已经在桶里的跳过

- 文件放在 dictation/audio/<内容的 sha256>.mp3。内容不变名字就不变，子账号删不掉也无妨：永远不会覆盖或传错一个删不掉的文件。
- 传完写 listening_dictation/audio_cos.json（桶里已有哪些文件），后端据此给浏览器签名链接。
- 不打印密钥、签名和链接。
"""

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, '.env'))

from utils import cos_sign  # noqa: E402

DATA = os.path.join(ROOT, 'listening_dictation')
AUDIO_DIR = os.path.join(DATA, 'audio')
MANIFEST = os.path.join(DATA, 'audio_manifest.json')
UPLOADED = os.path.join(DATA, 'audio_cos.json')
PREFIX = 'dictation/audio/'
CACHE = 'private, max-age=31536000, immutable'


def settings():
    names = ('COS_SECRET_ID', 'COS_SECRET_KEY', 'COS_REGION', 'COS_BUCKET')
    values = {n: (os.getenv(n) or '').strip() for n in names}
    missing = [n for n, v in values.items() if not v]
    if missing:
        sys.exit('.env 里这几项还空着：' + '、'.join(missing))
    return values


def client(cfg):
    import logging
    from qcloud_cos import CosConfig, CosS3Client
    logging.getLogger('qcloud_cos').setLevel(logging.ERROR)   # SDK 的调试日志会带请求头，压掉
    return CosS3Client(CosConfig(Region=cfg['COS_REGION'], SecretId=cfg['COS_SECRET_ID'],
                                 SecretKey=cfg['COS_SECRET_KEY'], Scheme='https'))


def status_of(fn):
    """跑一个 SDK 调用，返回 HTTP 状态码（成功 200）。"""
    from qcloud_cos.cos_exception import CosServiceError
    try:
        fn()
        return 200
    except CosServiceError as e:
        return e.get_status_code()


def check(cfg):
    import requests
    cos, bucket = client(cfg), cfg['COS_BUCKET']
    key = f'dev/check/{datetime.now():%Y%m%dT%H%M%S}.txt'
    body = f'ielts dictation COS check {time.time()}\n'.encode()
    results = []
    results.append((status_of(lambda: cos.put_object(Bucket=bucket, Key=key, Body=body, ContentType='text/plain')) == 200,
                    '能上传（传了一个几十字节的测试文件到 dev/check/）'))
    got = cos.get_object(Bucket=bucket, Key=key)['Body'].get_raw_stream().read()
    results.append((got == body, '能读回来，内容一致'))
    code = status_of(lambda: cos.delete_object(Bucket=bucket, Key=key))
    results.append((code == 403, f'删除被拒绝（{code}，应该是 403）'))
    code = status_of(lambda: cos.put_object_acl(Bucket=bucket, Key=key, ACL='public-read'))
    results.append((code == 403, f'改成公开读被拒绝（{code}，应该是 403）'))
    host = f"{bucket}.cos.{cfg['COS_REGION']}.myqcloud.com"
    code = requests.get(f'https://{host}/{key}', timeout=15).status_code
    results.append((code == 403, f'不签名直接访问被拒绝（{code}，应该是 403）'))
    start, end = cos_sign.hour_window(time.time())
    url = cos_sign.signed_get_url(bucket, cfg['COS_REGION'], cfg['COS_SECRET_ID'], cfg['COS_SECRET_KEY'], key, start, end)
    r = requests.get(url, timeout=15)
    results.append((r.status_code == 200 and r.content == body, f'网站自己签的链接能打开（{r.status_code}，应该是 200）'))
    for ok, text in results:
        print(('  ✓ ' if ok else '  ✗ ') + text)
    if not all(ok for ok, _ in results):
        sys.exit('有检查没通过，先别上传，把上面打 ✗ 的几行发给我')
    print('检查全部通过。测试文件删不掉，会一直留在 dev/check/（几十字节）。')


def existing_keys(cos, bucket):
    keys, marker = set(), ''
    while True:
        resp = cos.list_objects(Bucket=bucket, Prefix=PREFIX, Marker=marker, MaxKeys=1000)
        keys.update(item['Key'] for item in resp.get('Contents', []))
        if resp.get('IsTruncated') != 'true':
            return keys
        marker = resp['NextMarker']


def save(path, data):
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.', dir=os.path.dirname(path))
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def upload(cfg):
    if not os.path.exists(MANIFEST):
        sys.exit('还没下载音频：先跑 python3 -I script/fetch_dictation_audio.py')
    with open(MANIFEST, encoding='utf-8') as f:
        shas = sorted({v['sha256'] for v in json.load(f).values()})
    missing_local = [s for s in shas if not os.path.exists(os.path.join(AUDIO_DIR, s + '.mp3'))]
    if missing_local:
        sys.exit(f'本机缺 {len(missing_local)} 个音频文件，先重跑下载脚本')

    cos, bucket = client(cfg), cfg['COS_BUCKET']
    have = existing_keys(cos, bucket)
    todo = [s for s in shas if PREFIX + s + '.mp3' not in have]
    print(f'共 {len(shas)} 个文件，桶里已有 {len(shas) - len(todo)} 个，要上传 {len(todo)} 个')
    failed = []
    for i, sha in enumerate(todo, 1):
        with open(os.path.join(AUDIO_DIR, sha + '.mp3'), 'rb') as f:
            data = f.read()
        code = status_of(lambda: cos.put_object(Bucket=bucket, Key=PREFIX + sha + '.mp3', Body=data,
                                                ContentType='audio/mpeg', CacheControl=CACHE))
        if code == 200:
            have.add(PREFIX + sha + '.mp3')
        else:
            failed.append((sha[:12], code))
        if i % 100 == 0:
            print(f'  已上传 {i} / {len(todo)}')
    uploaded = sorted(s for s in shas if PREFIX + s + '.mp3' in have)
    save(UPLOADED, {'bucket': bucket, 'region': cfg['COS_REGION'], 'prefix': PREFIX,
                    'uploaded': uploaded, 'updated_at': datetime.now().isoformat(timespec='seconds')})
    print(f'完成：桶里共有 {len(uploaded)} / {len(shas)} 个听写音频，记录在 listening_dictation/audio_cos.json')
    if failed:
        print(f'失败 {len(failed)} 个（再跑一次只补这些）：', failed[:10])
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description='把听写音频传到 COS')
    parser.add_argument('--check', action='store_true', help='只检查桶和子账号的权限，不上传音频')
    args = parser.parse_args()
    cfg = settings()
    check(cfg) if args.check else upload(cfg)


if __name__ == '__main__':
    main()
