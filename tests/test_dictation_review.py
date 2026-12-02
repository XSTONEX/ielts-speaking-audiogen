"""每日错词复习：错词池怎么进、当天怎么过关、连续几天首答对才熟练、设置改了立刻生效、统计按天算。"""

import os
import random
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_auth_guard import AppTestBase  # noqa: E402
from routers import listening_dictation as ld  # noqa: E402
from utils import dictation_review as rv  # noqa: E402


def attempt(at, ok, mode='first', answer='x', **extra):
    return {'at': at, 'ok': ok, 'answer': answer, 'source': 'self', 'mode': mode, **extra}


def review(day, ok, hour=10, answer='x'):
    return attempt(f'{day}T{hour:02d}:00:00', ok, mode='review', day=day, answer=answer)


SETTINGS = rv.clean_settings({})


class DayTest(unittest.TestCase):
    def test_a_day_starts_at_four_in_the_morning(self):
        self.assertEqual(rv.day_of('2026-12-03T03:59:59'), '2026-12-02')
        self.assertEqual(rv.day_of('2026-12-03T04:00:00'), '2026-12-03')
        self.assertEqual(rv.day_of('2026-11-15 20:45:10'), '2026-11-15')   # 原平台导入的时间是空格隔开的
        self.assertEqual(rv.day_of(datetime(2026, 12, 3, 1, 0)), '2026-12-02')


class WordStateTest(unittest.TestCase):
    def state(self, attempts, today='2026-12-05', **settings):
        return rv.word_state(attempts, rv.clean_settings(settings), today)

    def test_never_wrong_is_not_in_the_pool(self):
        self.assertEqual(self.state([attempt('2026-12-01T09:00:00', True)])['times'], 0)

    def test_imported_wrong_count_adds_to_own_mistakes(self):
        attempts = [{'at': '2026-11-15 20:45:10', 'answer': '', 'ok': True, 'source': 'import', 'wrong_count': 2},
                    attempt('2026-12-01T09:00:00', False, answer='restruant')]
        s = self.state(attempts)
        self.assertEqual(s['times'], 3)
        self.assertEqual(s['mine'], 'restruant')
        self.assertFalse(s['mastered'])

    def test_three_days_of_first_try_right_is_mastered(self):
        attempts = [attempt('2026-12-01T09:00:00', False),
                    review('2026-12-02', True), review('2026-12-03', True)]
        self.assertEqual(self.state(attempts)['progress'], 2)
        self.assertFalse(self.state(attempts)['mastered'])
        attempts.append(review('2026-12-04', True))
        self.assertTrue(self.state(attempts)['mastered'])
        self.assertFalse(self.state(attempts, days=4)['mastered'])    # 改设置立刻重算
        self.assertTrue(self.state(attempts[:-1], days=2)['mastered'])

    def test_only_the_first_answer_of_a_day_counts(self):
        # 首答错、当天后来连对两次：今天过关，但熟练进度是 0
        attempts = [attempt('2026-12-01T09:00:00', False), review('2026-12-02', True),
                    review('2026-12-05', False, 10), review('2026-12-05', True, 11), review('2026-12-05', True, 12)]
        s = self.state(attempts)
        self.assertEqual((s['progress'], s['today'], s['run'], s['today_wrongs']), (0, 'pass', 2, 1))
        self.assertEqual(self.state(attempts, streak=3)['today'], 'retry')   # 连对次数调大，又变回重练

    def test_a_skipped_day_neither_adds_nor_resets(self):
        attempts = [attempt('2026-12-01T09:00:00', False), review('2026-12-02', True), review('2026-12-05', True)]
        self.assertEqual(self.state(attempts)['progress'], 2)

    def test_wrong_anywhere_resets_and_brings_a_mastered_word_back(self):
        attempts = [attempt('2026-12-01T09:00:00', False),
                    review('2026-12-02', True), review('2026-12-03', True), review('2026-12-04', True)]
        self.assertTrue(self.state(attempts)['mastered'])
        attempts.append(attempt('2026-12-05T09:00:00', True))          # 按组听写里答对：不加也不减
        self.assertEqual(self.state(attempts)['progress'], 3)
        attempts.append(attempt('2026-12-05T09:05:00', False, mode='redo'))
        s = self.state(attempts)
        self.assertEqual((s['progress'], s['mastered'], s['times']), (0, False, 2))


class QueueTest(unittest.TestCase):
    def states(self, spec):
        """spec: {词: (错次, 今天状态)}"""
        return {k: {'times': t, 'mastered': False, 'today': today, 'run': 0} for k, (t, today) in spec.items()}

    def test_most_mistaken_words_come_first(self):
        states = self.states({'a': (1, None), 'b': (5, None), 'c': (3, None)})
        q = rv.sync_queue({}, states, SETTINGS, '2026-12-05', random.Random(1))
        self.assertEqual((q['next'], q['upcoming'], q['total'], q['passed']), ('b', 'c', 3, 0))

    def test_a_wrong_word_returns_after_the_gap(self):
        states = self.states({'a': (5, 'retry'), 'b': (4, None), 'c': (3, None), 'd': (2, None), 'e': (1, None)})
        saved = {'day': '2026-12-05', 'order': ['a', 'b', 'c', 'd', 'e'], 'due': {'a': 4}, 'step': 1, 'last': 'a', 'mode': 'times'}
        seen = []
        for _ in range(4):
            q = rv.sync_queue(saved, states, SETTINGS, '2026-12-05')
            seen.append(q['next'])
            if q['next'] != 'a':
                states[q['next']]['today'] = 'ok'
            saved['step'] += 1
        self.assertEqual(seen, ['b', 'c', 'd', 'a'])      # 隔 3 个词再出现

    def test_gap_shrinks_when_nothing_is_left_to_put_between(self):
        states = self.states({'a': (5, 'retry'), 'b': (4, 'retry')})
        saved = {'day': '2026-12-05', 'order': ['a', 'b'], 'due': {'a': 9, 'b': 12}, 'step': 2, 'last': 'a', 'mode': 'times'}
        self.assertEqual(rv.sync_queue(saved, states, SETTINGS, '2026-12-05')['next'], 'b')   # 不连着出同一个
        states['b']['today'] = 'pass'
        self.assertEqual(rv.sync_queue(saved, states, SETTINGS, '2026-12-05')['next'], 'a')   # 只剩一个时允许连着出

    def test_cap_keeps_answered_words_and_fills_up_by_priority(self):
        states = self.states({'a': (5, 'ok'), 'b': (4, None), 'c': (3, None), 'd': (2, None)})
        q = rv.sync_queue({}, states, rv.clean_settings({'cap': 2}), '2026-12-05', random.Random(1))
        self.assertEqual((q['total'], q['passed'], q['next'], q['upcoming']), (2, 1, 'b', None))

    def test_a_new_day_starts_a_new_queue_and_new_mistakes_join_the_tail(self):
        saved = {'day': '2026-12-04', 'order': ['z'], 'due': {'z': 3}, 'step': 9, 'last': 'z', 'mode': 'times'}
        states = self.states({'a': (1, None), 'b': (2, None)})
        rv.sync_queue(saved, states, SETTINGS, '2026-12-05', random.Random(1))
        self.assertEqual((saved['day'], saved['order'], saved['step'], saved['due']), ('2026-12-05', ['b', 'a'], 0, {}))
        states['c'] = {'times': 9, 'mastered': False, 'today': None, 'run': 0}
        rv.sync_queue(saved, states, SETTINGS, '2026-12-05', random.Random(1))
        self.assertEqual(saved['order'], ['b', 'a', 'c'])            # 今天新错的排队尾，不插队

    def test_mastered_words_stay_out_unless_they_were_reviewed_today(self):
        states = self.states({'a': (1, None), 'b': (2, 'ok')})
        states['a']['mastered'] = states['b']['mastered'] = True
        q = rv.sync_queue({}, states, SETTINGS, '2026-12-05')
        self.assertEqual((q['total'], q['passed'], q['next']), (1, 1, None))

    def test_gap_doubles_when_fixed_and_stays_in_range_when_random(self):
        self.assertEqual([rv.next_gap(SETTINGS, run) for run in (0, 1, 2)], [3, 6, 12])
        loose = rv.clean_settings({'gap_mode': 'random'})
        self.assertTrue(all(3 <= rv.next_gap(loose, run, random.Random(i)) <= 6 for i in range(30) for run in (0, 1)))


class SettingsTest(unittest.TestCase):
    def test_defaults_fill_in_and_bad_values_are_ignored(self):
        s = rv.clean_settings({'streak': 99, 'days': 4, 'voice': 'nope', 'ok_pause': 2})
        self.assertEqual((s['streak'], s['days'], s['voice'], s['ok_pause'], s['cap']), (2, 4, 'jiufen', 2.0, 0))

    def test_update_changes_only_what_was_sent_and_rejects_bad_values(self):
        stored = {'voice': 'youdao_uk'}
        self.assertIsNone(rv.update_settings(stored, {'streak': 3, 'cap': 150, 'unknown': 1}))
        self.assertEqual(stored, {'voice': 'youdao_uk', 'streak': 3, 'cap': 150})
        self.assertEqual(rv.update_settings(stored, {'days': 0}), '熟练天数的值不对')
        self.assertEqual(rv.update_settings(stored, {'streak': True}), '连对次数的值不对')
        self.assertEqual(rv.update_settings(stored, {'gap_min': 6, 'gap_max': 3}), '重现间隔的范围不对')
        self.assertEqual(stored, {'voice': 'youdao_uk', 'streak': 3, 'cap': 150})


class ClassifyTest(unittest.TestCase):
    def test_kinds_of_mistakes(self):
        self.assertEqual(rv.classify('restruant', ['restaurant']), 'near')
        self.assertEqual(rv.classify('carnevle', ['carnival']), 'far')
        self.assertEqual(rv.classify('pyracy', ['pirates']), 'lost')
        self.assertEqual(rv.classify('benefit', ['benefits']), 'plural')
        self.assertEqual(rv.classify('fire works', ['fireworks']), 'space')
        self.assertEqual(rv.classify('Radio Program', ['a radio program', 'radio programme']), 'near')


class HistoryTest(unittest.TestCase):
    def test_pool_flow_and_first_try_rate_by_day(self):
        attempts = {
            # 12-01 错 → 12-02、12-03、12-04 连续首答对 → 12-04 熟练 → 12-05 又错，回池
            'a': [attempt('2026-12-01T09:00:00', False, answer='restruant'), review('2026-12-02', True),
                  review('2026-12-03', True), review('2026-12-04', True),
                  attempt('2026-12-05T09:00:00', False, mode='redo', answer='restaurants')],
            # 原平台错过，本站 12-03 首答错再答对
            'b': [{'at': '2026-11-15 20:45:10', 'answer': '', 'ok': False, 'source': 'import', 'wrong_count': 1},
                  review('2026-12-03', False, 10), review('2026-12-03', True, 11)],
            'c': [attempt('2026-12-01T09:00:30', True)],     # 没错过，不在池里
        }
        rows = rv.history(attempts, SETTINGS, '2026-12-05', lambda key: ['restaurant'])
        self.assertEqual([r['day'] for r in rows], ['2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-05'])
        self.assertEqual([r['pool'] for r in rows], [[2, 0, 0, 0], [1, 1, 0, 0], [1, 0, 1, 0], [1, 0, 0, 1], [2, 0, 0, 0]])
        self.assertEqual([(r['new'], r['back'], r['out']) for r in rows], [(1, 0, 0), (0, 0, 0), (0, 0, 0), (0, 0, 1), (0, 1, 0)])
        self.assertEqual([(r['first'], r['first_ok'], r['retry'], r['group']) for r in rows],
                         [(0, 0, 0, 2), (1, 1, 0, 0), (2, 1, 1, 0), (1, 1, 0, 0), (0, 0, 0, 1)])
        self.assertEqual(rows[0]['kinds'], {'near': 1})
        self.assertEqual(rows[4]['kinds'], {'plural': 1})
        self.assertEqual(rows[0]['secs'], 30)

    def test_forecast_needs_three_full_review_days_and_a_shrinking_pool(self):
        day = lambda d, todo, first=5: {'day': d, 'pool': [todo, 0, 0, 9], 'first': first}   # noqa: E731
        rows = [day('2026-12-01', 400), day('2026-12-02', 340), day('2026-12-03', 280), day('2026-12-04', 220), day('2026-12-05', 200)]
        self.assertEqual(rv.forecast(rows, '2026-12-05'), 4)        # 每天少 60，还剩 200
        self.assertIsNone(rv.forecast(rows[1:], '2026-12-05'))      # 完整的日子不够
        self.assertIsNone(rv.forecast([dict(r, pool=[300, 0, 0, 0]) for r in rows], '2026-12-05'))   # 没在变小


def word(w, category='regular', gloss='n. 词'):
    return {'key': f'regular:{w}', 'word': w, 'accepted': [w], 'gloss': gloss, 'hint': None,
            'category': category, 'parts': ['1'], 'letter': w[0].upper(),
            'audio_src': f'https://static.9fnnn.com/a/{w}.mp3'}


class ReviewApiTest(AppTestBase):
    WORDS = ['apple', 'banana', 'cherry', 'damson', 'elder', 'fig']

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {'DICTATION_MORPH_LLM': 'off'})
        env.start()
        self.addCleanup(env.stop)
        self.write_json(os.path.join(ld.LISTENING_DICTATION_DIR, 'words.json'),
                        {'version': 1, 'words': [word(w) for w in self.WORDS]})
        self.now = datetime(2026, 12, 1, 9, 0, 0)
        self._patch(ld, '_clock', lambda: self.now)

    def tick(self, seconds=5):
        self.now += timedelta(seconds=seconds)

    def get(self, url):
        r = self.client.get(url, headers=self.auth())
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()

    def post(self, url, body=None):
        return self.client.post(url, headers=self.auth(), json=body or {})

    def put(self, body):
        return self.client.put('/api/listening_dictation/settings', headers=self.auth(), json=body)

    def dictate_group(self, wrong=()):
        """按组听写一轮，wrong 里的词写错。"""
        s = self.post('/api/listening_dictation/session', {'group': 'part-1:1', 'restart': True}).get_json()['session']
        for w in s['words']:
            self.tick()
            r = self.post(f"/api/listening_dictation/session/{s['id']}/answer",
                          {'key': w['key'], 'answer': 'zzz' if w['word'] in wrong else w['word']})
            self.assertEqual(r.status_code, 200, r.get_json())
        return s

    def next_word(self):
        return self.get('/api/listening_dictation/review/next')

    def answer(self, state, right):
        self.tick()
        w = state['next']
        r = self.post('/api/listening_dictation/review/answer', {'key': w['key'], 'answer': w['word'] if right else 'zzz'})
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()

    def review_all(self, wrong_first=()):
        """把今天的队列做完：wrong_first 里的词首答写错，之后都写对。返回出题顺序。"""
        seen, failed = [], set()
        state = self.next_word()
        while state['next']:
            name = state['next']['word']
            seen.append(name)
            right = not (name in wrong_first and name not in failed)
            failed.add(name)
            state = self.answer(state, right)
        return seen

    def test_a_mistake_joins_the_pool_at_once(self):
        self.assertEqual(self.get('/api/listening_dictation/review')['counts'], {'todo': 0, 'mastered': 0, 'all': 0})
        s = self.post('/api/listening_dictation/session', {'group': 'part-1:1'}).get_json()['session']
        first = s['words'][0]
        self.post(f"/api/listening_dictation/session/{s['id']}/answer", {'key': first['key'], 'answer': 'zzz'})
        data = self.get('/api/listening_dictation/review')            # 这一轮还没听完，错的那个已经在池里
        self.assertEqual(data['counts'], {'todo': 1, 'mastered': 0, 'all': 1})
        self.assertEqual((data['today']['total'], data['today']['left']), (1, 1))
        row = data['rows'][0]
        self.assertEqual((row['word'], row['times'], row['progress'], row['today'], row['mine'], row['right']),
                         (first['word'], 1, 0, None, 'zzz', first['word']))
        home = self.get('/api/listening_dictation/overview')
        self.assertEqual((home['stats']['wrong_pool'], home['review']['left']), (1, 1))
        # 取消这一轮：这一轮的错跟着撤销，词退出错词池
        self.post(f"/api/listening_dictation/session/{s['id']}/cancel")
        self.assertEqual(self.get('/api/listening_dictation/review')['counts']['all'], 0)

    def test_a_wrong_word_comes_back_until_right_twice_in_a_row(self):
        self.dictate_group(wrong=self.WORDS)
        state = self.next_word()
        self.assertEqual((state['today']['total'], state['today']['passed']), (6, 0))
        self.assertIsNone(state['next']['retry'])
        first = state['next']['word']
        after = self.answer(state, right=False)
        self.assertEqual((after['result']['ok'], after['result']['status'], after['result']['retry']),
                         (False, 'retry', {'need': 2, 'have': 0}))
        self.assertEqual(after['result']['closest'], first)
        seen = []
        state = after
        for _ in range(3):                                           # 隔 3 个别的词
            seen.append(state['next']['word'])
            state = self.answer(state, right=True)
        self.assertNotIn(first, seen)
        self.assertEqual((state['next']['word'], state['next']['retry']), (first, {'need': 2, 'have': 0}))
        state = self.answer(state, right=True)                       # 连对 1 次，还要再来
        self.assertEqual((state['result']['status'], state['result']['retry']), ('retry', {'need': 2, 'have': 1}))
        self.assertEqual(state['today']['passed'], 3)
        order = self.review_all()
        self.assertIn(first, order)
        done = self.next_word()
        self.assertIsNone(done['next'])
        self.assertEqual((done['today']['passed'], done['today']['left'], done['today']['done']), (6, 0, True))
        self.assertEqual((done['today']['first_total'], done['today']['first_ok'], done['today']['rate']), (6, 5, 83))
        self.assertEqual(self.post('/api/listening_dictation/review/answer', {'key': 'x', 'answer': 'y'}).status_code, 409)

    def test_answer_must_be_for_the_word_that_is_up(self):
        self.dictate_group(wrong=['apple', 'banana'])
        state = self.next_word()
        other = 'regular:banana' if state['next']['word'] == 'apple' else 'regular:apple'
        self.assertEqual(self.post('/api/listening_dictation/review/answer', {'key': other, 'answer': 'x'}).status_code, 409)
        self.assertEqual(self.post('/api/listening_dictation/review/answer', {'key': state['next']['key'], 'answer': ' '}).status_code, 400)

    def test_three_days_of_first_try_right_and_the_word_is_gone(self):
        self.dictate_group(wrong=['apple', 'banana'])
        for day in (1, 2):
            self.now = datetime(2026, 12, day, 20, 0, 0)
            self.assertEqual(sorted(self.review_all()), ['apple', 'banana'])
        self.now = datetime(2026, 12, 3, 20, 0, 0)
        self.assertEqual(self.review_all(wrong_first=['banana']).count('banana'), 3)   # 错 1 次 + 连对 2 次
        data = self.get('/api/listening_dictation/review')
        rows = {r['word']: r for r in data['rows']}
        self.assertEqual(data['counts'], {'todo': 1, 'mastered': 1, 'all': 2})
        self.assertEqual((rows['apple']['mastered'], rows['apple']['progress'], rows['apple']['today']), (True, 3, 'ok'))
        self.assertEqual((rows['banana']['mastered'], rows['banana']['progress'], rows['banana']['today'], rows['banana']['times']),
                         (False, 0, 'pass', 2))
        self.assertEqual(data['today']['new_mastered'], 1)
        summary = self.get('/api/listening_dictation/review/summary')
        self.assertEqual((summary['last_rate'], summary['reset'], summary['tomorrow']), (100, 1, 1))
        self.assertEqual([(t['word'], t['wrongs'], t['answers']) for t in summary['top']], [('banana', 1, ['zzz'])])
        # 第二天只剩 banana；凌晨 3 点还算前一天
        self.now = datetime(2026, 12, 4, 3, 0, 0)
        self.assertIsNone(self.next_word()['next'])
        self.now = datetime(2026, 12, 4, 9, 0, 0)
        state = self.next_word()
        self.assertEqual((state['next']['word'], state['today']['total']), ('banana', 1))
        # 熟练的词在按组听写里又写错：回到错词池
        self.dictate_group(wrong=['apple'])
        self.assertEqual(self.get('/api/listening_dictation/review')['counts'], {'todo': 2, 'mastered': 0, 'all': 2})

    def test_settings_apply_at_once(self):
        self.assertEqual(self.get('/api/listening_dictation/settings')['settings'], rv.DEFAULTS)
        self.dictate_group(wrong=self.WORDS)
        state = self.next_word()
        first = state['next']['word']
        state = self.answer(state, right=False)
        # 每日上限调到 2：答过的那个留着，再补 1 个
        self.assertEqual(self.put({'cap': 2}).get_json()['settings']['cap'], 2)
        state = self.next_word()
        self.assertEqual(state['today']['total'], 2)
        state = self.answer(state, right=True)
        self.assertEqual(state['next']['word'], first)               # 没有别的词可以隔开了
        # 连对次数调成 1：再对一次就过关
        self.put({'streak': 1})
        state = self.answer(self.next_word(), right=True)
        self.assertEqual((state['result']['status'], state['today']['left']), ('pass', 0))
        self.assertIsNone(state['next'])
        # 上限放开，其余的词回到今天的队列
        self.put({'cap': 0})
        self.assertEqual(self.next_word()['today']['total'], 6)
        # 熟练天数调成 1：今天首答对的那个立刻算熟练
        self.put({'days': 1})
        self.assertEqual(self.get('/api/listening_dictation/review')['counts']['mastered'], 1)
        self.assertEqual(self.put({'days': 9}).status_code, 400)
        self.assertEqual(self.put({'voice': 'youdao_us'}).get_json()['settings']['voice'], 'youdao_us')

    def test_review_does_not_touch_group_progress(self):
        self.dictate_group(wrong=['apple'])
        before = self.get('/api/listening_dictation/overview')
        self.review_all()
        after = self.get('/api/listening_dictation/overview')
        group = lambda o: o['dims'][0]['sets'][0]['groups'][0]       # noqa: E731
        self.assertEqual((group(after)['done'], group(after)['right'], group(after)['best']),
                         (group(before)['done'], group(before)['right'], group(before)['best']))
        self.assertEqual(after['stats']['accuracy'], before['stats']['accuracy'])
        self.assertEqual(after['stats']['today'], before['stats']['today'] + 1)
        self.assertEqual((after['review']['total'], after['review']['left'], after['review']['done']), (1, 0, True))

    def test_stats_cover_every_day_and_the_chosen_range(self):
        self.dictate_group(wrong=['apple', 'banana'])
        for day in (1, 2, 3):
            self.now = datetime(2026, 12, day, 20, 0, 0)
            self.review_all()
        self.now = datetime(2026, 12, 10, 9, 0, 0)
        data = self.get('/api/listening_dictation/review/stats?range=all')
        self.assertEqual((len(data['days']), data['days'][0]['day'], data['days'][-1]['day']), (10, '2026-12-01', '2026-12-10'))
        self.assertEqual((data['need'], data['review_from'], data['counts']['mastered']), (3, '2026-12-01', 2))
        self.assertEqual([d['pool'] for d in data['days'][:4]], [[0, 2, 0, 0], [0, 0, 2, 0], [0, 0, 0, 2], [0, 0, 0, 2]])
        self.assertEqual((data['days'][2]['out'], data['days'][0]['new'], data['days'][0]['group']), (2, 2, 6))
        self.assertEqual(data['times'][0], {'label': '1', 'todo': 0, 'mastered': 2})
        self.assertEqual({k['id']: k['count'] for k in data['kinds']}['lost'], 2)
        self.assertEqual(len(self.get('/api/listening_dictation/review/stats?range=7')['days']), 7)

    def test_one_word_lookup_and_page_is_public(self):
        w = self.get('/api/listening_dictation/word?key=regular:apple')['word']
        self.assertEqual((w['word'], w['accepted']), ('apple', ['apple']))
        self.assertEqual(self.client.get('/api/listening_dictation/word?key=nope', headers=self.auth()).status_code, 404)
        self.assertEqual(self.client.get('/api/listening_dictation/review').status_code, 401)
        page = self.client.get('/listening_review/dictation/review')
        self.assertEqual(page.status_code, 200)
        page.close()


if __name__ == '__main__':
    unittest.main()
