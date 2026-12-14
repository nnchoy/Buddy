/* Buddy 前端逻辑 / front-end logic
 *
 * 所有可见文案都走 I18N.t()，切换语言时 refreshDynamic() 会重画跟随状态变化的
 * 文字（连接状态、语音状态、主按钮），静态文字由 I18N.apply() 负责。
 */
(function () {
  'use strict';

  const t = (k, v) => window.I18N.t(k, v);
  const chat = document.getElementById('chat');
  const eventsBox = document.getElementById('events');
  const input = document.getElementById('input');
  const btnVoice = document.getElementById('btnVoice');

  let botBubble = null;
  let sessionId = null;

  /* ---------- 状态快照，供切换语言后重画 ---------- */
  const ui = { ws: 'connecting', voice: 'idle' };

  function addMsg(cls, text) {
    const d = document.createElement('div');
    d.className = 'msg ' + cls;
    d.textContent = text;
    chat.appendChild(d);
    chat.scrollTop = chat.scrollHeight;
    return d;
  }

  function note(text) {
    const d = document.createElement('div');
    d.className = 'msg sys';
    d.textContent = text;
    chat.appendChild(d);
    chat.scrollTop = chat.scrollHeight;
    return d;
  }

  function logEvent(type, detail) {
    const row = document.createElement('div');
    const time = new Date().toLocaleTimeString(window.I18N.locale(), { hour12: false });
    row.innerHTML = '<span class="tag"></span> ';
    row.firstChild.textContent = time;
    row.appendChild(document.createTextNode(' ' + type + (detail ? ' · ' + detail : '')));
    eventsBox.prepend(row);
    while (eventsBox.children.length > 120) eventsBox.lastChild.remove();
  }

  const fmt = v => (v === undefined || v === null || v === '') ? '—' : v;

  /* ---------- WebSocket ---------- */
  let ws;
  let wsTimer = null;

  function connect() {
    ws = new WebSocket(`ws://${location.host}/ws`);
    ws.onopen = () => { setWs('connected'); };
    ws.onclose = () => {
      setWs('disconnected');
      clearTimeout(wsTimer);
      wsTimer = setTimeout(connect, 1500);
    };
    ws.onerror = () => setWs('error');
    ws.onmessage = ev => {
      let e; try { e = JSON.parse(ev.data); } catch { return; }
      handle(e);
    };
  }

  function setWs(state) {
    ui.ws = state;
    const ok = state === 'connected';
    document.getElementById('wsDot').className = 'dot ' + (ok ? 'on' : 'err');
    document.getElementById('wsText').textContent = t('ws.' + state);
  }

  function setVoice(state) {
    ui.voice = state || 'idle';
    const map = {
      listening: ['on', 'voice.listening'], idle: ['', 'voice.idle'],
      speaking: ['busy', 'voice.speaking'], thinking: ['busy', 'voice.thinking'],
      running: ['on', 'voice.running'], starting: ['busy', 'voice.starting']
    };
    const entry = map[state];
    const cls = entry ? entry[0] : 'busy';
    const label = entry ? t(entry[1]) : (state || '—');

    document.getElementById('voiceDot').className = 'dot ' + cls;
    document.getElementById('voiceText').textContent = label;
    document.getElementById('sVoice').textContent = state || '—';

    // 主按钮跟状态走：任何一个「活着」的语音状态都算已开启
    const active = ['listening', 'speaking', 'thinking', 'running', 'starting'].includes(state);
    btnVoice.classList.toggle('on', active);
    btnVoice.textContent = t(active ? 'btn.voice.stop' : 'btn.voice.start');
  }

  /* 语言切换后，重画所有跟状态绑定的文字 */
  function refreshDynamic() {
    setWs(ui.ws);
    setVoice(ui.voice);
    const llm = (document.getElementById('modelPill').dataset.name || '');
    document.getElementById('modelPill').textContent =
      llm ? llm : t('top.modelDash');
  }
  window.I18N.onChange(refreshDynamic);

  /* ---------- 事件处理 ---------- */
  function handle(e) {
    const p = e.payload || {};
    if (e.session_id && !sessionId) sessionId = e.session_id;
    if (p.session_id && !sessionId) sessionId = p.session_id;

    switch (e.event_type) {
      case 'system.hello':
        if (p.voice) setVoice(p.voice.running ? 'running' : 'idle');
        renderPlugins(p.plugins || []);
        logEvent('hello', t('log.hello', { n: (p.plugins || []).length }));
        break;

      case 'user.message.final':
        botBubble = null;
        addMsg('user', p.text);
        break;

      case 'assistant.response.delta':
        if (!botBubble) {
          botBubble = addMsg('bot', '');
          botBubble.classList.add('streaming');
        }
        botBubble.textContent += p.text;
        chat.scrollTop = chat.scrollHeight;
        break;

      case 'assistant.turn.completed': {
        const m = p.metrics || {};
        if (!botBubble) { botBubble = addMsg('bot', p.text || ''); }
        botBubble.classList.remove('streaming');
        const meta = document.createElement('div');
        meta.className = 'meta';
        meta.textContent = t('meta.turn', {
          tok: fmt(m.first_token_ms), llm: fmt(m.llm_ms), total: fmt(m.total_ms)
        });
        botBubble.appendChild(meta);
        botBubble = null;
        setMetric(m);
        logEvent('turn.completed', fmt(m.total_ms) + 'ms');
        break;
      }

      case 'task.cancelled':
        if (botBubble) { botBubble.classList.remove('streaming'); botBubble = null; }
        note(t('note.interrupted'));
        logEvent('task.cancelled', p.reason || '');
        break;

      case 'task.failed':
        if (botBubble) { botBubble.classList.remove('streaming'); botBubble = null; }
        addMsg('sys', t('note.error', { msg: p.error || '—' }));
        logEvent('task.failed', p.error || '');
        break;

      case 'voice.state':
        setVoice(p.state);
        logEvent('voice.state', p.state);
        break;

      case 'tool.call.requested':
        logEvent('tool →', p.plugin_id);
        note(t('note.toolCall', { name: p.plugin_id }));
        break;

      case 'tool.call.failed':
        logEvent('tool ✗', p.plugin_id + ' ' + (p.reason || ''));
        break;

      case 'assistant.audio.started':
        logEvent('audio', 'first audio ' + fmt(p.first_audio_ms) + 'ms');
        document.getElementById('mAudio').textContent = fmt(p.first_audio_ms) + 'ms';
        break;

      case 'system.health':
        if ((p.unhealthy || []).length) logEvent('health ✗', p.unhealthy.join(','));
        break;
    }
  }

  function setMetric(m) {
    document.getElementById('mAsr').textContent = fmt(m.asr_ms) + (m.asr_ms ? 'ms' : '');
    document.getElementById('mTok').textContent = fmt(m.first_token_ms) + (m.first_token_ms ? 'ms' : '');
    document.getElementById('mAudio').textContent = fmt(m.first_audio_ms) + (m.first_audio_ms ? 'ms' : '');
    document.getElementById('mTotal').textContent = fmt(m.total_ms) + (m.total_ms ? 'ms' : '');
  }

  function renderPlugins(list) {
    const box = document.getElementById('plugins');
    box.innerHTML = '';
    list.forEach(p => {
      const row = document.createElement('div');
      row.className = 'kv';
      const name = document.createElement('span');
      name.textContent = p.name;
      const caps = document.createElement('span');
      caps.style.color = p.healthy ? 'var(--ok)' : 'var(--err)';
      caps.textContent = (p.capabilities || []).join(', ');
      row.append(name, caps);
      box.appendChild(row);
    });
    document.getElementById('sPlugins').textContent = list.length;

    const llm = list.find(p => (p.plugin_id || '').startsWith('llm.'));
    const pill = document.getElementById('modelPill');
    pill.dataset.name = llm ? llm.name : '';
    pill.textContent = llm ? llm.name : t('top.modelDash');
  }

  /* ---------- 交互 ---------- */
  async function send() {
    const text = input.value.trim();
    if (!text) return;
    input.value = '';
    try {
      const r = await fetch('/api/chat', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, session_id: sessionId, lang: window.I18N.lang })
      });
      const data = await r.json();
      if (!data.ok) {
        note(data.code === 'busy' ? t('note.busy')
             : data.code === 'empty' ? t('err.empty')
             : t('note.error', { msg: data.error || '' }));
      } else if (data.session_id) sessionId = data.session_id;
    } catch (e) {
      note(t('note.error', { msg: e.message }));
    }
  }

  document.getElementById('btnSend').onclick = send;
  input.addEventListener('keydown', ev => {
    if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); send(); }
  });

  document.getElementById('btnStop').onclick = async () => {
    await fetch('/api/voice/interrupt', { method: 'POST' });
  };

  btnVoice.onclick = async () => {
    const running = btnVoice.classList.contains('on');
    btnVoice.disabled = true;
    try {
      const r = await fetch(running ? '/api/voice/stop' : '/api/voice/start', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ lang: window.I18N.lang })
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || d.ok === false) {
        note(t('note.voiceFailed', { msg: d.error || r.status }));
      }
    } catch (e) {
      note(t('note.voiceFailed', { msg: e.message }));
    } finally {
      btnVoice.disabled = false;
      setTimeout(poll, 500);          // 立刻回读真实状态，按钮不靠猜
    }
  };

  document.getElementById('btnQuit').onclick = async () => {
    if (!confirm(t('confirm.quit'))) return;
    try { await fetch('/api/shutdown', { method: 'POST' }); } catch (e) { /* 连接会被关闭 */ }
    document.body.innerHTML =
      '<div style="height:100%;display:flex;align-items:center;justify-content:center;' +
      'flex-direction:column;gap:10px;color:#8b93a4;font:14px/1.6 system-ui">' +
      '<div style="font-size:16px;color:#e6e9ef"></div><div></div></div>';
    const box = document.body.firstElementChild;
    box.children[0].textContent = t('quit.title');
    box.children[1].textContent = t('quit.desc');
  };

  /* ---------- 语言切换按钮 ---------- */
  document.querySelectorAll('.lang-switch button').forEach(b => {
    b.onclick = () => window.I18N.setLang(b.getAttribute('data-lang'));
  });

  /* ---------- 状态轮询 ---------- */
  async function poll() {
    try {
      const r = await fetch('/api/state' + (sessionId ? '?session_id=' + sessionId : ''));
      const s = await r.json();
      if (s.session_id) sessionId = s.session_id;
      document.getElementById('sessId').textContent = (s.session_id || '—').slice(0, 18);
      const v = s.voice || {};
      document.getElementById('sNoise').textContent = fmt(v.noise_floor);
      document.getElementById('sTts').textContent = fmt(v.last_tts_backend);
      renderPlugins(s.plugins || []);
      if (v.state) setVoice(v.state);
    } catch (e) { /* 轮询失败静默，WebSocket 会提示断线 */ }
  }

  window.I18N.init();
  refreshDynamic();
  setInterval(poll, 5000);
  connect();
  poll();
})();
