# 雅思学习 🚀

一个综合性、AI 驱动的英语与雅思学习一站式 Web 平台。本项目将口语练习、文章精读、AI 音频转文本 (ASR) 以及自动化的写作逻辑链训练深度整合，构建了一个完整的语言学习生态系统。

## 🌟 核心功能模块

系统经过架构升级，目前由 10 个核心业务模块组成：

1. **🎤 口语练习 (speaking)**: 提供口语练习界面，集成 TTS 音频生成与文件管理功能。
2. **🎧 口语合集播放 (speaking_playlist)**: 自动化生成各个话题的音频与字幕合集，提供沉浸式听力环境。
3. **📖 阅读真题 (reading)**: 包含剑桥雅思真题目录检索、HTML 内嵌全屏预览及 PDF 下载功能。
4. **🔍 文章精读 (intensive_reading)**: 支持提交长文，提供词汇高亮、悬停释义添加，以及段落级别的音频合成。九分学长导入的文章右边是题目栏（和原文之间的分割条可以拖动调宽度），题目里的词也能划线写释义，和原文的词一起进「本文词汇」和词汇汇总。电脑上三击一个词（原文、题目都行）直接标好：按这句话的语境让 AI 写一行「词性. 语境义；近义」的释义并存成高亮；手机上在写释义的面板里点「AI 释义」。提示词和模型在 `prompts/intensive_lookup.yaml`（默认 deepseek-flash，取不到就退回 gemini-3.8-flash）。
5. **💬 学习交流小天地 (community)**: 留言板系统，供用户分享学习心得、交流音频与精读文章，内置词汇挑战与排行系统。
6. **📚 单词本 (vocabulary)**: 按听、说、读、写分类管理词汇，支持发音播放、CSV 批量导入以及后台音频队列自动处理。
7. **💡 学习技巧 (study_tips)**: 专项记录词汇替换（同义词/上下义词）以及各科做题技巧。
8. **🎙️ 音频转文本 (asr_transcription)**: 支持上传音频文件，调用底层 AI 模型生成高精度的文本内容。
9. **✍️ 写作逻辑链训练 (writing_logic)**: 解析 Markdown 格式的逻辑链语料，提供单句翻译实战交互，并接入大语言模型 (LLM) 进行多维度智能批改。
10. **🎧 听力精听复习 (listening_review)**: 上传音频或导入九分学长 JSON，逐句字幕 + 译文精听，记生词 / 笔记 / 听错原因；导入的篇有「错题标注 | 显示答案 | 重新作答」三档。和精读一样，电脑上三击一个词（原文、题目都行）让 AI 按语境写释义、直接记进本篇生词，手机上长按选词点「AI 释义」（`prompts/listening_lookup.yaml`）；题干、选项、选项框、笔记 / 表格每一行下面有中文译文，第一次打开某篇时自动补上并存进 `exam.json` 的 `question_zh`（`prompts/listening_question_translate.yaml`）。两个都用 deepseek-flash，取不到就退回 gemini-3.8-flash。导入时粘贴的 JSON 原样存在 `listening_review/_jiufen_source/`。

## 🏗️ 架构与技术栈

* **后端**: Python 3, Flask (基于 Blueprint 进行模块化重构)
* **前端**: HTML5, CSS3, Vanilla JS (Jinja2 模板渲染)
* **包管理**: uv (使用 pyproject.toml / uv.lock 进行极速依赖管理)
* **数据存储**: 基于 JSON 和本地扁平化文件系统，实现轻量级、高便携的数据持久化。
* **AI 集成**: 大语言模型 (LLM) 文本纠错与生成、TTS (文字转语音) 以及 ASR (自动语音识别) 接口联动。

### 📂 目录结构

项目近期从单体架构全面升级为高可维护的 Blueprint 模块化架构：

    .
    ├── app.py                  # 轻量级应用主入口
    ├── core.py                 # 全局公共依赖、认证逻辑与核心工具函数
    ├── routers/                # 按业务领域严格划分的 Flask Blueprints
    │   ├── auth.py
    │   ├── speaking.py
    │   ├── ... (其他业务模块)
    │   └── writing_logic.py
    ├── templates/              # Jinja2 HTML 模板目录
    ├── static/                 # CSS, JS 及静态资源库
    ├── pyproject.toml          # 现代 Python 包管理配置
    ├── uv.lock                 # 依赖锁定文件
    └── [各类数据目录]          # 如 user_data, vocab_audio, writing_correction 等

## 🚀 快速开始

### 环境准备

本项目采用极速的 `uv` 作为包管理工具。请确保已在系统中安装 `uv`：

    pip install uv

### 安装步骤

1. 克隆项目并进入根目录：

    cd ielts-speaking-audiogen

2. 使用 `uv` 自动同步依赖并创建虚拟环境：

    uv sync

### 配置说明

请确保正确配置了相关的 API 密钥（例如 OpenAI 或其他 ASR 服务的 Token）。检查并配置根目录下的 `tokens.json` 和 `users.json` 以完成本地认证和鉴权环境的搭建。

### 运行应用

启动 Flask 开发服务器：

    uv run app.py

应用启动后，可通过浏览器访问 `http://0.0.0.0:5001`。

*注：单词本的发音直接在浏览器里播放有道词典的音频，启动时不再开后台线程去生成 TTS 音频（2026-10-31 起）。精读划词、词汇汇总也一样（2026-11-03 起）：划词时不再生成、存储 TTS 发音，点的时候先取有道的，有道没有的词才退回以前存过的 `/vocab_audio/<文章>/<词>`。词汇汇总的挑战也不再给每局单独生成发音。*

## 🎨 设计稿（在线画布）

页面样式都先画在 claude.ai 的设计画布上。**改样式时先改画布，再改代码**，改完让画布和线上保持一致。每个页面文件的第一行注释里也写了它对应的画布。

| 页面 | 设计稿 | 代码 |
|---|---|---|
| 全站令牌、导航栏、通用组件 | [IELTS Lab 设计系统](https://claude.ai/artifact/7P4rmuAtB389e4FDcYLFMC) | `static/theme.css` 顶部（令牌，每页都有）、`static/plain.css`（组件）、`static/app-shell.js`（导航栏） |
| 首页 | [首页 · 改版](https://claude.ai/artifact/WmSUNPMJpDoLx7dtMiMN4F) | `templates/modules.html`，数据来自 `routers/home.py` 的 `/api/home` |
| 口语音频库 | [口语 TTS 工作台 · 界面重设计](https://claude.ai/artifact/XiNrNwwwy5XGbSh19iK8Wk) | `templates/speaking.html` |
| 写作逻辑训练 | [写作逻辑训练 · 当前线上样式](https://claude.ai/artifact/HRkUGCw4bpjoub42N6MYFt) | `templates/writing_practice.html` |
| 听力精听复习、听力笔记本 | [听力精听复习 · 改版](https://claude.ai/artifact/C9L5fr3bpG1fbo7LPVb9JB) | `templates/listening.html`、`templates/listening_notes.html`、`static/listening.css` |
| 单词本 | [单词本 · 改版](https://claude.ai/artifact/DdH1UvUcm5uZREciG59yuK) | `templates/vocabulary.html` |
| 学习技巧 | [学习技巧 · 改版](https://claude.ai/artifact/JBZLPZnqnFwX6HmFybiBt4) | `templates/study_techniques.html` |
| 学习交流小天地 | [学习交流小天地 · 改版](https://claude.ai/artifact/K2TS66ABkrU6WCRkdvsrhM) | `templates/message_board.html` |
| 登录、词汇汇总（含词汇挑战的四个弹窗） | [登录 · 词汇汇总 · 改版](https://claude.ai/artifact/MhSvUwJm3kfprXehaKM2nu) | `templates/login.html`、`templates/vocab_summary.html` |

* **文章精读**（`templates/intensive.html`）和**添加文章**（`templates/intensive_new.html`）没有单独的画布，照着设计系统和写作页的样式写。
* 合集播放（`/combined`）和 Reading 真题（`/reading`）不在首页和导航栏放入口，网址照常能开。

只作历史参考、不再跟着改的画布：

* [写作逻辑训练 · 课堂 Focus 全站设计](https://claude.ai/artifact/6bz4MnRnVDdJQDmToRi4hA)：2026-09 写作改版用的设计稿（暖色、衬线标题）。10-16 写作页改成朴素风格后，它已经和线上对不上了。
* [手机端顶部导航 · 修复设计](https://claude.ai/artifact/ArscsPoWd3qkckiBX174Gr)：2026-09-19 手机导航面板的设计（提交 `d4fa7b5`）。导航栏现在的样式以设计系统为准。

这些画布都是私有的，只有作者的 claude.ai 账号能打开。

### 手机端（2026-11）

宽度 ≤ 820px 的屏幕（手机、竖着拿的平板）和横着拿的手机（高 ≤ 540px 的触摸屏）用单独的手机布局，电脑和 iPad 的样子完全不变。CSS 里写 `@media (max-width: 820px), (max-height: 540px) and (pointer: coarse)`，脚本里用 `static/theme.js` 的 `IELTSPhone.mq`。各页面共用的约定写在 `static/theme.css` 末尾「手机端公共约定」一节：

* 导航栏仍是顶部的「模块 ▾」菜单，屏幕底部留给本页的主操作（播放条、提交、添加）。固定在底部的条要让开 Home 条（`env(safe-area-inset-bottom)`），并把自己的高度写进 `--ui-bottom-bar-h`，提示条会浮在它上面。
* `.ui-dialog` 在手机上是从底部升起的面板；返回手势先关最上面的面板 / 全屏页，再离开页面。
* iOS 点小字号输入框会整页放大，`static/theme.js` 统一处理了，页面里不用为这个改字号。
* 横屏（矮屏）再收紧一点：全站导航跟着页面滚走、弹窗只滚中间、播放条一行，见 `theme.css` / `plain.css` 末尾和各页样式表里「横着拿的手机」一段。
* 每个页面的手机检查在 `tests/e2e/<模块>/` 里（Safari 内核 390×844、Chrome 360×780），横屏的检查在 `tests/e2e/landscape/`。

各页面的浏览器测试和造假数据的脚本在 `tests/e2e/`，跑法见那里的 README。

## 🛠️ 近期重构纪要 (v2.0)

本项目近期完成了一次重大的架构解耦。原本高达 5400 多行的单体巨石文件 `app.py` 被安全、平滑地拆分为 10 个独立的 Flask Blueprints (`routers/`)。

* **前端零侵入**: 重构过程中未修改任何 HTML 模板或前端逻辑，所有 API 路由路径保持 100% 向后兼容。
* **状态解耦**: 所有的共享配置、鉴权装饰器和全局工具类被成功抽离至 `core.py`，彻底消除了模块间的循环导入风险。

---
*Built with ❤️ for better IELTS preparation.*