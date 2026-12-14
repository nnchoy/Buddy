/* 界面文案字典 / UI string dictionary
 *
 * 新增语言：在 DICT 里加一份同 key 的对象，并在 index.html 的 .lang-switch
 * 里加一个 data-lang 按钮即可。key 缺失时会回退到 zh，再回退到 key 本身，
 * 所以漏翻只会看到中文，不会看到 undefined。
 */
(function (global) {
  'use strict';

  const DICT = {
    zh: {
      'app.title': 'Buddy · 个人语音助手',

      'ws.connecting': '连接中',
      'ws.connected': '已连接',
      'ws.disconnected': '断开，重连中',
      'ws.error': '连接错误',

      'top.voice': '语音',
      'top.model': '模型',
      'top.modelDash': '模型 —',

      'btn.voice.start': '开始语音对话',
      'btn.voice.stop': '停止语音对话',
      'btn.stop': '打断',
      'btn.quit': '退出',
      'btn.quit.title': '停止 Buddy 服务并关闭',
      'btn.send': '发送',

      'aside.status': '运行状态',
      'aside.lastTurn': '上一轮指标',
      'aside.plugins': '插件',
      'aside.events': '事件流',

      'kv.session': '会话',
      'kv.voice': '语音状态',
      'kv.noise': '噪声底',
      'kv.tts': '音频后端',
      'kv.plugins': '插件数',
      'kv.asr': 'ASR',
      'kv.firstToken': '首 token',
      'kv.firstAudio': '首音频',
      'kv.total': '总耗时',

      'footer.placeholder': '说点什么，或按 Enter 发送（Shift+Enter 换行）',

      'voice.listening': '监听中',
      'voice.idle': '未启动',
      'voice.speaking': '播报中',
      'voice.thinking': '思考中',
      'voice.running': '运行中',
      'voice.starting': '启动中',

      'note.interrupted': '已打断',
      'note.error': '出错了：{msg}',
      'note.toolCall': '调用工具：{name}',
      'note.voiceFailed': '语音操作失败：{msg}',
      'note.sendFailed': '发送失败',
      'note.busy': '正在处理上一轮，请先打断或等待',

      'meta.turn': '首token {tok}ms · LLM {llm}ms · 总 {total}ms',

      'log.hello': '{n} 个插件',
      'log.plugins': '插件',

      'confirm.quit': '退出 Buddy？语音服务会停止，未保存的对话仍在本地数据库里。',
      'quit.title': 'Buddy 已退出',
      'quit.desc': '可以直接关闭这个窗口，需要时再双击桌面图标。',

      'err.empty': '没有输入内容'
    },

    en: {
      'app.title': 'Buddy · Personal Voice Assistant',

      'ws.connecting': 'Connecting',
      'ws.connected': 'Connected',
      'ws.disconnected': 'Disconnected, retrying',
      'ws.error': 'Connection error',

      'top.voice': 'Voice',
      'top.model': 'Model',
      'top.modelDash': 'Model —',

      'btn.voice.start': 'Start voice chat',
      'btn.voice.stop': 'Stop voice chat',
      'btn.stop': 'Interrupt',
      'btn.quit': 'Quit',
      'btn.quit.title': 'Stop the Buddy service and close',
      'btn.send': 'Send',

      'aside.status': 'Status',
      'aside.lastTurn': 'Last turn',
      'aside.plugins': 'Plugins',
      'aside.events': 'Event log',

      'kv.session': 'Session',
      'kv.voice': 'Voice state',
      'kv.noise': 'Noise floor',
      'kv.tts': 'TTS backend',
      'kv.plugins': 'Plugins',
      'kv.asr': 'ASR',
      'kv.firstToken': 'First token',
      'kv.firstAudio': 'First audio',
      'kv.total': 'Total',

      'footer.placeholder': 'Type a message — Enter to send, Shift+Enter for a new line',

      'voice.listening': 'Listening',
      'voice.idle': 'Off',
      'voice.speaking': 'Speaking',
      'voice.thinking': 'Thinking',
      'voice.running': 'Running',
      'voice.starting': 'Starting',

      'note.interrupted': 'Interrupted',
      'note.error': 'Error: {msg}',
      'note.toolCall': 'Calling tool: {name}',
      'note.voiceFailed': 'Voice action failed: {msg}',
      'note.sendFailed': 'Send failed',
      'note.busy': 'Still working on the previous turn — interrupt or wait',

      'meta.turn': 'first token {tok}ms · LLM {llm}ms · total {total}ms',

      'log.hello': '{n} plugins',
      'log.plugins': 'plugins',

      'confirm.quit': 'Quit Buddy? Voice stops here; unsaved turns stay in the local database.',
      'quit.title': 'Buddy has exited',
      'quit.desc': 'You can close this window. Double-click the desktop icon to start again.',

      'err.empty': 'Empty input'
    }
  };

  const STORAGE_KEY = 'buddy.ui.lang';
  let current = 'zh';
  const listeners = [];

  function normalize(lang) {
    const s = String(lang || '').toLowerCase();
    if (s.startsWith('en')) return 'en';
    if (s.startsWith('zh')) return 'zh';
    return '';
  }

  function detect() {
    try {
      const saved = normalize(localStorage.getItem(STORAGE_KEY));
      if (saved) return saved;
    } catch (e) { /* 隐私模式禁用 localStorage */ }
    const guess = normalize(navigator.language || (navigator.languages || [])[0]);
    return guess || 'zh';
  }

  function t(key, vars) {
    const table = DICT[current] || DICT.zh;
    let s = Object.prototype.hasOwnProperty.call(table, key) ? table[key]
          : (Object.prototype.hasOwnProperty.call(DICT.zh, key) ? DICT.zh[key] : key);
    if (vars) {
      s = s.replace(/\{(\w+)\}/g, (m, k) =>
        Object.prototype.hasOwnProperty.call(vars, k) ? String(vars[k]) : m);
    }
    return s;
  }

  function locale() {
    return current === 'en' ? 'en-US' : 'zh-CN';
  }

  function apply() {
    document.documentElement.lang = current === 'en' ? 'en' : 'zh-CN';
    document.title = t('app.title');

    document.querySelectorAll('[data-i18n]').forEach(function (el) {
      el.textContent = t(el.getAttribute('data-i18n'));
    });
    document.querySelectorAll('[data-i18n-ph]').forEach(function (el) {
      el.setAttribute('placeholder', t(el.getAttribute('data-i18n-ph')));
    });
    document.querySelectorAll('[data-i18n-title]').forEach(function (el) {
      el.setAttribute('title', t(el.getAttribute('data-i18n-title')));
    });
    document.querySelectorAll('.lang-switch button').forEach(function (b) {
      b.classList.toggle('active', b.getAttribute('data-lang') === current);
    });
  }

  function setLang(lang, persist) {
    const next = normalize(lang) || 'zh';
    current = next;
    if (persist !== false) {
      try { localStorage.setItem(STORAGE_KEY, next); } catch (e) { /* 忽略 */ }
    }
    apply();
    listeners.forEach(function (fn) {
      try { fn(next); } catch (e) { /* 单个监听器出错不影响其他 */ }
    });
  }

  global.I18N = {
    t: t,
    locale: locale,
    apply: apply,
    setLang: setLang,
    onChange: function (fn) { listeners.push(fn); },
    get lang() { return current; },
    init: function () { setLang(detect(), false); }
  };
})(window);
