"""听力填空听写：分组、一轮听写的接口（判分、顺序校验、错词重练、取消一轮）、原平台记录不算进度。"""

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_auth_guard import AppTestBase  # noqa: E402
from routers import listening_dictation as ld  # noqa: E402


def word(w, parts=('1',), category='regular', accepted=None):
    return {'key': f'regular:{w}', 'word': w, 'accepted': accepted or [w], 'gloss': 'n. 词', 'hint': None,
            'category': category, 'parts': list(parts), 'letter': w[0].upper() if w[0].isalpha() else '#',
            'audio_src': f'https://static.9fnnn.com/a/{w}.mp3'}


class SplitTest(unittest.TestCase):
    def test_groups_are_fifty_each_with_the_rest_last(self):
        self.assertEqual([len(g) for g in ld._split(list(range(724)))], [50] * 14 + [24])
        self.assertEqual([len(g) for g in ld._split(list(range(74)))], [50, 24])

    def test_small_set_is_one_group(self):
        self.assertEqual([len(g) for g in ld._split(list(range(38)))], [38])
        self.assertEqual([len(g) for g in ld._split(list(range(50)))], [50])
        self.assertEqual([len(g) for g in ld._split(list(range(100)))], [50, 50])


class CueTest(unittest.TestCase):
    """听之前的场景标签不能把答案的中文翻译漏出去。"""

    def test_labels_show_and_translations_do_not(self):
        self.assertEqual(ld._cue({'category': 'identifier_string', 'gloss': '邮编'}), '邮编')
        self.assertEqual(ld._cue({'category': 'numeric_value', 'gloss': '金额'}), '金额')
        self.assertEqual(ld._cue({'category': 'temporal', 'gloss': '日期'}), '日期')
        self.assertEqual(ld._cue({'category': 'temporal', 'gloss': '四月'}), '时间')
        self.assertEqual(ld._cue({'category': 'regular', 'gloss': 'n. 报纸'}), '')


class DictationApiTest(AppTestBase):
    def setUp(self):
        super().setUp()
        # 读词表会触发后台补拆，测试里一律关掉，绝不发真实请求
        env = mock.patch.dict(os.environ, {'DICTATION_MORPH_LLM': 'off'})
        env.start()
        self.addCleanup(env.stop)
        words = [word('abstract'), word('accent', parts=('1', '4')),
                 word('programme', accepted=['a radio program', 'radio programme']),
                 word('9:15', category='temporal')]
        self.write_json(os.path.join(ld.LISTENING_DICTATION_DIR, 'words.json'), {'version': 1, 'words': words})

    def post(self, url, body=None):
        return self.client.post(url, headers=self.auth(), json=body or {})

    def overview(self):
        r = self.client.get('/api/listening_dictation/overview', headers=self.auth())
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def start(self, group='part-1:1', **extra):
        r = self.post('/api/listening_dictation/session', {'group': group, **extra})
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()['session']

    def test_words_carry_their_morph_split(self):
        split = [['ab', '前缀', '离开'], ['stract', '词根', '拉']]
        self.write_json(os.path.join(ld.LISTENING_DICTATION_DIR, 'morph.json'),
                        {'version': 1, 'words': {'abstract': split, 'accent': [], 'radio': []}})
        words = {w['word']: w for w in self.start()['words']}
        self.assertEqual(words['abstract']['morph'], {'abstract': split})
        self.assertEqual(words['accent']['morph'], {})            # 看过了、不拆的不给
        self.assertEqual(words['9:15']['morph'], {})              # 日期时间这类不拆

    def test_overview_lists_three_dimensions(self):
        data = self.overview()
        self.assertEqual([d['id'] for d in data['dims']], ['part', 'letter', 'type'])
        part = {s['id']: s['count'] for s in data['dims'][0]['sets']}
        self.assertEqual(part, {'part-1': 4, 'part-4': 1})
        letters = [s['label'] for s in data['dims'][1]['sets']]
        self.assertEqual(letters, ['A', 'P', '时间'])   # 按字母只放单词，数字时间这类单独成集合
        # 和「按题型」里是同一批组：进度共用
        self.assertEqual(data['dims'][1]['sets'][-1]['id'], 'type-temporal')
        self.assertEqual(data['stats']['total'], 4)

    def test_a_round_judges_and_moves_on(self):
        s = self.start()
        self.assertEqual(s['total'], 4)
        answers = {'abstract': 'Abstract ', 'accent': 'acsent', 'programme': 'radio program', '9:15': '9:15'}
        for i, w in enumerate(s['words']):
            r = self.post(f"/api/listening_dictation/session/{s['id']}/answer",
                          {'key': w['key'], 'answer': answers[w['word']], 'replays': 1}).get_json()
            self.assertEqual(r['pos'], i + 1)
            if w['word'] == 'accent':
                self.assertFalse(r['result']['ok'])
                self.assertEqual(r['result']['closest'], 'accent')
            else:
                self.assertTrue(r['result']['ok'], w['word'])
        self.assertTrue(r['finished'])
        stats = self.overview()['stats']
        self.assertEqual((stats['done'], stats['accuracy'], stats['wrong_pool']), (4, 75, 1))

    def test_empty_answer_is_refused_and_not_counted(self):
        s = self.start()
        r = self.post(f"/api/listening_dictation/session/{s['id']}/answer", {'key': s['words'][0]['key'], 'answer': '  '})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.start()['pos'], 0)

    def test_answer_for_the_wrong_word_is_refused(self):
        s = self.start()
        r = self.post(f"/api/listening_dictation/session/{s['id']}/answer", {'key': s['words'][1]['key'], 'answer': 'x'})
        self.assertEqual(r.status_code, 409)

    def test_unfinished_round_resumes_and_restart_drops_it(self):
        s = self.start()
        self.post(f"/api/listening_dictation/session/{s['id']}/answer", {'key': s['words'][0]['key'], 'answer': 'x'})
        again = self.start()
        self.assertEqual((again['id'], again['pos']), (s['id'], 1))
        self.assertEqual(self.overview()['resume']['pos'], 1)
        fresh = self.start(restart=True)
        self.assertNotEqual(fresh['id'], s['id'])
        self.assertEqual(fresh['pos'], 0)

    def finish(self, s, right):
        for i, w in enumerate(s['words']):
            answer = w['accepted'][0] if i < right else 'zzz'
            r = self.post(f"/api/listening_dictation/session/{s['id']}/answer", {'key': w['key'], 'answer': answer})
            self.assertEqual(r.status_code, 200)
        return r.get_json()

    def test_redo_wrong_only_has_the_wrong_words(self):
        s = self.start()
        self.finish(s, 1)
        redo = self.post(f"/api/listening_dictation/session/{s['id']}/redo").get_json()['session']
        self.assertEqual(redo['total'], 3)
        self.assertEqual(redo['mode'], 'redo')
        self.finish(redo, 3)
        best = self.overview()['dims'][0]['sets'][0]['groups'][0]['best']
        self.assertEqual((best['right'], best['total']), (1, 4))   # 错词重练不算进最好成绩

    def test_group_keeps_its_best_round(self):
        self.finish(self.start(), 3)
        self.finish(self.start(restart=True), 1)
        best = self.overview()['dims'][0]['sets'][0]['groups'][0]['best']
        self.assertEqual((best['right'], best['total']), (3, 4))
        self.finish(self.start(restart=True), 4)
        best = self.overview()['dims'][0]['sets'][0]['groups'][0]['best']
        self.assertEqual(best['right'], 4)

    def group(self):
        return self.overview()['dims'][0]['sets'][0]['groups'][0]

    def test_opening_a_round_without_answering_leaves_home_as_it_was(self):
        self.finish(self.start(), 3)
        self.start(restart=True)                 # 误点进去，一个没答就退出
        self.start(restart=True)
        data = self.overview()
        g = data['dims'][0]['sets'][0]['groups'][0]
        self.assertIsNone(g['session'])
        self.assertIsNone(data['resume'])
        self.assertEqual(g['best']['right'], 3)
        records = ld._load('tester')
        self.assertEqual(len(records['sessions']), 2)   # 听完的一轮 + 刚开的一轮；先前那次误点开的已清掉

    def test_cancel_drops_the_round_and_its_answers(self):
        self.finish(self.start(), 3)
        before = self.overview()['stats']
        s = self.start(restart=True)
        for w in s['words'][:2]:
            self.post(f"/api/listening_dictation/session/{s['id']}/answer", {'key': w['key'], 'answer': 'zzz'})
        self.assertEqual(self.group()['session']['pos'], 2)
        r = self.post(f"/api/listening_dictation/session/{s['id']}/cancel")
        self.assertEqual(r.status_code, 200)
        data = self.overview()
        g = data['dims'][0]['sets'][0]['groups'][0]
        self.assertIsNone(g['session'])
        self.assertIsNone(data['resume'])
        self.assertEqual((g['best']['right'], g['best']['total']), (3, 4))
        self.assertEqual(data['stats'], before)  # 答过的两个词也不算
        r = self.post(f"/api/listening_dictation/session/{s['id']}/answer", {'key': s['words'][2]['key'], 'answer': 'x'})
        self.assertEqual(r.status_code, 404)

    def test_cancel_a_first_round_leaves_the_group_untouched(self):
        s = self.start()
        self.post(f"/api/listening_dictation/session/{s['id']}/answer", {'key': s['words'][0]['key'], 'answer': 'x'})
        self.post(f"/api/listening_dictation/session/{s['id']}/cancel")
        g = self.group()
        self.assertEqual((g['done'], g['best'], g['session']), (0, None, None))
        self.assertEqual(ld._load('tester')['words'], {})

    def test_finished_round_cannot_be_cancelled(self):
        s = self.start()
        self.finish(s, 2)
        r = self.post(f"/api/listening_dictation/session/{s['id']}/cancel")
        self.assertEqual(r.status_code, 409)

    def test_override_is_gone(self):
        s = self.start()
        r = self.post(f"/api/listening_dictation/session/{s['id']}/override", {'index': 0})
        self.assertEqual(r.status_code, 404)

    def test_imported_history_feeds_the_wrong_pool_but_not_progress(self):
        path = os.path.join(ld.LISTENING_DICTATION_DIR, 'tester_records.json')
        self.write_json(path, {'words': {'regular:abstract': {'attempts': [
            {'at': '2026-11-15 20:44:11', 'answer': 'abstruct', 'ok': False, 'source': 'import'}]}}})
        data = self.overview()
        self.assertEqual((data['stats']['done'], data['stats']['wrong_pool']), (0, 1))
        self.assertEqual(data['dims'][0]['sets'][0]['done'], 0)

    def audio_setup(self, uploaded=True):
        d = ld.LISTENING_DICTATION_DIR
        sha = 'ab' * 32
        os.makedirs(os.path.join(d, 'audio'), exist_ok=True)
        with open(os.path.join(d, 'audio', sha + '.mp3'), 'wb') as f:
            f.write(b'ID3' + b'\0' * 2000)
        self.write_json(os.path.join(d, 'audio_manifest.json'),
                        {'https://static.9fnnn.com/a/abstract.mp3': {'sha256': sha, 'size': 2003}})
        if uploaded:
            self.write_json(os.path.join(d, 'audio_cos.json'),
                            {'bucket': 'demo-1250000000', 'region': 'ap-guangzhou', 'prefix': 'dictation/audio/', 'uploaded': [sha]})
        return sha

    def audio_of_abstract(self, env):
        with mock.patch.dict(os.environ, env):
            s = self.start()
        return next(w['audio'] for w in s['words'] if w['word'] == 'abstract')

    def test_audio_without_a_local_copy_uses_the_original_link(self):
        url = self.audio_of_abstract({'DICTATION_AUDIO_SOURCE': ''})
        self.assertEqual(url, 'https://static.9fnnn.com/a/abstract.mp3')

    def test_audio_uses_cos_when_uploaded_and_configured(self):
        sha = self.audio_setup()
        fake = {'COS_SECRET_ID': 'AKIDfake', 'COS_SECRET_KEY': 'NEVER-IN-URL-7f3a', 'COS_REGION': 'ap-guangzhou',
                'COS_BUCKET': 'demo-1250000000', 'DICTATION_AUDIO_SOURCE': ''}
        url = self.audio_of_abstract(fake)
        self.assertTrue(url.startswith(f'https://demo-1250000000.cos.ap-guangzhou.myqcloud.com/dictation/audio/{sha}.mp3?q-sign-algorithm=sha1'))
        self.assertNotIn('NEVER-IN-URL-7f3a', url)   # 链接里只有 SecretId 和签名，没有 SecretKey
        self.assertEqual(self.audio_of_abstract(dict(fake, DICTATION_AUDIO_SOURCE='local')),
                         f'/api/listening_dictation/audio/{sha}.mp3')

    def test_audio_falls_back_to_the_local_copy_without_keys(self):
        sha = self.audio_setup(uploaded=False)
        env = {'COS_SECRET_ID': '', 'COS_SECRET_KEY': '', 'DICTATION_AUDIO_SOURCE': ''}
        self.assertEqual(self.audio_of_abstract(env), f'/api/listening_dictation/audio/{sha}.mp3')
        r = self.client.get(f'/api/listening_dictation/audio/{sha}.mp3')   # 和别的音频一样不要求登录
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, 'audio/mpeg')
        r.close()
        self.assertEqual(self.client.get('/api/listening_dictation/audio/..%2Fwords.json').status_code, 404)

    def test_voice_setting_defaults_to_jiufen_and_is_saved_per_user(self):
        r = self.client.get('/api/listening_dictation/settings', headers=self.auth()).get_json()
        self.assertEqual(r['settings']['voice'], 'jiufen')
        r = self.client.put('/api/listening_dictation/settings', headers=self.auth(), json={'voice': 'youdao_uk'})
        self.assertEqual(r.get_json()['settings']['voice'], 'youdao_uk')
        r = self.client.get('/api/listening_dictation/settings', headers=self.auth()).get_json()
        self.assertEqual(r['settings']['voice'], 'youdao_uk')
        r = self.client.put('/api/listening_dictation/settings', headers=self.auth(), json={'voice': 'robot'})
        self.assertEqual(r.status_code, 400)

    def test_needs_login(self):
        r = self.client.get('/api/listening_dictation/overview')
        self.assertEqual(r.status_code, 401)


if __name__ == '__main__':
    unittest.main()
