"""ASR 幻觉过滤 + 截断判定回归测试（纯函数，不跑模型）。

用法：python tests/test_asr_filter.py
"""
from __future__ import annotations

import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from adapters.asr_whisper import _hallucination_reason, _normalize_hotwords   # noqa: E402
from voice.loop import _looks_incomplete, _should_clarify   # noqa: E402

OK = "\033[32mok\033[0m"
NO = "\033[31mFAIL\033[0m"


def judge(text: str, dur: float, logprob: float = -0.2, no_speech: float = 0.1) -> str:
    return _hallucination_reason(text, dur, logprob, no_speech,
                                 no_speech_limit=0.6, logprob_limit=-1.0)


CASES = [
    # (说明, 文本, 时长, 期望: ""=放行 / 非空=丢弃)
    ("正常一句", "帮我看下北京明天天气怎么样", 3.0, ""),
    ("正常短句", "你叫什么名字", 1.2, ""),
    ("字幕套话", "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目", 4.0, "phrase"),
    ("字幕来源", "字幕由 Amara.org 社区提供", 2.0, "phrase"),
    ("语速不可能", "腾讯控股 南山铝业 量子计算 股价 天气 上海 北京 成都 深圳 天气 上海", 0.8, "too_fast"),
    ("重复循环", "腾讯控股腾讯控股腾讯控股腾讯控股腾讯控股", 3.0, "repeat_loop"),
    ("低字符唯一率", "的了吗呢的了吗呢的了吗呢的了吗呢", 3.0, "repeat_loop"),
    ("静音幻觉", "谢谢大家", 1.0, "silence"),
    ("空文本", "   ", 1.0, "empty"),
]


def main() -> int:
    passed = 0
    for desc, text, dur, expect in CASES:
        kwargs = {}
        if desc == "静音幻觉":
            kwargs = {"logprob": -0.95, "no_speech": 0.9}
        elif desc == "低字符唯一率":
            kwargs = {"logprob": -0.3}
        got = judge(text, dur, **kwargs)
        # 期望 "" 表示放行；非空只校验前缀类别
        ok = (got == "") if expect == "" else got.startswith(expect)
        print(f"  [{OK if ok else NO}] {desc}: 判定={got or '放行'}")
        passed += 1 if ok else 0

    # 截断判定直接调产品函数（以前这里抄了一份规则，容易和代码漂移）
    TRUNC = [
        ("极端截断「文件」说了 2.5s", "文件", 2.5, True),
        ("实测样本「继续播报。」有效语音 1.2s，不应误报", "继续播报。", 1.2, False),
        ("句号收尾的短句不判截断", "继续播报。", 2.0, False),
        ("正常一句", "帮我看下北京明天的天气。", 2.2, False),
        ("很短但正常", "好", 0.6, False),
        ("长句慢说也不算截断", "我 觉得 这 个 事情 我们 还是 再 想想 吧", 4.0, False),
    ]
    for desc, text, dur, expect in TRUNC:
        got = _should_clarify(text, dur)
        ok = got == expect
        print(f"  [{OK if ok else NO}] 截断判定 {desc}: {got}")
        passed += 1 if ok else 0

    # 语义续说：哪些 ASR 结果看起来"没说完"
    INCOMPLETE = [
        ("逗号结尾", "帮我查一下腾讯控股，", True),
        ("吊在连接词上", "然后", True),
        ("长句无句末标点", "检查C旁文件加下面分享给你的这个", True),
        ("省略号", "我想说的是……", True),
        ("句号收尾", "打开电脑C盘。", False),
        ("问号收尾", "现在黄金多少钱？", False),
        ("短命令无标点", "继续播报", False),
        ("英文完整句", "What is the weather today?", False),
        ("空文本", "", False),
    ]
    for desc, text, expect in INCOMPLETE:
        got = _looks_incomplete(text)
        ok = got == expect
        print(f"  [{OK if ok else NO}] 续说判定 {desc}: {got}")
        passed += 1 if ok else 0

    # hotwords 归一化（列表/字符串/空）
    HW = [
        ("列表拼成一段", ["黄金", "每盎司", "现货"], "黄金，每盎司，现货"),
        ("单个字符串原样", "黄金 每盎司", "黄金 每盎司"),
        ("空列表为 None", [], None),
        ("空白为 None", "   ", None),
    ]
    for desc, raw, expect in HW:
        got = _normalize_hotwords(raw)
        ok = got == expect
        print(f"  [{OK if ok else NO}] hotwords {desc}: {got!r}")
        passed += 1 if ok else 0

    total = len(CASES) + len(TRUNC) + len(INCOMPLETE) + len(HW)
    print(f"\n{passed}/{total} 项通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
