"""听写词的词根词缀拆分：要拆哪些词、模型回复的校验、后台补拆（全部用假模型，不发真实请求）。"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils import dictation_morph as dm  # noqa: E402

CFG = {'system_prompt': 'sys', 'user_prompt': '{words}', 'model': 'deepseek-flash'}


def reply(words):
    return lambda cfg, messages: json.dumps({'words': words}, ensure_ascii=False)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='morph_test_')
        dm._state.update(running=False, failed_at=0.0, misses={})
        dm._cache.clear()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def stored(self):
        with open(os.path.join(self.dir, dm.FILE_NAME), encoding='utf-8') as f:
            return json.load(f)['words']


class TokensTest(unittest.TestCase):
    def test_regular_words_only_split_into_lowercase_tokens(self):
        words = [
            {'category': 'regular', 'word': 'Walking boots', 'accepted': ['Walking boots']},
            {'category': 'regular', 'word': 'centimeters', 'accepted': ['centimeters', 'centimetres']},
            {'category': 'regular', 'word': 'an office', 'accepted': ['an office']},
            {'category': 'name_spelling', 'word': 'Arkendale', 'accepted': ['Arkendale']},
            {'category': 'numeric_value', 'word': '0.1 cm', 'accepted': ['0.1 cm']},
        ]
        self.assertEqual(dm.tokens_of(words), ['boots', 'centimeters', 'centimetres', 'office', 'walking'])


class ValidateTest(unittest.TestCase):
    def test_pieces_must_spell_the_word_exactly(self):
        good = [['con', '前缀', '一起'], ['ven', '词根', '来'], ['ient', '后缀', '形容词']]
        self.assertEqual(dm.validate('convenient', good), good)
        self.assertEqual(dm.validate('Convenient', [['Con', '前缀', '一起'], ['ven', '词根', '来'], ['ient', '后缀', '形容词']]), good)
        # 还原了词形（happy + ness）就不是原词了
        self.assertIsNone(dm.validate('happiness', [['happy', '词根', '快乐'], ['ness', '后缀', '名词']]))

    def test_no_split_and_malformed(self):
        self.assertEqual(dm.validate('soup', []), [])
        self.assertIsNone(dm.validate('tool', [['tool', '词根', '工具']]))              # 一块等于没拆
        self.assertIsNone(dm.validate('tools', [['tool', '词根', '工具'], ['s', '复数', '']]))   # 类型不认识
        self.assertIsNone(dm.validate('tools', 'tool·s'))


class FillTest(Base):
    def test_fills_and_stores_bad_splits_as_none(self):
        llm = reply({
            'convenient': [['con', '前缀', '一起'], ['ven', '词根', '来'], ['ient', '后缀', '形容词']],
            'happiness': [['happy', '词根', '快乐'], ['ness', '后缀', '名词']],
            'soup': [],
        })
        self.assertEqual(dm.fill(self.dir, ['convenient', 'happiness', 'soup'], llm, CFG), 3)
        words = self.stored()
        self.assertEqual(words['convenient'][1], ['ven', '词根', '来'])
        self.assertEqual(words['happiness'], [])
        self.assertEqual(words['soup'], [])
        self.assertEqual(dm.lookup(self.dir, ['convenient', 'soup']), {'convenient': words['convenient']})

    def test_already_split_words_are_not_asked_again(self):
        dm.fill(self.dir, ['soup'], reply({'soup': []}), CFG)
        asked = []
        dm.fill(self.dir, ['soup', 'tools'], lambda cfg, m: asked.append(m[1]['content']) or '{"words": {}}', CFG)
        self.assertEqual(asked, ['tools'])

    def test_word_missing_from_replies_is_given_up_after_two_tries(self):
        dm.fill(self.dir, ['camel'], reply({}), CFG)
        self.assertEqual(dm.pending(self.dir, ['camel']), ['camel'])
        dm.fill(self.dir, ['camel'], reply({}), CFG)
        self.assertEqual(self.stored()['camel'], [])

    def test_batches(self):
        calls = []
        tokens = [f'word{chr(97 + i // 26)}{chr(97 + i % 26)}' for i in range(dm.BATCH + 5)]
        dm.fill(self.dir, tokens, lambda cfg, m: calls.append(m) or '{"words": {}}', CFG)
        self.assertEqual(len(calls), 2)


class EnsureTest(Base):
    def wait(self):
        for _ in range(100):
            if not dm._state['running']:
                return
            time.sleep(0.02)

    def test_runs_in_background_without_any_manual_step(self):
        with mock.patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test-ds', 'DICTATION_MORPH_LLM': ''}), \
                mock.patch.object(dm, 'load_prompt', return_value=CFG):
            self.assertTrue(dm.ensure(self.dir, ['tools'], reply({'tools': [['tool', '词根', '工具'], ['s', '后缀', '复数']]})))
            self.wait()
            self.assertFalse(dm.ensure(self.dir, ['tools'], reply({})))   # 都拆过了就不再开
        self.assertEqual(self.stored()['tools'][1], ['s', '后缀', '复数'])

    def test_switched_off_or_no_key(self):
        llm = mock.Mock()
        with mock.patch.object(dm, 'load_prompt', return_value=CFG):
            with mock.patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test-ds', 'DICTATION_MORPH_LLM': 'off'}):
                self.assertFalse(dm.ensure(self.dir, ['tools'], llm))
            with mock.patch.dict(os.environ, {'DICTATION_MORPH_LLM': ''}):
                os.environ.pop('DEEPSEEK_API_KEY', None)
                os.environ.pop('WILDAPI_API_KEY', None)
                self.assertFalse(dm.ensure(self.dir, ['tools'], llm))
        llm.assert_not_called()

    def test_failure_waits_before_retrying(self):
        def boom(cfg, messages):
            raise RuntimeError('上游 503')
        with mock.patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'test-ds', 'DICTATION_MORPH_LLM': ''}), \
                mock.patch.object(dm, 'load_prompt', return_value=CFG):
            self.assertTrue(dm.ensure(self.dir, ['tools'], boom))
            self.wait()
            self.assertFalse(dm.ensure(self.dir, ['tools'], boom))
        self.assertEqual(dm.pending(self.dir, ['tools']), ['tools'])


if __name__ == '__main__':
    unittest.main()
