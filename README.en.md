# Buddy · Local, Private AI Assistant

> A voice assistant that runs on your own machine: **it listens, answers, and looks things up for real**.
> Model local, speech local, conversation history in a local SQLite file. No cloud account.
> The UI switches between **中文 / English** on the fly.

English · [中文](README.md)

---

## What it does

- **Full voice loop**: mic → VAD segmentation → Whisper → local LLM → edge-tts playback.
  It waits for 900 ms of silence, so breathing mid-sentence won't cut you off.
- **Six real tools**: web search, page-text fetch, live quotes, city weather, list a directory,
  read a local file. Anything numeric is looked up before answering instead of being recalled.
- **Local file access (read-only)**: find files by name, list a directory, or read text content
  inside directories you authorize in `config.yaml` — or just paste a path; anything outside is refused.
- **Library search**: query notes/documents mirrored locally, so "that thing I saved earlier" works.
- **Bilingual UI**: one toggle in the top-right switches interface text, date format, and the
  LLM system prompt together.
- **Barge-in**: `Ctrl+Alt+F9` stops playback, cancels the running task, and discards late results.

## The UI

One page, no framework, no build step — four files in `apps/web/`, served by aiohttp.

```
http://127.0.0.1:8765
┌──────────────────────────────────────────────────────────────┐
│ Buddy  ● Connected   Voice ● Off   Model —   [中文|EN]  …     │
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

The side panel exposes the pipeline (ASR time, first token, first audio, total, plugin health,
event stream) so you can debug without tailing logs.

## Quick start

### 1. Install dependencies

```bash
python -m pip install -r requirements.txt
```

Python 3.11+ (tested on 3.13). On Windows `pywin32` is used for the hotkey, device
enumeration, and the desktop shortcut.

### 2. Run a local LLM

Buddy speaks the OpenAI-compatible API, default `http://127.0.0.1:52741/v1`:

```bash
llama-server -m your-model.gguf -c 131072 --port 52741 -ngl 99 --reasoning off
```

`--reasoning off` is not a nicety: thinking models fill `max_tokens` with
`reasoning_content` first, leaving the answer empty — which looks like "it doesn't respond".
vLLM / Ollama / LM Studio work too as long as they expose `/v1/chat/completions`;
point `config.yaml::llm.base_url` at them.

### 3. Drop in a Whisper model

```bash
# CTranslate2 format, e.g. small: ~460 MB
huggingface-cli download Systran/faster-whisper-small --local-dir assets/models/whisper
```

Models are not in the repo (`.gitignore` excludes them); the path comes from
`config.yaml::asr.model_dir`.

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

Double-click the icon → a "waking up" splash appears → the browser window opens when the
service is ready. Cold start is 20–60 s (waiting for the model), warm start about 1 s.
"Quit" really stops the service; closing the window leaves it running in the background.

## Bilingual UI

- **Front-end**: toggle `中文 / EN` in the top-right. The choice is kept in `localStorage`;
  first visit guesses from the browser language. The startup splash follows the OS language too.
- **Back-end**: every `/api/chat` call carries `lang`; the orchestrator picks
  `llm.system_prompt` or `llm.system_prompt_en` and formats the date line accordingly.
  The voice loop reuses the same value, so switching language switches the spoken answer too.
- **Adding a language**: add an object with the same keys to `DICT` in `apps/web/i18n.js`,
  add a `data-lang` button to `.lang-switch` in `index.html`, and add `system_prompt_xx` to
  your config. Missing keys fall back to Chinese — you'll never see `undefined`.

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

## Lessons baked into the code (also in the config comments — don't undo them)

1. **VAD silence 600 ms → 900 ms.** Normal breathing leaves 500–800 ms gaps; 600 ms splits one
   sentence into two, which users experience as "it answers before I finish". Plus a 400 ms
   continuation grace and `trigger_chunks: 3` so keyboard clicks don't open the mic.
2. **Never put a vocabulary list in `asr.initial_prompt`.** Whisper will happily emit the whole
   list as the transcript with high confidence, and post-filtering can't catch it. Proper nouns
   are handled by code filters (boilerplate phrases, implausible char/s, repeated 4-char spans,
   low character uniqueness).
3. **Do not guess on truncated audio.** ≥1.8 s of speech yielding ≤12 characters at <2.5 char/s
   asks the user to repeat instead of inventing a sentence.
4. **Self-calibrating threshold.** Sample 1.5 s of room tone at startup;
   threshold = `clamp(noise × 3, 200, 1200)`. Hard-coded thresholds break on the next machine.
5. **Match devices by name, not index.** Indices drift (1→8→18→20); match name fragments instead.
6. **Thinking mode off.** Requests pin `chat_template_kwargs.enable_thinking=false`; first token
   dropped from 1.5–2.9 s to 183 ms on the test machine.
7. **Port 8765 is the single-instance lock.** A second `run.py` fails to bind and exits, so two
   assistants never talk at once.

## Known limitations

- ASR is pseudo-streaming: it segments on pauses, no word-by-word captioning. A `sherpa-onnx`
  adapter can fix that without touching the core.
- First-audio latency is ~2.5–3.3 s (whole-sentence TTS). Chunked synthesis would bring it under 1 s.
- Half-duplex: speaker output feeds back into the mic, so the mic is muted during playback. No AEC.
- Long conversations are truncated by character count; no summarization yet.

## Contributing

Issues and PRs welcome. If you change the config schema, update `config.example.yaml` too.
When adding UI text, add both Chinese and English (the two `DICT` key sets in
`apps/web/i18n.js` must stay aligned).

## License

[MIT](LICENSE)
