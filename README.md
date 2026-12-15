# Buddy · A Personal Voice Assistant (local, demo)

**Status: working demo — it runs end to end, but it is not smooth yet.**

Buddy is a personal voice assistant that lives entirely on your own machine. You talk to it,
it answers out loud. Whisper transcribes, a local LLM thinks, edge-tts speaks; conversation
history sits in a local SQLite file. No cloud account, no API keys, no telemetry.

This repository is published **as a demo and a starting point, not as a finished product**.
The whole loop works today on a single Windows machine with a local model, and every piece of
the pipeline is measured and visible in the UI. What it does *not* do well yet is feel natural:
first audio takes 2.5–3.3 s, turn-taking thresholds are hand-tuned per microphone, and a small
local model still misroutes tools now and then. Those are exactly the parts we want help with.

---

## Why this is open source

Voice assistants are usually either cloud products or weekend toys that stop at "hello world".
Buddy is in between: a full pipeline that actually completes (mic → VAD → ASR → LLM → tools →
TTS → playback, with barge-in and cancellation), small enough to read in an afternoon, and
instrumented enough that you can see *where* the milliseconds go.

So the ask is specific. We are not looking for feature requests half as much as for people who
want to tune the things that make a voice assistant feel alive:

- **Turn-taking.** When is the user done speaking? We use 900 ms of silence plus a 500 ms
  continuation grace, trim trailing silence, wait briefly when the transcript looks unfinished
  (trailing comma / connective), and yield instead of speaking if the mic picked up new speech
  while we were thinking. It is better than it was; it is not solved. Endpointing that adapts to
  speaking rate and room noise is the single biggest win available.
- **Latency.** Whole-sentence TTS is why the first word arrives late. Chunked / streaming
  synthesis, or speculative pre-synthesis of the first clause, should get under 1 s.
- **Streaming ASR.** Today it segments on pauses and transcribes after the fact. A real streaming
  decoder would let text appear while you speak.
- **Tool routing.** We route local-file and library intents deterministically because the small
  model picks the wrong tool otherwise. A better router, or a model that needs less babysitting,
  would replace a lot of regex.
- **Echo cancellation.** It is half-duplex: the mic is muted while speaking, so you cannot
  interrupt by voice. Real AEC would make it full-duplex.
- **Other languages and voices.** The UI and prompts are already two-language; nothing in the
  design is Chinese-specific.

If you have worked on any of these, the code is deliberately boring: plain Python, no frameworks,
no build step, one HTML page. Benchmarks and honest negative results are as welcome as patches.

## What already works

- **Full voice loop**: microphone → VAD segmentation → Whisper → local LLM → edge-tts playback.
  Waits for 900 ms of silence (plus a continuation grace), trims the trailing silence before ASR,
  and defers the answer if you start speaking again while it is thinking.
- **Six real tools**: web search, page-text fetch, live stock quotes, city weather, list a
  directory, read a local file. Anything numeric is looked up before answering instead of recalled.
- **Local file access (read-only)**: find files by name, list a directory, read text content inside
  directories you authorize in `config.yaml` — or just paste a path. Anything outside is refused.
- **Library search**: query notes and documents mirrored to a local folder, so "that thing I saved
  earlier" resolves to the real file.
- **Bilingual UI**: one toggle switches interface text, date format, and the LLM system prompt
  together (Chinese / English), with the choice persisted.
- **Barge-in and cancellation**: `Ctrl+Alt+F9` stops playback, cancels the running task, and
  discards late results so a stale answer never lands.
- **Visible pipeline**: ASR time, first token, first audio, total, plugin health and an event
  stream are all on screen — you can debug without tailing logs.

## The UI

One page, no framework, no build step — four files in `apps/web/`, served by aiohttp.

```
http://127.0.0.1:8765
┌──────────────────────────────────────────────────────────────┐
│ Buddy  ● Connected   Voice ● Off   Model —   [ZH|EN]  …       │
├────────────────────────────────────────┬─────────────────────┤
│                                        │ Status              │
│  You: How much is Tencent trading at?  │  session / voice    │
│                                        │ Last turn           │
│  Buddy: Tencent is at 351.2 HKD…       │  ASR / first token  │
│                                        │ Plugins / events    │
├────────────────────────────────────────┴─────────────────────┤
│ [ Type a message — Enter to send ]              [ Send ]     │
└──────────────────────────────────────────────────────────────┘
```

## Quick start

### 1. Install dependencies

```bash
python -m pip install -r requirements.txt
```

Python 3.11+ (tested on 3.13). On Windows `pywin32` handles the global hotkey, device
enumeration, and the desktop shortcut.

### 2. Run a local LLM

Buddy speaks the OpenAI-compatible API, default `http://127.0.0.1:52741/v1`:

```bash
llama-server -m your-model.gguf -c 131072 --port 52741 -ngl 99 --reasoning off
```

`--reasoning off` is not a nicety: thinking models fill `max_tokens` with `reasoning_content`
first, leaving the answer empty — which the user experiences as "it does not respond".
vLLM / Ollama / LM Studio work too, as long as they expose `/v1/chat/completions`; point
`config.yaml::llm.base_url` at them. Expect the demo to be rough on small models: a 7B-class
model will misroute tools noticeably more often than the larger model this was tuned against.

### 3. Drop in a Whisper model

```bash
# CTranslate2 format. small ~460 MB (CPU-friendly) / large-v3 ~3.1 GB (much more accurate on
# Chinese homophones, needs a GPU for low latency)
huggingface-cli download Systran/faster-whisper-small     --local-dir assets/models/whisper
huggingface-cli download Systran/faster-whisper-large-v3  --local-dir assets/models/whisper-large-v3
```

Models are not in the repo (`.gitignore` excludes them); the path comes from
`config.yaml::asr.model_dir`.

- **CPU (default in the example config):** `device: cpu`, `compute_type: float32` (or `int8`).
- **GPU:** `device: cuda`, `compute_type: float16`. ctranslate2 needs CUDA 12's
  `cublas64_12.dll`; on Windows install `nvidia-cublas-cu12` / `nvidia-cuda-runtime-cu12`
  (their wheels live under `site-packages/nvidia/*/bin`). The adapter copies those DLLs next to
  `ctranslate2` at startup and warms the GPU up once, so the first utterance is not slow.
  On an RTX 5090, large-v3 transcribes a 5–6 s utterance in ~0.3–0.5 s.
- **Proper nouns:** put terms in `asr.hotwords` (a YAML list). Unlike `initial_prompt`,
  hotwords are not echoed back as a transcript.

### 4. Run

```bash
python run.py                 # full voice loop, UI at http://127.0.0.1:8765
python run.py --no-voice      # text only
python run.py --mock          # no model needed — good first check when debugging
python tests/run_tests.py     # contract + regression tests
python tests/smoke_voice.py   # TTS→ASR round-trip self-check
python tests/smoke_turn.py    # run one full turn from a wav (will make sound)
```

First run copies `config.example.yaml` to `config.yaml`.
`config.yaml` holds machine-specific paths and preferences and is **not** version controlled.

### 5. Desktop icon (Windows, optional)

```bash
python install.py                   # create the desktop shortcut
python install.py --autostart on    # also start at login
python install.py --uninstall       # remove icon + autostart, keep data
```

Double-click the icon → a "waking up" splash appears → the browser window opens when the service
is ready. Cold start is 20–60 s (loading the model), warm start about 1 s. "Quit" really stops the
service; closing the window leaves it running in the background.

## Bilingual UI

- **Front end**: toggle `ZH / EN` in the top-right. The choice is kept in `localStorage`; first
  visit guesses from the browser language. The startup splash follows the OS language too.
- **Back end**: every `/api/chat` call carries `lang`; the orchestrator picks `llm.system_prompt`
  or `llm.system_prompt_en` and formats the date line accordingly. The voice loop reuses the same
  value, so switching language switches the spoken answer too.
- **Adding a language**: add an object with the same keys to `DICT` in `apps/web/i18n.js`, add a
  `data-lang` button to `.lang-switch` in `index.html`, and add `system_prompt_xx` to your config.
  Missing keys fall back to Chinese — you will never see `undefined`.

## Layout

```
run.py            entry point: wiring → server → voice loop
core/             models (state machine) store (SQLite) events (bus) plugins (contract)
                  permissions orchestrator (cancel / late-result rejection) api (HTTP+WS)
adapters/         llm_llama  asr_whisper  tts_local  search_web
audio/            device matching, capture, resample, playback
voice/loop.py     VAD → ASR → LLM → TTS → playback, with barge-in
plugins/builtin/  llm_local  tools (search/read/quotes/weather)  files (find/list/read)  library  mock
apps/web/         index.html  style.css  i18n.js  app.js
bin/              launcher, icon, shortcut, library sync
tests/            contract tests + ASR filter / endpoint / lookup regressions
assets/           icon; models/ and voice/ assets stay local, not in the repo
data/             runtime: buddy.db, events.jsonl, logs/ (all ignored)
```

## Lessons baked into the code (also in the config comments — do not undo them)

1. **VAD silence 600 ms → 900 ms.** Normal breathing leaves 500–800 ms gaps; 600 ms splits one
   sentence into two, which users experience as "it answers before I finish". Plus a 500 ms
   continuation grace, `preroll_ms: 600` and `trigger_chunks: 3` so keyboard clicks do not open
   the mic. If the transcript still looks unfinished (trailing comma, dangling "然后/就是/因为",
   or a long line with no sentence-final punctuation), wait `followup.wait_ms` briefly and
   re-transcribe the merged audio if the user continues. Before the first TTS chunk, check the
   mic queue: if the user is talking again, yield the turn instead of speaking over them.
2. **Never put a vocabulary list in `asr.initial_prompt`.** Whisper will happily emit the whole
   list as the transcript with high confidence, and post-filtering cannot catch it. Put proper
   nouns in `asr.hotwords` instead; boilerplate phrases, implausible chars/s, repeated 4-char
   spans and low character uniqueness stay filtered in code.
3. **Do not guess on truncated audio.** Judge duration by the *voiced span*, not by audio length:
   the captured buffer used to include ~1.3 s of trailing silence, diluting the char/s rate and
   falsely asking to repeat on ~13% of normal utterances. Now only `tail_keep_ms` of silence is
   kept, and clarify triggers only for unfinished text where the voiced span is ≥1.8 s yet
   ≤12 characters at <2.5 char/s.
4. **Self-calibrating threshold.** Sample 1.5 s of room tone at startup;
   threshold = `clamp(noise × 3, 200, 1200)`. Hard-coded thresholds break on the next machine.
5. **Match devices by name, not index.** Indices drift (1→8→18→20); match name fragments instead.
6. **Thinking mode off.** Requests pin `chat_template_kwargs.enable_thinking=false`; first token
   dropped from 1.5–2.9 s to 183 ms on the test machine.
7. **Port 8765 is the single-instance lock.** A second `run.py` fails to bind and exits, so two
   assistants never talk at once.
8. **Route local intents deterministically, do not hope the model picks the right tool.** With
   thinking off, a small model asked about a file on disk will search the web for the filename and
   then hallucinate its contents. Paths and explicit file names are intercepted before the model
   sees them.
9. **Log tool arguments and result summaries.** Without that, every routing bug looks identical
   from the outside and you end up guessing.

## Known limitations

- ASR is pseudo-streaming: it segments on pauses, no word-by-word captioning. A `sherpa-onnx`
  adapter can fix that without touching the core.
- First-audio latency is ~2.5–3.3 s (whole-sentence TTS is the main cost; ASR itself is
  0.3–0.5 s on GPU). Chunked synthesis should bring it under 1 s.
- Half-duplex: speaker output feeds back into the mic, so the mic is muted during playback. No AEC,
  therefore no voice interruption.
- Long conversations are truncated by character count; no summarization yet.
- Tuned against one microphone and one model. Thresholds and prompts will need adjustment on yours.
- Windows is the only platform actually exercised; the hotkey and shortcut code is Windows-only.
  Audio and HTTP layers are cross-platform in principle, untested in practice.

## Contributing

Issues and PRs are welcome — especially latency measurements, endpointing variants, and streaming
ASR or TTS experiments. If you change the config schema, update `config.example.yaml` too.
When adding UI text, add both languages (the two `DICT` key sets in `apps/web/i18n.js` must stay
aligned). Negative results are useful: if a change made it worse, say so in the PR.

## License

[MIT](LICENSE)

---

Chinese translation of this document: [`docs/README.zh-CN.md`](docs/README.zh-CN.md) — may lag
behind the English version.
