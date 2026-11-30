"""腾讯云 COS 的请求签名（第 5 版），给私有桶里的文件生成能直接放进 <audio src> 的链接。

自己写一遍而不用 SDK：SDK 的签名总是从「现在」开始，同一个文件每次拿到的链接都不一样，浏览器缓存用不上。
这里签名时间从整点开始，同一个小时里链接不变（见 hour_window）。SDK 只在开发依赖里，测试拿它对一遍。
这里不打印、不记录密钥和链接。
"""

import hashlib
import hmac
from urllib.parse import quote, urlencode


def _enc(value):
    return quote(str(value), safe='-_.~')


def signature(secret_id, secret_key, method, key, start, end, headers=None, params=None):
    """让 `method key` 这个请求在 start–end（Unix 秒）之间放行的 q-sign-* 字段。请求要带同样的头和参数。"""
    signed_headers = {_enc(k).lower(): _enc(v) for k, v in (headers or {}).items()}
    signed_params = {_enc(k).lower(): _enc(v) for k, v in (params or {}).items()}
    http_string = '{}\n{}\n{}\n{}\n'.format(
        method.lower(),
        '/' + key.lstrip('/'),
        '&'.join(f'{k}={v}' for k, v in sorted(signed_params.items())),
        '&'.join(f'{k}={v}' for k, v in sorted(signed_headers.items())),
    )
    sign_time = f'{start};{end}'
    string_to_sign = f'sha1\n{sign_time}\n{hashlib.sha1(http_string.encode()).hexdigest()}\n'
    sign_key = hmac.new(secret_key.encode(), sign_time.encode(), hashlib.sha1).hexdigest()
    return {
        'q-sign-algorithm': 'sha1',
        'q-ak': secret_id,
        'q-sign-time': sign_time,
        'q-key-time': sign_time,
        'q-header-list': ';'.join(sorted(signed_headers)),
        'q-url-param-list': ';'.join(sorted(signed_params)),
        'q-signature': hmac.new(sign_key.encode(), string_to_sign.encode(), hashlib.sha1).hexdigest(),
    }


def hour_window(now, hours=2):
    """从当前整点开始、hours 小时后过期：同一个小时里签出来的链接一样，拿到手的链接至少还能用一个小时。"""
    start = int(now) - int(now) % 3600
    return start, start + hours * 3600


def signed_get_url(bucket, region, secret_id, secret_key, key, start, end):
    """https://<桶>.cos.<地域>.myqcloud.com/<key>?<签名>：只签 host 头，浏览器直接 GET 就行。"""
    host = f'{bucket}.cos.{region}.myqcloud.com'
    fields = signature(secret_id, secret_key, 'get', key, start, end, headers={'host': host})
    return f'https://{host}/{quote(key.lstrip("/"))}?{urlencode(fields, quote_via=quote, safe="")}'
