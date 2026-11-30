"""COS 签名：和腾讯云官方 SDK 在同一时刻、同一组（编造的）密钥下算出来的签名逐字相同。"""

import os
import sys
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import cos_sign  # noqa: E402

FAKE_ID = 'AKIDexampleexampleexampleexample'
FAKE_KEY = 'exampleSecretKeyexampleSecretKey'
BUCKET, REGION = 'examplebucket-1250000000', 'ap-guangzhou'
HOST = f'{BUCKET}.cos.{REGION}.myqcloud.com'


class CosSignTest(unittest.TestCase):
    def sdk_fields(self, key, now, expire):
        import requests
        from qcloud_cos import CosConfig
        from qcloud_cos.cos_auth import CosS3Auth
        conf = CosConfig(Region=REGION, SecretId=FAKE_ID, SecretKey=FAKE_KEY)
        req = requests.Request('GET', f'https://{HOST}/{key}').prepare()
        with mock.patch('qcloud_cos.cos_auth.time.time', return_value=now):
            CosS3Auth(conf, key=key, expire=expire)(req)
        return dict(part.split('=', 1) for part in req.headers['Authorization'].split('&'))

    def test_matches_the_official_sdk(self):
        key = 'dictation/audio/' + 'ab' * 32 + '.mp3'
        now, expire = 1796000000, 7200
        ours = cos_sign.signature(FAKE_ID, FAKE_KEY, 'get', key, now - 60, now + expire, headers={'host': HOST})
        self.assertEqual(ours, self.sdk_fields(key, now, expire))

    def test_link_is_the_same_within_an_hour(self):
        hour = 1796000000 - 1796000000 % 3600
        a = cos_sign.hour_window(hour + 60)
        b = cos_sign.hour_window(hour + 3599)
        self.assertEqual(a, b)
        self.assertEqual(a, (hour, hour + 7200))
        self.assertNotEqual(cos_sign.hour_window(hour + 3600), a)

    def test_signed_url_carries_the_fields(self):
        url = cos_sign.signed_get_url(BUCKET, REGION, FAKE_ID, FAKE_KEY, 'dictation/audio/x.mp3', 100, 200)
        parts = urlsplit(url)
        self.assertEqual(parts.netloc, HOST)
        self.assertEqual(parts.path, '/dictation/audio/x.mp3')
        q = parse_qs(parts.query)
        self.assertEqual(q['q-sign-time'], ['100;200'])
        self.assertEqual(q['q-header-list'], ['host'])


if __name__ == '__main__':
    unittest.main()
