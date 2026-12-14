"""ASR 幻觉过滤 + 截断判定回归测试（纯函数，不跑模型）。

用法：python tests/test_asr_filter.py
"""
from __future__ import annotations

import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from adapters.asr_whisper import _hallucination_reason   # noqa: E402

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

    # 截断判定（与 voice/loop.py 的规则保持一致）
    def is_truncated(text: str, dur: float) -> bool:
        compact = re.sub(r"[\s，。！？,.!?；;：:、]", "", text)
        return (dur >= 1.8 and len(compact) <= 12
                and len(compact) / max(dur, 0.1) < 2.5)

    TRUNC = [
        ("极端截断「以才可以。」", "以才可以。", 2.0, True),
        ("实测样本「怎么样才可以。」语速正常，交给续说机制处理", "怎么样才可以。", 1.8, False),
        ("正常一句", "帮我看下北京明天的天气", 2.2, False),
        ("很短但正常", "好", 0.6, False),
        ("长句慢说也不算截断", "我 觉得 这 个 事情 我们 还是 再 想想 吧", 4.0, False),
    ]
    for desc, text, dur, expect in TRUNC:
        got = is_truncated(text, dur)
        ok = got == expect
        print(f"  [{OK if ok else NO}] 截断判定 {desc}: {got}")
        passed += 1 if ok else 0

    total = len(CASES) + len(TRUNC)
    print(f"\n{passed}/{total} 项通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
