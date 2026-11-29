"""模型回复里取 JSON（core.parse_llm_json），以及精读导入的逐句翻译在回复解析不出时怎么兜底。

2026-11-29 线上导入九分阅读两次都报「翻译没成功：Expecting value: line 1 column 1 (char 0)」：
接口本身是好的，是模型回复开头不是 JSON（WildAPI 的 Gemini 不理 responseMimeType，几乎每次都套 ```json 围栏，
原来只认「整段正好是一个围栏」）。现在：围栏、开场白、围栏后多一句都能取出 JSON；
真取不出来的一批先重试，再对半拆开，拆到单条还不行就留空——整次导入不再因此失败。

模型调用换成桩，不调付费接口；条目内容都是编的。
"""

import unittest

from core import parse_llm_json


class ParseLlmJsonTest(unittest.TestCase):
    OBJ = {"items": [{"id": "s0", "zh": "风筝最早用于传信号。"}]}
    BODY = '{"items": [{"id": "s0", "zh": "风筝最早用于传信号。"}]}'

    def test_plain_json(self):
        self.assertEqual(parse_llm_json(self.BODY), self.OBJ)
        self.assertEqual(parse_llm_json('  [1, 2]\n'), [1, 2])

    def test_fenced_variants(self):
        for text in [
            f"```json\n{self.BODY}\n```",
            f"```JSON\n{self.BODY}\n```",
            f"```\n{self.BODY}\n```",
            f"``` json\n{self.BODY}```",
            f"```json\n{self.BODY}\n```\n以上是全部译文。",
            f"下面是译文：\n```json\n{self.BODY}\n```",
        ]:
            with self.subTest(text=text[:20]):
                self.assertEqual(parse_llm_json(text), self.OBJ)

    def test_prose_around_bare_json(self):
        self.assertEqual(parse_llm_json(f"好的，译文如下：\n{self.BODY}\n希望有帮助。"), self.OBJ)

    def test_braces_inside_strings_are_fine(self):
        body = '{"items": [{"id": "s1", "zh": "括号 {不是} 结构 ```也不是```"}]}'
        self.assertEqual(parse_llm_json(f"```json\n{body}\n```")["items"][0]["zh"], "括号 {不是} 结构 ```也不是```")

    def test_not_json_raises_value_error_with_reply_head(self):
        for text in ["", "抱歉，我无法完成。", "```json\n{\"items\": [{\"id\": \"s0\", \"zh\": \"截断了"]:
            with self.subTest(text=text[:10]):
                with self.assertRaises(ValueError) as cm:
                    parse_llm_json(text)
                self.assertIn("回复不是 JSON", str(cm.exception))


class TranslateBatchFallbackTest(unittest.TestCase):
    def setUp(self):
        from routers import intensive_reading as R
        self.R = R
        self.calls = []
        self.replies = []          # 依次返回；用完后按 self.default 回
        self.default = None
        orig = R.call_gemini_llm

        def fake(cfg, messages):
            ids = [line.split('"id": "')[1].split('"')[0] for line in messages[1]["content"].split("{") if '"id": "' in line]
            self.calls.append(ids)
            reply = self.replies.pop(0) if self.replies else self.default
            if isinstance(reply, Exception):
                raise reply
            return reply(ids) if callable(reply) else reply
        R.call_gemini_llm = fake
        self.addCleanup(setattr, R, "call_gemini_llm", orig)
        self.cfg = {"system_prompt": "s", "user_prompt": "{items_json}"}
        self.batch = [{"id": f"s{i}", "en": f"Sentence {i}."} for i in range(4)]

    @staticmethod
    def good(ids, fence=True):
        body = '{"items": [' + ", ".join(f'{{"id": "{i}", "zh": "译{i}"}}' for i in ids) + "]}"
        return f"```json\n{body}\n```\n" if fence else body

    def test_fenced_reply_with_trailing_note_is_used(self):
        self.default = lambda ids: self.good(ids) + "（以上为译文）"
        got, err = self.R._translate_batch(self.cfg, self.batch)
        self.assertIsNone(err)
        self.assertEqual(got, {f"s{i}": f"译s{i}" for i in range(4)})
        self.assertEqual(len(self.calls), 1)

    def test_unparseable_reply_is_retried_once(self):
        self.replies = ["抱歉"]
        self.default = self.good
        got, err = self.R._translate_batch(self.cfg, self.batch)
        self.assertIsNone(err)
        self.assertEqual(len(got), 4)
        self.assertEqual(len(self.calls), 2)

    def test_still_unparseable_splits_and_leaves_only_bad_item_empty(self):
        # s2 这一条怎么都翻不出来：整批和含它的半批都回非 JSON，其余照常
        self.default = lambda ids: "抱歉，无法翻译。" if "s2" in ids else self.good(ids)
        with self.assertLogs(level="WARNING") as logs:
            got, err = self.R._translate_batch(self.cfg, self.batch)
        self.assertIsNone(err)
        self.assertEqual(got, {"s0": "译s0", "s1": "译s1", "s3": "译s3"})
        self.assertTrue(any("回复不是 JSON" in m and "抱歉" in m for m in logs.output), logs.output)
        self.assertLessEqual(len(self.calls), 6)

    def test_api_error_still_fails_the_batch(self):
        self.replies = [RuntimeError("HTTP 503")]
        got, err = self.R._translate_batch(self.cfg, self.batch)
        self.assertIsNone(got)
        self.assertIn("503", err)

    def test_translate_items_no_longer_fails_on_unparseable_reply(self):
        """端到端：_translate_items 分批并发；有一批回了非 JSON，整体不报错，漏的条目留空。"""
        cfg = {"system_prompt": "s", "user_prompt": "{items_json}", "batch_size": 4, "batch_concurrency": 1}
        orig_load, orig_env = self.R.load_prompt, self.R.os.getenv
        self.R.load_prompt = lambda name: cfg
        self.R.os.getenv = lambda k, d=None: "test-key" if k == "WILDAPI_API_KEY" else orig_env(k, d)
        self.addCleanup(setattr, self.R, "load_prompt", orig_load)
        self.addCleanup(setattr, self.R.os, "getenv", orig_env)
        items = [{"id": f"s{i}", "en": f"Sentence {i}."} for i in range(8)]
        self.default = lambda ids: "Expecting nothing" if "s5" in ids else self.good(ids)
        zh, err = self.R._translate_items(items)
        self.assertIsNone(err)
        self.assertEqual(sorted(zh), [f"s{i}" for i in range(8) if i != 5])


if __name__ == "__main__":
    unittest.main()
