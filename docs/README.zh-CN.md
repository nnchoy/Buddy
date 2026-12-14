# Buddy · 个人语音助手（本地运行，demo 版）

> **状态：可运行的 demo —— 能跑通，但还不流畅。**
> 一个跑在自己电脑上的个人语音助手：听得见、答得出、能查真数据。
> 模型在本地，语音在本地，对话记录在本地 SQLite。没有云端账号。
> 界面支持中文 / English 实时切换。

> 本文是英文主文档 [`../README.md`](../README.md) 的中文译本，可能滞后于英文版。

[English](../README.md) · 中文

---

## 它能做什么

- **语音闭环**：麦克风 → VAD 断句 → Whisper 转写 → 本地 LLM → edge-tts 播报。
  断句等 900ms 静音，说到一半换气不会被抢话。
- **六个真工具**：联网搜索、读网页正文、实时行情、城市天气、列目录、读本地文件。
  涉及数字的问题先查再答，不靠模型记忆编。
- **本机文件访问**（只读）：在 `config.yaml` 授权的目录里按名字找文件、列目录、读文本正文，
  也可以直接把一条路径丢给它；越界直接拒绝。
- **资料库检索**：读同步到本地镜像的笔记/文档，答"我之前存的那份东西"。
- **中英双语界面**：右上角一键切换，界面文案、日期格式、LLM 的 system prompt 一起切。
- **随时打断**：`Ctrl+Alt+F9` 立刻停播 + 取消当前任务，旧的迟到结果一律丢弃。

## 界面

单页、无框架、无构建步骤（`apps/web/` 下 4 个文件，aiohttp 直接托管）。

```
http://127.0.0.1:8765
┌──────────────────────────────────────────────────────────────┐
│ Buddy  ● 已连接   语音 ● 未启动   模型 —     [中文|EN]  …    │
├────────────────────────────────────────┬─────────────────────┤
│                                        │ 运行状态            │
│  你：腾讯控股现在多少钱？              │  会话 / 语音 / 噪声  │
│                                        │ 上一轮指标          │
│  Buddy：腾讯控股现在报 351.2 港元…     │  ASR / 首token / 总  │
│                                        │ 插件 / 事件流        │
├────────────────────────────────────────┴─────────────────────┤
│ [ 说点什么，或按 Enter 发送 ]                    [ 发送 ]     │
└──────────────────────────────────────────────────────────────┘
```

右侧栏是给你看链路的（ASR 耗时、首 token、首音频、总耗时、插件健康度、事件流），
排障不用翻日志。

## 快速开始

### 1. 装依赖

```bash
python -m pip install -r requirements.txt
```

Python 3.11+（本机实测 3.13）。Windows 额外用到 `pywin32`（热键、设备枚举、快捷方式）。

### 2. 起一个本地 LLM 服务

Buddy 走 OpenAI 兼容接口，默认指向 `http://127.0.0.1:52741/v1`：

```bash
llama-server -m your-model.gguf -c 131072 --port 52741 -ngl 99 --reasoning off
```

`--reasoning off` 不是可选优化：思考型模型会先把 `reasoning_content` 吐满 `max_tokens`，
正文变空，表现就是"说话没反应"。其他后端（vLLM / Ollama / LM Studio）只要兼容
`/v1/chat/completions` 也行，改 `config.yaml::llm.base_url`。

### 3. 放 Whisper 模型

```bash
# CTranslate2 格式，比如 small：约 460MB
huggingface-cli download Systran/faster-whisper-small --local-dir assets/models/whisper
```

模型不进仓库（`.gitignore` 已排除），路径由 `config.yaml::asr.model_dir` 指定。

### 4. 跑起来

```bash
python run.py                 # 完整语音闭环，界面 http://127.0.0.1:8765
python run.py --no-voice      # 只要文字对话
python run.py --mock          # 不接模型，验证骨架（排障首选）
python tests/run_tests.py     # 契约 + 回归测试
python tests/smoke_voice.py   # TTS→ASR 往返自检
python tests/smoke_turn.py    # 拿一段 wav 跑完整一轮（会出声）
```

首次运行会把 `config.example.yaml` 复制成 `config.yaml`。
`config.yaml` 存本机路径和个人偏好，**不进版本库**。

### 5. 桌面图标（Windows，可选）

```bash
python install.py                   # 建桌面快捷方式
python install.py --autostart on    # 顺带开机自启
python install.py --uninstall       # 只删图标和自启，数据保留
```

双击图标 → 先弹"正在唤醒"占位页 → 服务就绪自动跳进界面。冷启动 20–60 秒（等模型），
热启动约 1 秒。点「退出」会真正停服务，直接关窗口则服务继续后台待命。

## 中英双语

- **界面**：右上角 `中文 / EN` 切换，选择存在 `localStorage`，下次自动沿用；
  首次访问按浏览器语言猜。启动占位页同样跟着系统语言走。
- **后端**：每次 `/api/chat` 都带 `lang`，`orchestrator` 用它选
  `llm.system_prompt` 还是 `llm.system_prompt_en`，日期行也换格式。
  语音链路沿用同一个值，所以切了语言再说话，回答也是那个语言。
- **加一门语言**：在 `apps/web/i18n.js` 的 `DICT` 里补一份同 key 的对象，
  在 `index.html` 的 `.lang-switch` 里加一个 `data-lang` 按钮，
  再在 `config` 里加 `system_prompt_xx`。缺 key 会回退中文，不会出现 `undefined`。

## 结构

```
run.py            入口：装配 → 起服务 → 语音闭环
core/             models(状态机) store(SQLite) events(总线) plugins(契约)
                  permissions(授权) orchestrator(编排/取消/迟到丢弃) api(HTTP+WS)
adapters/         llm_llama  asr_whisper  tts_local  search_web
audio/            设备匹配 采集 重采样 播放
voice/loop.py     VAD 断句 → ASR → LLM → TTS → 播放，含打断
plugins/builtin/  llm_local  tools(搜索/读页/行情/天气)  files(查找/列目录/读文件)  library  mock
apps/web/         index.html  style.css  i18n.js  app.js
bin/              启动器、图标、快捷方式、资料库同步
tests/            契约测试 + ASR 过滤/端点/查找 回归
assets/           图标；models/ 与 voice/ 的素材本地放，不入库
data/             运行时：buddy.db、events.jsonl、logs/（全部忽略）
```

## 几个踩过的坑（配置注释里也写着，别改回去）

1. **VAD 静音阈值 600ms → 900ms。** 正常换气就有 500–800ms 静音，600ms 会把一句话切成两段，
   用户感受就是"不等我说完就抢着答"。另加 400ms 续说宽限，`trigger_chunks: 3` 防键盘声。
2. **`asr.initial_prompt` 里绝不放业务词表。** Whisper 会把提示里的词表整串当成识别结果吐出来，
   置信度还很高，后置过滤拦不住。专有名词交给代码过滤（套话、语速异常、4 字片段重复、字符唯一率）。
3. **ASR 截断兜底不猜。** 说了 ≥1.8 秒却只识别出 ≤12 字、语速还低于 2.5 字/秒 →
   直接请用户重说，比硬猜一句错的强。
4. **阈值自校准。** 开机采 1.5 秒环境音，阈值 = `clamp(底噪×3, 200, 1200)`。写死阈值换台设备就失灵。
5. **设备按名字匹配，不按索引。** 设备索引会漂（1→8→18→20），只认名字片段。
6. **关掉模型思考模式。** 请求里固定带 `chat_template_kwargs.enable_thinking=false`，
   首 token 从 1.5–2.9s 降到 183ms（本机实测）。
7. **端口 8765 就是单实例锁。** 第二份 `run.py` 绑不上端口会自行退出，不会出现两个助手同时说话。

## 已知短板

- ASR 是伪流式：停顿后才切句，没有逐字上屏。要真流式上 `sherpa-onnx` 做第二实现即可，核心不用改。
- 首音延迟约 2.5–3.3 秒（TTS 整句合成为主因），改分块合成能压到 1 秒内。
- 半双工：外放会自激，所以播放时静音麦克风；没有 AEC。
- 长会话按字符数截断历史，不做摘要压缩。

## 贡献

Issue / PR 都欢迎。改配置结构请顺手更新 `config.example.yaml`；
新增界面文案请中英一起加（`apps/web/i18n.js` 两份字典 key 必须对齐）。

## 许可

[MIT](LICENSE)
