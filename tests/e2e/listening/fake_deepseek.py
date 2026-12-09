"""沙盒里假装是 DeepSeek 官方接口（/chat/completions），给三击查词和题目译文的浏览器检查用，不花钱。

- 查词（提示词里有「单词或短语：」）：回 {"meaning": "e2e 释义 <词>"}；词里带 fail 的回 500，带 slow 的等 1.5 秒
- 题目译文（「请翻译下面这些条目」）：每条回 「译：<英文>」，[题号] 原样留着；等 0.8 秒，好看「生成中」
用法: python3 fake_deepseek.py [端口，默认 5098]；serve.sh 带 LR_FAKE_DEEPSEEK=<端口> 起服务就会连它。
"""
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, content):
        body = json.dumps({'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]}, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
        user = next((m['content'] for m in req.get('messages', []) if m.get('role') == 'user'), '')
        m = re.search(r'单词或短语：(.*)', user)
        if m:
            word = m.group(1).strip()
            if 'fail' in word:
                self.send_response(500)
                self.end_headers()
                return
            if 'slow' in word:
                time.sleep(1.5)
            self.reply(200, json.dumps({'meaning': f'e2e 释义 {word}'}, ensure_ascii=False))
            return
        if '请翻译下面这些条目' in user:
            time.sleep(0.8)
            items = json.loads(user.split('\n', 1)[1])
            self.reply(200, json.dumps({'items': [{'id': it['id'], 'zh': '译：' + it['en']} for it in items]}, ensure_ascii=False))
            return
        self.reply(200, '{}')


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5098
    ThreadingHTTPServer(('127.0.0.1', port), Handler).serve_forever()
