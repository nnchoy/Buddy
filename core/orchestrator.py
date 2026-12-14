"""任务编排器：全系统唯一的会话与任务协调中心。

职责（实施方案 2.1 / 3.1 / 3.4）：
- 维护会话、轮次、任务 ID 与状态机；
- 决定调用哪个插件（LLM、工具）；
- 管理取消、超时、失败与"迟到结果拒绝"；
- 作为单一事实来源，插件不得绕过它写对话历史。

关键不变量：
    同一会话同一时刻只有一个 active task；
    任何 emit 都必须先通过 _emit 的归属校验，否则丢弃。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime
from typing import Any

from .events import EventBus
from .models import (Event, EventType, InvokeContext, PluginError, Task,
                     TaskCancelled, TaskState, Turn)
from .permissions import Permissions
from .plugins import PluginRegistry
from .store import Store

logger = logging.getLogger("core.orchestrator")

MAX_TOOL_ROUNDS = 4   # 模型常需要"找 → 读"两步；3 轮实测会让它在拿到路径后被迫停

# ==================== 实时意图识别（确定性预取） ====================
# 小模型（27B + 关思考）选工具的自觉性不足：问"股价多少"会查，问"分析一下腾讯控股"
# 就凭记忆编数字。所以不靠模型自觉——识别出实时意图就直接把工具跑掉，把结果塞给它。
_RE_WEATHER = re.compile(r"天气|气温|降[雨雪]|几度|冷不冷|热不热|带伞|雾霾|空气质量")
_RE_STOCK = re.compile(r"股价|行情|市值|收盘|开盘|涨停|跌停|涨了|跌了|涨多少|"
                       r"市盈率|成交额|报价|每股|一股")
_RE_NEWS = re.compile(r"新闻|头条|热搜|最新消息|发生了什么|近期|最近.*(?:动向|进展)|"
                      r"今天.*(?:发生|消息)|时政|政策.*最新")

_RE_CITY_STOP = re.compile(r"帮我|帮忙|给我|查一下|查下|查询|查|看看|看下|看一下|"
                           r"我想知道|告诉我|请问|问一下|一下|现在|目前|今天|明天|后天|"
                           r"的|天气|气温|怎么样|如何|冷不冷|热不热|要不要带伞|会下雨|"
                           r"下雨|多少度|几度|呢|吗|啊|吧|了")
_RE_CITY_NAME = re.compile(r"[\u4e00-\u9fa5]{2,4}")
_STOCK_STOP = re.compile(r"帮我|帮忙|给我|查一下|查下|查查看|查|看看|看下|看一下|分析一下|分析|"
                         r"研究一下|研究|说说|讲讲|现在|目前|今天|昨天|最近|实时|的|"
                         r"股价|行情|价格|市值|多少|怎么样|怎么|如何|每股|一股|报价|"
                         r"涨了|跌了|涨多少|涨|跌|了|吗|呢|啊|吧|能|能不能|可以|请|一下")
_CN_NUM_DAY = {"今天": 0, "明天": 1, "后天": 2}

# 新闻类提问直接用整句去搜，搜索引擎会返回一堆跑题页面（实测问"这两天有什么
# 科技新闻"回来的是亚马逊和知乎的工资帖），所以剥掉口语再补日期。
_RE_NEWS_STOP = re.compile(r"这两天|这几天|最近|今天|昨天|现在|有什么|有啥|什么|"
                           r"新闻|最新|消息|头条|热点|发生|帮我|帮忙|查一下|查下|"
                           r"搜一下|搜搜|看看|说说|讲讲|一下|的|了|吗|呢|啊|吧|有没有")


def _news_query(text: str) -> str:
    topic = re.sub(r"\s+", " ", _RE_NEWS_STOP.sub(" ", text)).strip(" ，。？！")
    topic = topic.strip()
    if not topic:
        topic = "今日要闻"
    elif "新闻" not in topic and "要闻" not in topic:
        topic = topic + " 新闻"
    return f"{topic} {datetime.now():%Y年%m月%d日}"


# ---------- 资料库 / 本地文件 意图识别 ----------
# "我的资料库里关于 X" 这类问题，模型在关思考模式下不会去调工具，只会回一段
# 通用废话。这类答案必须来自真实索引，所以识别到意图就直接替它查。
_RE_LIBRARY = re.compile(r"资料库|知识库|外置记忆|我之前存|我存的那|人物档案|"
                         r"股票估值工作台|auto-?motion|海报")
_RE_LIBRARY_STOP = re.compile(
    r"资料库里|资料库|知识库里|知识库|我的文档|帮我|帮忙|给我|查一下|查下|查询|查|"
    r"找一下|找找|找|搜一下|搜搜|搜|看看|看下|看一下|有没有|有什么|什么|"
    r"都有|都|全|一共|哪几|哪些|列一下|列个|列|总结|概括|"
    r"关于|那个|那份|内容|里面|里|东西|我|的|吗|呢|啊|吧|了|请")

_RE_FILE_FIND = re.compile(
    r"(?:找|搜|查|翻|打开|看看|看一下)(?:一下|下|找|一找)?[^。？！,，]{0,10}(?:文件|文件夹|目录|附件)"
    r"|(?:文件|文件夹|目录|附件)[^。？！,，]{0,8}(?:在哪|在哪个|在哪里|放哪|放到哪)")
# 文本里出现一条盘符路径（含反斜杠或正斜杠），就当作"对某个具体路径的诉求"
_RE_LOCAL_PATH = re.compile(r"[A-Za-z]:[\\/][^\s，。？！,;；、\"'`）)]*")
_RE_OPEN_VERB = re.compile(r"打开|看看|看一下|看下|列出|列一下|列个|里面有什么|有什么|读一下|读读|内容")
_RE_FILE_STOP = re.compile(
    r"我电脑上|电脑上|电脑里|电脑|我机器上|机器上|硬盘上|硬盘|本地|这边|那边|"
    r"帮我|帮忙|给我|查一下|查下|查询|查|找一下|找找|找|搜一下|搜搜|搜|看看|看下|"
    r"看一下|文件|文件夹|目录|附件|在哪|在哪个|在哪里|放哪|放到哪|"
    # 下面这些是"哪一份/讲了什么"的口语成分，留着会污染关键词
    # （"国际媒体Top3汇总今天那份" 里带"今天那"，字对覆盖率掉到 0.58 就漏了）
    r"今天|昨天|前天|今早|昨晚|那份|这份|那篇|这篇|那个|这个|里面|里头|"
    r"讲了什么|讲什么|说了什么|说什么|写了什么|写什么|内容|正文|主要|"
    r"一下|那个|这个|哪些|都有|的|了|吗|呢|啊|吧")
# "某份文件里讲了什么" —— 这类问题要"找到 + 读内容"两步，交给模型分两轮必超限
_RE_FILE_READ = re.compile(
    r"(?:文件|文档|那份|这份|那篇|这篇|报告|汇总|总结|记录|日志)"
    r"[^。？！,，]{0,10}(?:讲|说|写|内容是|正文|摘要|什么意思)")


def _library_query(text: str) -> str:
    q = re.sub(r"\s+", " ", _RE_LIBRARY_STOP.sub(" ", text)).strip(" ，。？！")
    # 剥完只剩一两个字（"都""啥"）说明他就是在问"有什么"，该让插件列全量
    return q if len(q) >= 2 else "*"


def _file_query(text: str) -> str | None:
    cleaned = _RE_FILE_STOP.sub(" ", text)
    # 字符类里保留 \ / :，否则一条完整路径会被切成碎片（"C:\Users\..." 只剩 "C"）
    cands = [c for c in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9_.*\-\\/:]{2,120}", cleaned)]
    return cands[0] if cands else None


_RE_HIT_LINE = re.compile(r"^\s*\d+\.\s+(.+?)\s+\[(?:目录|\d)", re.M)
_READABLE_SUFFIX = (".md", ".markdown", ".txt", ".json", ".yaml", ".yml", ".csv",
                    ".log", ".srt", ".py", ".html", ".htm")

# ---- 本地意图路由用到的正则（2026-12-14 补） ----
# 语音入口会在转写前面加"语音播报:"，不剥掉会污染关键词
_RE_VOICE_PREFIX = re.compile(r"^\s*(?:语音播报|语音输入|语音|转写)\s*[:：]\s*")
# "资料库/国际要事/xxx.md" 这种相对写法
_RE_SLASH_PATH = re.compile(r"[\w\u4e00-\u9fa5._\-]+(?:[\\/][\w\u4e00-\u9fa5._\-]+){1,}")
_RE_ACTION_CUE = re.compile(
    r"打开|进入|列出|列一下|列个|看看|看一下|看下|里面|里头|内容|正文|讲了什么|说什么|"
    r"写了什么|摘要|总结一下|念一下|读一下|读读|有没有|在不在|找得到|没找到|找不到|"
    r"存在吗|在哪|文件|文档|目录|文件夹|附件")
_RE_LEAD_VERB = re.compile(
    r"^\s*(?:请|帮我|麻烦)?\s*(?:打开|进入|列出|列一下|列个|看看|看一下|看下|"
    r"读一下|读读|念一下|搜一下|找一下|查一下)+")
_RE_NAME_STOP = re.compile(
    r"语音播报|语音输入|文件内容|文件里|文件夹|文件|文档|附件|目录|内容|正文|"
    r"讲了什么|说什么|写了什么|什么意思|啥意思|摘要|总结|里面|里头|这个|那个|"
    r"这份|那份|这篇|那篇|有没有|在不在|找得到|没找到|找不到|存在吗|在哪|"
    r"今天|昨天|前天|今早|昨晚|资料库|知识库|镜像|都有|什么|哪些|多少|"
    r"电脑|磁盘|硬盘|本机|请|帮我|麻烦|吗|呢|啊|吧|了|的")
# "某份文件里讲了什么 / 文件内容" —— 要"找到 + 读内容"两步，交给模型分两轮必超限
_RE_FILE_READ = re.compile(
    r"(?:文件|文档|那份|这份|那篇|这篇|报告|汇总|总结|记录|日志)"
    r"[^。？！,，]{0,10}(?:讲|说|写|内容是|正文|摘要|什么意思)")
_PREFETCH_READ_CHARS = 4000   # 预取读一次就给足，别让模型翻页烧轮次


def _first_entry(find_result: str) -> str | None:
    """取 find_files 输出里的第一条命中（文件或目录都行）。"""
    m = re.search(r"^\s*\d+\.\s+(.+?)\s+\[", find_result or "", re.M)
    return m.group(1).strip() if m else None


def _first_path(find_result: str) -> str | None:
    """从 find_files 的输出里取第一个可读文本文件的路径。

    输出格式固定为 "1. <路径>  [19.8KB, 时间]"，所以不用再问模型要路径 ——
    省一轮工具调用，就是省一次超限风险。
    """
    for m in _RE_HIT_LINE.finditer(find_result or ""):
        p = m.group(1).strip()
        if p.lower().endswith(_READABLE_SUFFIX):
            return p
    return None


def _specific_name(text: str) -> str | None:
    """从口语里抠出"像具体文件名/目录名"的那个词。

    "国际媒体Top3新闻汇总_2026-12-14 这个文件没找到吗" → "国际媒体Top3新闻汇总_2026-12-14"
    宁可抠不出（返回 None 走别的分支），也不要把"电脑C盘"这种当成文件名去查。
    """
    t = _RE_VOICE_PREFIX.sub("", text or "")
    t = _RE_LEAD_VERB.sub("", t)
    t = _RE_NAME_STOP.sub(" ", t)
    cands: list[str] = []
    for tok in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9][\u4e00-\u9fa5A-Za-z0-9_.\-]{2,60}", t):
        tok = tok.strip("._- ")
        if len(tok) < 3:
            continue
        if re.search(r"盘$|^我的$", tok):
            continue
        specific = (re.search(r"\d", tok) is not None
                    or re.search(r"\.[A-Za-z0-9]{1,5}$", tok) is not None
                    or "-" in tok or "_" in tok
                    or len(re.findall(r"[\u4e00-\u9fa5]", tok)) >= 5
                    or re.search(r"[A-Za-z]", tok) is not None)
        if specific:
            cands.append(tok)
    if not cands:
        return None
    cands.sort(key=len, reverse=True)
    return cands[0]


def _brief(text: str, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    return s if len(s) <= limit else s[:limit] + "…"


def _args_brief(args: dict[str, Any]) -> str:
    """把工具参数压成一行日志，路径原样保留（排查就靠它）。"""
    try:
        parts = []
        for k, v in (args or {}).items():
            s = str(v)
            parts.append(f"{k}={s if len(s) <= 100 else s[:100] + '…'}")
        return " ".join(parts) or "（无参数）"
    except Exception:
        return "（参数不可序列化）"


def _now_line(lang: str = "zh") -> str:
    """模型没有时间概念，不给它日期它会拿训练数据里的"今天"编新闻。"""
    t = datetime.now()
    if (lang or "").lower().startswith("en"):
        return f"Current time: {t:%Y-%m-%d %H:%M} ({t:%A})."
    week = "一二三四五六日"[t.weekday()]
    return f"当前时间：{t:%Y年%m月%d日} 星期{week} {t:%H:%M}。"


def _guess_city(text: str) -> str | None:
    """先剥掉口语动词再取地名，否则"帮我查下北京明天天气"会抽出"查下北京"。"""
    cleaned = re.sub(r"\s+", " ", _RE_CITY_STOP.sub(" ", text)).strip()
    m = _RE_CITY_NAME.search(cleaned)
    if not m:
        return None
    city = m.group(0)
    if city in ("今天", "明天", "后天", "天气", "现在", "最近", "多少度"):
        return None
    return city


def _guess_stock(text: str) -> str | None:
    """从自然语言里剥出可能的名字，交给接口去校验——接口认不出来就换下一个。"""
    cleaned = _STOCK_STOP.sub(" ", text)
    cands = [c for c in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,10}", cleaned)
             if not c.isdigit()]
    return cands[0] if cands else None


class Orchestrator:
    def __init__(self, store: Store, bus: EventBus, registry: PluginRegistry,
                 settings: dict[str, Any], permissions: Permissions | None = None):
        self.store = store
        self.bus = bus
        self.registry = registry
        self.settings = settings
        self.permissions = permissions or Permissions()
        self._active: dict[str, Task] = {}
        self._llm_plugin = "llm.local"
        self._tool_plugin = "tool.web_search"
        self._turn_counter_seq = 0
        # 界面语言：决定用哪份 system prompt、日期用什么格式。
        # 由 /api/chat 的 lang 字段实时更新，语音链路直接跟着走。
        self.ui_lang = str(settings.get("ui", {}).get("default_lang", "zh"))

    # ---------- 插件解析 ----------
    def _resolve_llm(self, preferred: str | None = None) -> str:
        """优先用指定插件；没注册就退到任意具备 chat 能力的插件（模拟模式）。"""
        for pid in (preferred, self._llm_plugin):
            if pid and pid in self.registry._plugins:
                return pid
        found = self.registry.find_by_capability("chat")
        if found is None:
            raise PluginError("没有可用的 LLM 插件")
        return found.manifest.plugin_id

    # ==================== 会话 ====================
    def start_session(self, title: str = "") -> str:
        return self.store.ensure_session(title=title)

    # ==================== 主入口 ====================
    async def send_text(self, session_id: str, text: str, origin: str = "text",
                        extra: dict[str, Any] | None = None,
                        llm_plugin: str | None = None,
                        lang: str | None = None) -> Turn:
        text = (text or "").strip()
        if not text:
            raise ValueError("空输入")

        if lang:
            s = str(lang).strip().lower()
            if s.startswith("en"):
                self.ui_lang = "en"
            elif s.startswith("zh"):
                self.ui_lang = "zh"

        session_id = self.store.ensure_session(session_id)
        self.store.touch_session(session_id)

        task = Task(session_id=session_id, turn_id="")
        turn = self.store.create_turn(session_id, text, origin=origin, task_id=task.task_id)
        task.turn_id = turn.turn_id
        self._active[session_id] = task

        # 语音场景的 ASR 耗时由调用方传入
        if extra:
            task.metrics.update(extra)

        emit = self._make_emit(task, turn)
        t_start = time.time()
        task.metrics["started_at"] = t_start

        try:
            task.transition(TaskState.VALIDATING)
            await self.bus.publish(self._evt(EventType.TASK_CREATED, task, turn,
                                             {"state": task.state.value, "origin": origin}))
            await emit(EventType.USER_MESSAGE_FINAL, {"text": text, "origin": origin})

            task.transition(TaskState.RUNNING)
            turn.status = "running"
            self.store.save_turn(turn)

            answer = await self._run_pipeline(task, turn, text, emit,
                                             self._resolve_llm(llm_plugin))

            # ---- 成功收尾 ----
            turn.assistant_text = answer
            turn.metrics = task.metrics
            task.metrics["total_ms"] = _ms(t_start)
            self.store.add_message(session_id, "assistant", answer, turn.turn_id)
            self.store.finish_turn(turn, "completed")
            task.transition(TaskState.COMPLETED)
            await self.bus.publish(self._evt(EventType.ASSISTANT_TURN_COMPLETED, task, turn, {
                "text": answer,
                "metrics": _clean_metrics(task.metrics),
            }))
            return turn

        except TaskCancelled:
            turn.assistant_text = turn.assistant_text  # 已播出的部分保留给用户看
            turn.metrics = task.metrics
            self.store.finish_turn(turn, "cancelled")
            if not task.terminal:
                try:
                    task.transition(TaskState.CANCELLING)
                except Exception:
                    pass
                task.transition(TaskState.CANCELLED)
            await self.bus.publish(self._evt(EventType.TASK_CANCELLED, task, turn,
                                             {"reason": task.cancel_reason or "user"}))
            return turn

        except PluginError as e:
            await self._fail(task, turn, str(e), emit)
            return turn

        except asyncio.CancelledError:
            await self._fail(task, turn, "任务被强制中断", emit)
            raise

        except Exception as e:
            logger.exception("任务失败")
            await self._fail(task, turn, f"{type(e).__name__}: {e}", emit)
            return turn

        finally:
            if self._active.get(session_id) is task:
                del self._active[session_id]

    async def _fail(self, task: Task, turn: Turn, message: str, emit) -> None:
        turn.status = "failed"
        turn.metrics = task.metrics
        self.store.finish_turn(turn, "failed")
        task.error = message[:500]
        if not task.terminal:
            try:
                task.transition(TaskState.FAILED)
            except Exception:
                pass
        try:
            await self.bus.publish(self._evt(EventType.TASK_FAILED, task, turn,
                                             {"error": message[:500]}))
        except Exception:
            pass

    # ==================== 流水线 ====================
    async def _run_pipeline(self, task: Task, turn: Turn, text: str, emit,
                            llm_plugin: str) -> str:
        cfg = self.settings.get("llm", {})
        history = self.store.recent_messages(
            task.session_id, max_chars=int(cfg.get("history_tokens", 2000)) * 2)
        # 最后一条是刚写入的用户消息，避免重复
        if history and history[-1]["role"] == "user" and history[-1]["content"] == text:
            history = history[:-1]

        # 预取要在拼消息之前跑：Qwen 的 chat 模板只允许一条 system 且在首位，
        # 所以结果只能并进首条 system，不能另插一条（否则 llama-server 直接 500）。
        prefetch = await self._prefetch(task, turn, text, emit)
        lang = (self.ui_lang or "zh").lower()
        prompt_key = "system_prompt_en" if lang.startswith("en") else "system_prompt"
        prompt = (cfg.get(prompt_key) or cfg.get("system_prompt")
                  or "你是 Buddy，简洁回答。").strip()
        system_content = _now_line(lang) + "\n" + prompt
        if prefetch:
            system_content += "\n\n" + prefetch

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_content}]
        messages.extend(history)
        messages.append({"role": "user", "content": text})

        collected = ""
        rounds = 0
        while True:
            self._ensure_current(task, turn)
            payload = {
                "messages": messages,
                "max_tokens": int(cfg.get("max_tokens", 512)),
                "temperature": float(cfg.get("temperature", 0.7)),
                "tools": self._tool_schema(),
            }
            ctx = InvokeContext(task=task, emit=emit, check_cancel=lambda: self._ensure_current(task, turn),
                                permissions=self.permissions,
                                extra={"metrics": task.metrics, "session_id": task.session_id,
                                       "turn_id": turn.turn_id})

            result = await self.registry.call(llm_plugin, payload, ctx,
                                              timeout_s=float(cfg.get("timeout_s", 180)) / 4)
            piece = (result.get("text") or "").strip()
            if piece:
                collected = (collected + "\n" + piece).strip() if collected else piece
                turn.assistant_text = collected

            calls = result.get("tool_calls") or []
            if not calls:
                break
            rounds += 1
            if rounds > MAX_TOOL_ROUNDS:
                collected += "\n（工具调用轮次超限，已停止继续检索）"
                break

            messages.append({"role": "assistant", "content": piece,
                             "tool_calls": calls})
            for call in calls:
                self._ensure_current(task, turn)
                fn = call.get("function", {})
                name = fn.get("name", "")
                args = fn.get("arguments") or {}
                if isinstance(args, str):
                    import json
                    try:
                        args = json.loads(args or "{}")
                    except Exception:
                        args = {}
                tool_text = await self._run_tool(task, turn, name, args, emit)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": tool_text,
                })

        if not collected:
            collected = "（模型没有返回内容）"
            await emit(EventType.ASSISTANT_RESPONSE_DELTA, {"text": collected})
        return collected

    # ==================== 工具 ====================
    async def _prefetch(self, task: Task, turn: Turn, text: str, emit) -> str:
        """识别出实时意图就先把工具跑掉，把结果作为系统事实注入。

        为什么不交给模型自己决定：实测同一句话"腾讯控股现在股价多少"它会调工具，
        换成"分析一下腾讯控股"就凭记忆给 412.5 港元（真实 347 左右）。小模型在
        关思考模式下选择工具不稳定，而实时数据错一个数字就失去信任，所以兜底。
        """
        if not self.settings.get("llm", {}).get("prefetch", False):
            return ""

        # 资料库镜像 + 本地文件查找都是离线能力，不受 network 开关影响，
        # 所以要放在 network 检查之前跑。
        local = await self._prefetch_local(task, turn, text, emit)
        if local:
            return local

        if not getattr(self.permissions, "network", True):
            return ""

        # 给了具体网址就直接读正文，这是"打开浏览器看网页"最实在的形态
        url_m = re.search(r"https?://[^\s，。；、）)】]+", text)
        if url_m:
            res = await self._run_tool(task, turn, "read_page", {"url": url_m.group(0)}, emit)
            if res and "失败" not in res[:60] and "无效" not in res[:20]:
                return self._wrap_prefetch("网页正文", res[:2500])
            return ""

        if _RE_WEATHER.search(text):
            city = _guess_city(text)
            if not city:
                return ("【用户在问天气但没说是哪个城市】先问一句是哪个城市，"
                        "不要猜城市，也不要给任何温度数字。")
            day = next((v for k, v in _CN_NUM_DAY.items() if k in text), 0)
            res = await self._run_tool(task, turn, "weather", {"city": city, "day": day}, emit)
            if res and "失败" not in res:
                return self._wrap_prefetch(f"{city}天气", res)
            return ""

        if _RE_STOCK.search(text):
            cleaned = _STOCK_STOP.sub(" ", text)
            cands = [c for c in re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,10}", cleaned)
                     if not c.isdigit()]
            for cand in cands[:3]:
                res = await self._run_tool(task, turn, "stock_quote", {"name": cand}, emit)
                if res and "没找到" not in res and "失败" not in res:
                    return self._wrap_prefetch(f"「{cand}」实时行情", res)
            return ""

        if _RE_NEWS.search(text):
            res = await self._run_tool(task, turn, "web_search",
                                       {"query": _news_query(text)}, emit)
            if res and "失败" not in res[:80]:
                return self._wrap_prefetch("联网搜索结果", res)
        return ""

    async def _prefetch_local(self, task: Task, turn: Turn, text: str, emit) -> str:
        """资料库 / 本地文件这两类查询，模型几乎不会主动调工具，直接替它跑。

        为什么必须预取：关思考模式下小模型对"我的资料库里有什么"会给一段通用
        废话，既不查也不说查不到。这类问题答案必须来自真实索引，否则就是编。

        2026-12-14 补：路由原先只认"盘符绝对路径"，于是
        「资料库/国际要事/xxx 文件内容」「xxx 这个文件没找到吗」「进入library-mirror」
        全部漏给模型 —— 它转去联网搜，再照着自己上一轮编的文件名接着编。
        现在按 绝对路径 → 斜杠路径 → 具体名字 三级解析，命中就直接调工具。
        """
        raw = _RE_VOICE_PREFIX.sub("", text or "").strip()
        if not raw:
            return ""

        # 1) 盘符绝对路径
        m_path = _RE_LOCAL_PATH.search(raw)
        if m_path:
            p = m_path.group(0).rstrip("\\/")
            if os.path.isdir(p):
                res = await self._run_tool(task, turn, "list_dir",
                                           {"path": p, "limit": 40}, emit)
                if res and "调用失败" not in res:
                    return self._wrap_prefetch("目录列举结果", res)
            elif os.path.isfile(p):
                res = await self._run_tool(task, turn, "read_local_file",
                                           {"path": p, "max_chars": _PREFETCH_READ_CHARS}, emit)
                if res and "调用失败" not in res:
                    return self._wrap_prefetch("本地文件内容", res)

        # 2) 斜杠相对路径："资料库/国际要事/国际媒体Top3新闻汇总_2026-12-13"
        if "http" not in raw:
            m_rel = _RE_SLASH_PATH.search(raw)
            if m_rel:
                tail = re.split(r"[\\/]+", m_rel.group(0).strip("\\/ "))[-1]
                if len(tail) >= 3:
                    out = await self._local_by_name(task, turn, tail, raw, emit)
                    if out:
                        return out

        # 3) 具体名字 + 动作词（"xxx 这个文件没找到吗""进入 library-mirror"）
        if _RE_ACTION_CUE.search(raw):
            name = _specific_name(raw)
            if name and len(name) >= 3:
                out = await self._local_by_name(task, turn, name, raw, emit)
                if out:
                    return out

        # 4) 资料库（放在名字解析之后：带具体文件名的问法应该先查文件）
        if _RE_LIBRARY.search(raw):
            query = _library_query(raw)
            res = await self._run_tool(task, turn, "library_search",
                                       {"query": query, "limit": 6}, emit)
            if res and "还是空的" not in res and "调用失败" not in res:
                return self._wrap_prefetch("资料库检索结果", res)
            return ""
        return ""

    async def _local_by_name(self, task: Task, turn: Turn, name: str,
                             text: str, emit) -> str:
        """按名字查本地：先找位置，需要内容就顺手读掉。

        一条链把"找到"和"读到"做完，模型只负责组织语言 —— 它的工具选择在关思考
        模式下不可靠，两轮以上的工具链实测必撞 MAX_TOOL_ROUNDS。
        """
        found = await self._run_tool(task, turn, "find_files",
                                     {"query": name, "limit": 5}, emit)
        if not found or "调用失败" in found:
            return ""
        # 没命中就带着"最接近的"回去，明确禁止模型自己编一个文件名
        if "没找到" in found:
            return self._wrap_prefetch(
                "本地查找结果（没有完全匹配，下面是相近的文件）", found)

        want_read = bool(_RE_FILE_READ.search(text)) or bool(
            re.search(r"内容|正文|念|读|摘要", text))
        fpath = _first_path(found)
        anyp = _first_entry(found)
        if want_read and fpath:
            body = await self._run_tool(task, turn, "read_local_file",
                                        {"path": fpath, "max_chars": _PREFETCH_READ_CHARS},
                                        emit)
            if body and "调用失败" not in body:
                return self._wrap_prefetch("本地文件位置与内容",
                                           found.strip() + "\n\n" + body)
        if anyp and os.path.isdir(anyp):
            listing = await self._run_tool(task, turn, "list_dir",
                                            {"path": anyp, "limit": 40}, emit)
            if listing and "调用失败" not in listing:
                return self._wrap_prefetch("目录列举结果", listing)
        return self._wrap_prefetch("本地文件查找结果", found)

    @staticmethod
    def _wrap_prefetch(title: str, body: str) -> str:
        return (f"【刚通过工具查到的{title}，回答必须以此为准】\n{body}\n"
                f"只引用上面的数字，不要自己推算或补充；数据缺失就直说没查到。")

    async def _run_tool(self, task: Task, turn: Turn, name: str,
                        args: dict[str, Any], emit) -> str:
        try:
            plugin_id = self._resolve_tool(name)
            ctx = InvokeContext(task=task, emit=emit,
                                check_cancel=lambda: self._ensure_current(task, turn),
                                permissions=self.permissions,
                                extra={"metrics": task.metrics})
            # 参数必须落日志：模型传错参数时（把本地路径塞给 read_page）没有痕迹，
            # 只能靠猜。2026-12-14 排查"轮次超限"时就吃了这个亏。
            logger.info("工具调用 %s %s", name, _args_brief(args))
            result = await self.registry.call(plugin_id, {"name": name, "args": args}, ctx,
                                              timeout_s=25)
            text = str(result.get("text") or "")
            logger.info("工具返回 %s：%s", name, _brief(text, 120))
            return text[:4000]
        except TaskCancelled:
            raise
        except Exception as e:
            logger.warning("工具 %s 失败: %s", name, e)
            return f"工具 {name} 调用失败：{type(e).__name__}: {e}"

    def _resolve_tool(self, name: str) -> str:
        mapping = {
            "web_search": "tool.web_search",
            "read_page": "tool.read_page",
            "stock_quote": "tool.stock_quote",
            "weather": "tool.weather",
            "find_files": "tool.find_files",
            "list_dir": "tool.list_dir",
            "read_local_file": "tool.read_local_file",
            "library_search": "tool.library_search",
        }
        return mapping.get(name, self._tool_plugin)

    def _tool_schema(self) -> list[dict[str, Any]]:
        """从已注册插件收集 OpenAI function calling 定义。"""
        schemas: list[dict[str, Any]] = []
        for plugin in self.registry._plugins.values():
            for schema in getattr(plugin, "tool_schemas", []) or []:
                if schema not in schemas:
                    schemas.append(schema)
        return schemas

    # ==================== 取消 ====================
    async def cancel(self, session_id: str, reason: str = "user") -> bool:
        task = self._active.get(session_id)
        if task is None or task.terminal:
            return False
        await self.bus.publish(self._evt(EventType.TASK_CANCEL_REQUESTED, task, None,
                                         {"reason": reason}))
        task.request_cancel(reason)
        logger.info("任务取消请求: %s (%s)", task.task_id, reason)
        return True

    def active_task(self, session_id: str) -> Task | None:
        return self._active.get(session_id)

    def active_sessions(self) -> list[str]:
        return list(self._active.keys())

    # ==================== 内部：事件归属校验 ====================
    def _evt(self, etype: str, task: Task, turn: Turn | None, payload: dict[str, Any]) -> Event:
        return Event(event_type=str(etype), session_id=task.session_id,
                     turn_id=turn.turn_id if turn else task.turn_id,
                     task_id=task.task_id, source="core", payload=payload)

    def _make_emit(self, task: Task, turn: Turn):
        async def _emit(etype, payload: dict[str, Any]) -> None:
            self._ensure_current(task, turn, allow_terminal_event=str(etype).endswith("cancelled"))
            await self.bus.publish(self._evt(etype, task, turn, payload))
        return _emit

    def _ensure_current(self, task: Task, turn: Turn, allow_terminal_event: bool = False) -> None:
        """迟到结果闸门：任务已非当前、或被取消，任何输出都必须丢弃。"""
        if allow_terminal_event:
            return
        current = self._active.get(task.session_id)
        if current is not task:
            raise TaskCancelled(f"任务 {task.task_id} 已被新任务取代，结果丢弃")
        if task.cancelled:
            raise TaskCancelled(f"任务 {task.task_id} 已取消")


# ==================== 工具函数 ====================

def _ms(t0: float) -> float:
    return round((time.time() - t0) * 1000, 1)


def _clean_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metrics.items()
            if isinstance(v, (int, float, str, bool))}
