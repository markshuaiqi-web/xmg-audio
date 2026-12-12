// XMG Audio · WebUI 前端逻辑
//
// 三条原则：
// 1. 所有展示都读后台真实数据（GET /state、/api/*），不在前端造状态。
// 2. 每个操作都有结果、错误原因和可执行的下一步（msg 区域）。
// 3. **密钥只单向提交**：提交后清空输入框，之后只显示「已配置」与脱敏标识。

const TOKEN = '__XMG_TOKEN__';
const HEADERS = { 'Content-Type': 'application/json', 'X-XMG-Token': TOKEN };

const esc = (x) => String(x ?? '').replace(/[<>&"]/g,
  (c) => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;' }[c]));

let state = {};
let activeVoiceKind = 'tts';
let protocols = { supported: {}, details: {} };

// ---------------------------------------------------------------- 请求

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: HEADERS, ...opts });
  let body = {};
  try { body = await res.json(); } catch { body = {}; }
  if (!res.ok) {
    const err = new Error(body.error || body.reason || `HTTP ${res.status}`);
    err.payload = body;
    err.status = res.status;
    throw err;
  }
  return body;
}

function msg(id, text, kind = 'info') {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text || '';
  el.className = 'msg' + (text ? ' show ' + kind : '');
  if (text) {
    clearTimeout(el._t);
    el._t = setTimeout(() => { el.className = 'msg'; }, 6000);
  }
}

// 统一的错误展示：把「原因 + 下一步」一起说出来
function showError(msgId, e) {
  const p = e.payload || {};
  const parts = [e.message];
  if (p.next_step) parts.push(p.next_step);
  msg(msgId, parts.join(' — '), 'bad');
}

// ---------------------------------------------------------------- 导航

document.getElementById('nav').addEventListener('click', (ev) => {
  const btn = ev.target.closest('button[data-page]');
  if (!btn) return;
  document.querySelectorAll('#nav button').forEach((b) => b.classList.toggle('on', b === btn));
  document.querySelectorAll('.page').forEach((p) => {
    p.classList.toggle('on', p.id === 'page-' + btn.dataset.page);
  });
});

// ---------------------------------------------------------------- 概览

function orbClass(phase) {
  if (phase === '通话中') return 'orb speaking';
  if (phase === '待唤醒') return 'orb listening';
  if (phase === '已暂停') return 'orb off';
  return 'orb off';
}

function renderOverview(s) {
  const phase = s.phase || '—';
  document.getElementById('phase').textContent = phase;
  document.getElementById('orb').className = orbClass(phase);

  const bits = [];
  if (s.version) bits.push('v' + s.version);
  if (s.uptime) bits.push('运行 ' + s.uptime + 's');
  if (s.mcp_url) bits.push('MCP 已启用');
  document.getElementById('phase-detail').textContent = bits.join(' · ') || '—';

  document.getElementById('stat-callable').textContent = s.agents_callable ?? 0;
  document.getElementById('stat-total').textContent = s.agents_total ?? 0;
  document.getElementById('stat-failed').textContent = s.agents_failed ?? 0;
  document.getElementById('stat-listen').textContent = s.listening ? '开' : '关';

  const call = s.call;
  if (call) {
    document.getElementById('call-line').textContent =
      '正在与「' + (call.agent_name || call.agent_id) + '」通话';
    const secs = call.duration ?? 0;
    document.getElementById('call-sub').textContent =
      '已 ' + secs + 's · 第 ' + (call.turn || 0) + ' 轮 · 会话 ' + (call.session_ref || '—');
    document.getElementById('btn-hangup').disabled = false;
  } else {
    document.getElementById('call-line').textContent = '没有进行中的通话';
    document.getElementById('call-sub').textContent = '喊唤醒词，或从下面选一位助手拨号。';
    document.getElementById('btn-hangup').disabled = true;
  }

  const sw = document.getElementById('sw-listen');
  sw.classList.toggle('on', !!s.listening);
  sw.setAttribute('aria-checked', String(!!s.listening));

  // 快捷拨号：只列可用的，通话中其它按钮禁用
  const list = s.callable_agents || [];
  const box = document.getElementById('quick-dial');
  if (!list.length) {
    box.innerHTML = '<div class="empty">还没有可呼叫的助手。到「我的 Agent」添加。</div>';
  } else {
    box.innerHTML = list.map((a) => {
      const active = call && call.agent_id === a.agent_id;
      const disabled = call && !active ? ' disabled' : '';
      const label = active ? '使用中' : '呼叫';
      return '<div class="agent">' +
        '<div class="who"><b>' + esc(a.label) + '</b>' +
        (a.platform ? '<span class="tag">' + esc(a.platform) + '</span>' : '') +
        '<div class="meta">' + esc((a.wake_words || []).join(' / ') || '未设唤醒词') + '</div></div>' +
        '<div class="acts"><button class="primary sm" data-dial="' + esc(a.agent_id) + '"' +
        disabled + '>' + label + '</button></div></div>';
    }).join('');
    box.querySelectorAll('[data-dial]').forEach((b) => {
      b.addEventListener('click', () => dial(b.dataset.dial));
    });
  }
}

async function dial(agentId) {
  try {
    const out = await api('/api/dial', { method: 'POST', body: JSON.stringify({ agent_id: agentId }) });
    msg('msg-overview', '已接通「' + (out.call?.agent_name || agentId) + '」', 'ok');
  } catch (e) {
    showError('msg-overview', e);
  }
  refresh();
}

document.getElementById('btn-hangup').addEventListener('click', async () => {
  try {
    const out = await api('/api/hangup', { method: 'POST', body: '{}' });
    msg('msg-overview', out.hangup ? '已挂断（' + (out.label || '') + '）' : '没有进行中的通话', 'ok');
  } catch (e) {
    showError('msg-overview', e);
  }
  refresh();
});

document.getElementById('sw-listen').addEventListener('click', async () => {
  const on = !state.listening;
  try {
    await api('/api/listen', { method: 'POST', body: JSON.stringify({ on }) });
    msg('msg-overview', on ? '已开始监听' : '已暂停监听（麦克风未释放前仍占设备）', 'ok');
  } catch (e) {
    showError('msg-overview', e);
  }
  refresh();
});

// ---------------------------------------------------------------- 我的 Agent

const STAGE_TONE = {
  '可通话': 'ok', '验证中': 'warn', '待绑定': 'warn', '待连接': 'warn',
  '待授权': 'warn', '失败': 'bad', '离线': 'bad', '停用': 'bad',
  '过期': 'bad', '仅工具': '',
};

function renderAgents(s) {
  const box = document.getElementById('agent-list');
  const list = s.agents || [];
  if (!list.length) {
    box.innerHTML = '<div class="empty">还没有登记任何 Agent。点上面的「添加 Agent」生成接入指令。</div>';
    return;
  }
  box.innerHTML = list.map((a) => {
    const tone = STAGE_TONE[a.stage] || '';
    const words = (a.wake_words || []).join(' / ') || '未设唤醒词';
    const session = a.session_ref ? '会话 ' + a.session_ref : '未绑定会话';
    const callable = a.callable;
    return '<div class="agent">' +
      '<div class="who"><b>' + esc(a.name || a.agent_id) + '</b>' +
      '<span class="tag ' + tone + '">' + esc(a.stage || '—') + '</span>' +
      (a.platform ? '<span class="tag">' + esc(a.platform) + '</span>' : '') +
      '<div class="meta">' + esc(session) + ' · ' + esc(words) + '</div>' +
      '<div class="meta">' + esc(a.reason || '') + '</div></div>' +
      '<div class="acts">' +
      (callable
        ? '<button class="primary sm" data-dial="' + esc(a.agent_id) + '">拨号</button>'
        : '<button class="sm" data-verify="' + esc(a.agent_id) + '">测试连接</button>') +
      '<button class="sm" data-words="' + esc(a.agent_id) + '">改词</button>' +
      '<button class="sm" data-toggle="' + esc(a.agent_id) + '" data-enabled="' + (a.enabled ? '0' : '1') + '">' +
      (a.enabled ? '停用' : '启用') + '</button>' +
      '<button class="sm danger" data-remove="' + esc(a.agent_id) + '">移除</button>' +
      '</div></div>';
  }).join('');

  box.querySelectorAll('[data-dial]').forEach((b) => {
    b.addEventListener('click', () => dial(b.dataset.dial));
  });
  box.querySelectorAll('[data-verify]').forEach((b) => {
    b.addEventListener('click', () => verifyAgent(b.dataset.verify, b));
  });
  box.querySelectorAll('[data-words]').forEach((b) => {
    b.addEventListener('click', () => editWords(b.dataset.words));
  });
  box.querySelectorAll('[data-toggle]').forEach((b) => {
    b.addEventListener('click', () => toggleAgent(b.dataset.toggle, b.dataset.enabled === '1'));
  });
  box.querySelectorAll('[data-remove]').forEach((b) => {
    b.addEventListener('click', () => removeAgent(b.dataset.remove));
  });
}

async function editWords(agentId) {
  const cur = (state.agents || []).find((a) => a.agent_id === agentId) || {};
  const existing = (cur.wake_words || []).join('，');
  const input = prompt(
    '给「' + (cur.name || agentId) + '」设置专属唤醒词（多个用逗号分隔，建议 ≥4 字）：',
    existing
  );
  if (input === null) return;                      // 用户取消
  const words = input.split(/[，,\s]+/).map((w) => w.trim()).filter(Boolean);

  try {
    // 先校验冲突，冲突就不让它保存
    const check = await api('/api/wake/validate', {
      method: 'POST', body: JSON.stringify({ words, agent_id: agentId }),
    });
    if (!check.ok) {
      msg('msg-agent', '这些词不能保存：' + JSON.stringify(check.problems), 'bad');
      return;
    }
    if ((check.warnings || []).length) {
      msg('msg-agent', '提示：' + check.warnings.join('；'), 'warn');
    }
    await api('/api/agents/profile', {
      method: 'POST', body: JSON.stringify({ agent_id: agentId, wake_words: words }),
    });
    // 词改了要让运行中的识别器换新表，否则旧词还生效
    await api('/api/wake/refresh', { method: 'POST', body: '{}' });
    await refresh();
    msg('msg-agent', '唤醒词已更新并生效（无需重启）', 'ok');

    // F04：刚设了唤醒词但还没录声纹 → 引导去录入
    const sp = state.speaker || {};
    if (sp.enabled && !sp.enrolled) {
      const go = confirm(
        '声纹已启用但还没录入。\n现在去录三段，否则喊唤醒词也接不通。\n\n点「确定」跳到录入。'
      );
      if (go) {
        document.querySelector('#nav button[data-page="wake"]').click();
        setTimeout(() => {
          const card = document.getElementById('enroll-card');
          if (card) card.scrollIntoView({ behavior: 'smooth', block: 'center' });
          startEnroll();
        }, 150);
      }
    }
  } catch (e) {
    showError('msg-agent', e);
  }
}

async function verifyAgent(agentId, btn) {
  if (btn) { btn.disabled = true; btn.textContent = '验证中…'; }
  try {
    const out = await api('/api/agents/verify', {
      method: 'POST', body: JSON.stringify({ agent_id: agentId }),
    });
    msg('msg-agent', out.ok ? '验证通过，现在可以通话' : (out.detail || '验证未通过'), out.ok ? 'ok' : 'warn');
  } catch (e) {
    showError('msg-agent', e);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '测试连接'; }
  }
  refresh();
}

async function toggleAgent(agentId, enabled) {
  try {
    await api('/api/agents/enable', {
      method: 'POST', body: JSON.stringify({ agent_id: agentId, enabled }),
    });
    msg('msg-agent', enabled ? '已启用' : '已停用（不影响宿主会话）', 'ok');
  } catch (e) {
    showError('msg-agent', e);
  }
  refresh();
}

async function removeAgent(agentId) {
  if (!confirm('移除这个 Agent 的网关绑定？宿主里的会话与历史不会被删除。')) return;
  try {
    const out = await api('/api/agents/remove', {
      method: 'POST', body: JSON.stringify({ agent_id: agentId }),
    });
    msg('msg-agent', out.note || '已移除', 'ok');
  } catch (e) {
    showError('msg-agent', e);
  }
  refresh();
}

document.getElementById('btn-add-agent').addEventListener('click', async () => {
  try {
    const out = await api('/api/ticket', { method: 'POST', body: '{}' });
    const box = document.getElementById('ticket-box');
    box.style.display = '';
    const mcp = (state.mcp_url || '').trim();
    const text = '请把本机 XMG 语音网关接入你当前项目：\n' +
      '1) 用 MCP 连接地址：' + (mcp || '(未启用)') + '\n' +
      '2) 调用工具 xmg_register，参数：\n' +
      '   ticket = ' + out.ticket + '\n' +
      '   agent_id = <你的稳定标识>\n' +
      '   platform = <hermes / dsh_next / workbuddy>\n' +
      '   project = <当前项目路径>\n' +
      '   session_ref = <原生会话标识>\n' +
      '   wake_words = ["小禾小禾"]\n' +
      '3) 完成后把 agent_id 回报给我。';
    document.getElementById('ticket-code').textContent = text;
    document.getElementById('ticket-expire').textContent =
      '有效期 ' + Math.round((out.ttl || 600) / 60) + ' 分钟，只能用一次。';
    document.getElementById('ticket-code').dataset.ticket = out.ticket;
    msg('msg-agent', '已生成接入指令，复制给目标项目里的 Agent。', 'ok');
  } catch (e) {
    showError('msg-agent', e);
  }
});

document.getElementById('btn-copy-ticket').addEventListener('click', () => {
  const text = document.getElementById('ticket-code').textContent;
  navigator.clipboard.writeText(text).then(
    () => msg('msg-agent', '已复制到剪贴板', 'ok'),
    () => msg('msg-agent', '复制失败，请手动选中复制', 'warn'),
  );
});

document.getElementById('btn-copy-mcp').addEventListener('click', () => {
  navigator.clipboard.writeText(document.getElementById('mcp-config').textContent).then(
    () => msg('msg-agent', '已复制 MCP 配置', 'ok'),
    () => msg('msg-agent', '复制失败，请手动复制', 'warn'),
  );
});

async function loadMcpConfig() {
  try {
    const out = await api('/api/mcp/config');
    document.getElementById('mcp-config').textContent = JSON.stringify(out.json, null, 2);
    document.getElementById('set-mcp').textContent = out.url || '未启用';
  } catch (e) {
    document.getElementById('mcp-config').textContent = '未启用：' + e.message;
  }
}

// ---------------------------------------------------------------- 语音模型

document.getElementById('voice-tabs').addEventListener('click', (ev) => {
  const btn = ev.target.closest('button[data-kind]');
  if (!btn) return;
  activeVoiceKind = btn.dataset.kind;
  document.querySelectorAll('#voice-tabs button').forEach((b) => b.classList.toggle('on', b === btn));
  renderProtocols();
  renderVoiceList();
});

function renderProtocols() {
  const supported = protocols.supported[activeVoiceKind] || [];
  const details = protocols.details || {};
  const sel = document.getElementById('v-protocol');
  sel.innerHTML = supported.map((p) => {
    const d = details[p] || {};
    return '<option value="' + esc(p) + '">' + esc(d.label || p) + '</option>';
  }).join('');
  updateProtocolHint();
}

function updateProtocolHint() {
  const sel = document.getElementById('v-protocol');
  const d = (protocols.details || {})[sel.value] || {};
  const bits = [];
  if (d.note) bits.push(d.note);
  bits.push(d.needs_key === 'yes' ? '需要 API Key' : '不需要 Key');
  document.getElementById('v-protocol-hint').textContent = bits.join(' · ');
}

document.getElementById('v-protocol').addEventListener('change', updateProtocolHint);

function renderVoiceList() {
  const list = (state.voices || []).filter((s) => s.kind === activeVoiceKind);
  const box = document.getElementById('voice-list');
  const names = { asr: '语音识别', tts: '语音合成', realtime: '实时通话' };
  document.getElementById('voice-heading').textContent = names[activeVoiceKind] + '服务';

  if (!list.length) {
    box.innerHTML = '<div class="empty">这一区还没有服务。</div>';
    return;
  }
  box.innerHTML = list.map((s) => {
    const configured = s.credential_configured;
    const tone = !s.enabled ? 'bad' : (s.protocol_supported ? 'ok' : 'warn');
    const stateText = !s.enabled ? '已停用' : (s.protocol_supported ? '可用' : '协议未实现');
    return '<div class="service">' +
      '<div class="head"><b>' + esc(s.name) + '</b>' +
      '<span class="tag ' + tone + '">' + stateText + '</span>' +
      (s.default ? '<span class="tag ok">默认</span>' : '') +
      '</div>' +
      '<div class="meta" style="font-size:11.5px;color:var(--muted-foreground);margin-top:3px">' +
      esc(s.protocol) + (s.base_url ? ' · ' + esc(s.base_url) : '') + '</div>' +
      '<div class="meta" style="font-size:11.5px;color:var(--muted-foreground)">' +
      '凭据：' + (configured ? '已配置 ' + esc(s.credential_masked || '') : '未配置') + '</div>' +
      '<div class="row" style="margin-top:6px">' +
      '<button class="sm" data-test="' + esc(s.service_id) + '">测试</button>' +
      '<button class="sm" data-default="' + esc(s.service_id) + '">设为默认</button>' +
      '<button class="sm" data-clear="' + esc(s.service_id) + '">清除密钥</button>' +
      '<div class="grow"></div>' +
      '<button class="sm danger" data-del="' + esc(s.service_id) + '">删除</button>' +
      '</div></div>';
  }).join('');

  box.querySelectorAll('[data-test]').forEach((b) => {
    b.addEventListener('click', () => testVoice(b.dataset.test));
  });
  box.querySelectorAll('[data-default]').forEach((b) => {
    b.addEventListener('click', () => setDefaultVoice(b.dataset.default));
  });
  box.querySelectorAll('[data-clear]').forEach((b) => {
    b.addEventListener('click', () => clearVoiceSecret(b.dataset.clear));
  });
  box.querySelectorAll('[data-del]').forEach((b) => {
    b.addEventListener('click', () => removeVoice(b.dataset.del));
  });
}

async function testVoice(serviceId) {
  try {
    const out = await api('/api/voices/test', {
      method: 'POST', body: JSON.stringify({ service_id: serviceId }),
    });
    msg('msg-voice', (out.ok ? '可用：' : '不可用：') + (out.detail || ''), out.ok ? 'ok' : 'warn');
  } catch (e) {
    showError('msg-voice', e);
  }
}

async function setDefaultVoice(serviceId) {
  try {
    await api('/api/voices/default', { method: 'POST', body: JSON.stringify({ service_id: serviceId }) });
    msg('msg-voice', '已设为默认', 'ok');
  } catch (e) {
    showError('msg-voice', e);
  }
  refresh();
}

async function clearVoiceSecret(serviceId) {
  if (!confirm('清除这个服务的密钥？服务会变成未配置状态。')) return;
  try {
    await api('/api/voices/clear-secret', { method: 'POST', body: JSON.stringify({ service_id: serviceId }) });
    msg('msg-voice', '密钥已清除', 'ok');
  } catch (e) {
    showError('msg-voice', e);
  }
  refresh();
}

async function removeVoice(serviceId) {
  try {
    const out = await api('/api/voices/remove', {
      method: 'POST', body: JSON.stringify({ service_id: serviceId }),
    });
    if (out.blocked) {
      const names = (out.referenced_by || []).map((r) => r.name).join('、');
      msg('msg-voice', '还在被使用：' + names + '。' + (out.next_step || ''), 'warn');
      return;
    }
    msg('msg-voice', '已删除', 'ok');
  } catch (e) {
    showError('msg-voice', e);
  }
  refresh();
}

document.getElementById('btn-add-voice').addEventListener('click', async () => {
  const protocol = document.getElementById('v-protocol').value;
  const body = {
    kind: activeVoiceKind,
    protocol,
    name: document.getElementById('v-name').value.trim() || protocol,
    base_url: document.getElementById('v-base').value.trim(),
    model: document.getElementById('v-model').value.trim(),
    voice: document.getElementById('v-voice').value.trim(),
    api_key: document.getElementById('v-key').value,
  };
  try {
    await api('/api/voices', { method: 'POST', body: JSON.stringify(body) });
    // 密钥提交后立刻清空输入框
    document.getElementById('v-key').value = '';
    document.getElementById('v-name').value = '';
    document.getElementById('v-base').value = '';
    document.getElementById('v-model').value = '';
    document.getElementById('v-voice').value = '';
    msg('msg-voice', '已添加。密钥只保存在服务端。', 'ok');
  } catch (e) {
    showError('msg-voice', e);
  }
  refresh();
});

// ---------------------------------------------------------------- 唤醒与声纹

function renderWake(s) {
  const words = s.words || [];
  document.getElementById('wake-count').textContent = words.length + ' 个唤醒词';
  const box = document.getElementById('wake-words');
  if (!words.length) {
    box.innerHTML = '<div class="empty">还没有唤醒词。先让身份进入「可通话」并设置专属词。</div>';
  } else {
    box.innerHTML = words.map((w) => {
      const agent = (s.routes || {})[w] || '';
      return '<div class="row"><div class="grow"><span class="mono">' + esc(w) +
        '</span></div><span class="tag">' + esc(agent) + '</span></div>';
    }).join('');
  }
  const sp = s.speaker || {};
  const sw = document.getElementById('sw-speaker');
  sw.classList.toggle('on', !!sp.enabled);
  sw.setAttribute('aria-checked', String(!!sp.enabled));
  document.getElementById('speaker-reason').textContent = sp.reason || '—';
  if (sp.threshold) document.getElementById('speaker-threshold').value = sp.threshold;
  renderEnroll(sp);
}

document.getElementById('btn-wake-refresh').addEventListener('click', async () => {
  try {
    const out = await api('/api/wake/refresh', { method: 'POST', body: '{}' });
    if (out.ok) {
      msg('msg-wake', '词表已重建（第 ' + (out.generation || '?') + ' 版）' +
        ((out.warnings || []).length ? '；提示：' + out.warnings.join('；') : ''), 'ok');
    } else {
      msg('msg-wake', '未能重建：' + out.error, 'warn');
    }
  } catch (e) {
    showError('msg-wake', e);
  }
  refresh();
});

document.getElementById('btn-wake-test').addEventListener('click', async () => {
  const word = document.getElementById('wake-test-input').value.trim();
  if (!word) { msg('msg-wake', '先输入一个词', 'warn'); return; }
  try {
    const out = await api('/api/wake/test', { method: 'POST', body: JSON.stringify({ word }) });
    if (out.matched) {
      msg('msg-wake', '会拨给「' + (out.agent_name || out.agent_id) + '」（未真正拨号）', 'ok');
    } else {
      msg('msg-wake', '不会拨号：' + out.reason, 'warn');
    }
  } catch (e) {
    showError('msg-wake', e);
  }
});

// ---------------------------------------------------------------- 声纹录入（F04）

let enroll = { active: false, have: 0, needed: 3, busy: false };

function renderEnroll(sp) {
  const enrolled = !!sp.enrolled;
  const card = document.getElementById('enroll-card');
  const live = document.getElementById('enroll-live');
  const idle = document.getElementById('enroll-idle');
  const tag = document.getElementById('vp-tag');

  if (enroll.active) {
    live.style.display = '';
    idle.style.display = 'none';
    document.getElementById('enroll-progress').textContent =
      '第 ' + (enroll.have + 1) + ' / ' + enroll.needed + ' 段';
    document.getElementById('enroll-bar').style.width =
      Math.round((enroll.have / enroll.needed) * 100) + '%';
    document.getElementById('btn-rec-sample').textContent =
      enroll.busy ? '录音中…' : ('录第 ' + (enroll.have + 1) + ' 段');
    document.getElementById('btn-rec-sample').disabled = enroll.busy;
    return;
  }

  live.style.display = 'none';
  idle.style.display = '';
  if (enrolled) {
    document.getElementById('vp-status').textContent = '已录入声纹';
    document.getElementById('vp-hint').textContent =
      '启用后只有通过验证的声音能唤醒。可随时重录或删除。';
    tag.textContent = '已录入';
    tag.className = 'tag ok';
    document.getElementById('btn-rec-start').textContent = '重新录入';
    document.getElementById('btn-vp-verify').style.display = '';
    document.getElementById('btn-vp-delete').style.display = '';
  } else {
    document.getElementById('vp-status').textContent = '还没有录入声纹';
    document.getElementById('vp-hint').textContent =
      '录三段自己的声音，之后只有你本人能唤醒。';
    tag.textContent = '未录入';
    tag.className = 'tag warn';
    document.getElementById('btn-rec-start').textContent = '开始录入';
    document.getElementById('btn-vp-verify').style.display = 'none';
    document.getElementById('btn-vp-delete').style.display = 'none';
  }
}

async function startEnroll() {
  try {
    const out = await api('/api/speaker/enroll/begin', {
      method: 'POST', body: JSON.stringify({ needed: 3 }),
    });
    if (!out.ok) { msg('msg-enroll', out.error || '无法开始录入', 'bad'); return; }
    enroll = { active: true, have: 0, needed: out.needed || 3, busy: false };
    msg('msg-enroll', out.paused_listen ? '录入期间已暂停监听，结束后恢复' : '开始录入', 'info');
    renderEnroll(state.speaker || {});
  } catch (e) {
    showError('msg-enroll', e);
  }
}

async function recordSample() {
  if (enroll.busy) return;
  enroll.busy = true;
  renderEnroll(state.speaker || {});
  msg('msg-enroll', '正在录音，请说话…', 'info');
  try {
    const out = await api('/api/speaker/enroll/sample', { method: 'POST', body: '{}' });
    if (!out.ok) {
      msg('msg-enroll', out.error || '这一段没录好，重试即可', 'warn');
      enroll.busy = false;
      renderEnroll(state.speaker || {});
      return;
    }
    enroll.have = out.have || enroll.have + 1;
    if (out.done) {
      enroll = { active: false, have: 0, needed: 3, busy: false };
      msg('msg-enroll', '声纹已录入，立即生效', 'ok');
    } else {
      enroll.busy = false;
      msg('msg-enroll', '已录 ' + enroll.have + ' / ' + enroll.needed + ' 段，继续', 'ok');
    }
  } catch (e) {
    enroll.busy = false;
    showError('msg-enroll', e);
  }
  await refresh();
  loadSpeaker();
}

async function cancelEnroll() {
  enroll = { active: false, have: 0, needed: 3, busy: false };
  try {
    await api('/api/speaker/enroll/cancel', { method: 'POST', body: '{}' });
    msg('msg-enroll', '已取消；原有模板未被改动，监听已恢复', 'info');
  } catch (e) {
    showError('msg-enroll', e);
  }
  // 取消会恢复监听，状态要跟着刷新，否则界面还停在「已暂停」
  await refresh();
  await loadSpeaker();
  renderEnroll(state.speaker || {});
}

async function verifySpeaker() {
  msg('msg-enroll', '正在录音验证，请说话…', 'info');
  try {
    const out = await api('/api/speaker/verify-now', { method: 'POST', body: '{}' });
    if (out.ok) {
      msg('msg-enroll', '验证通过（相似度 ' + out.score + '）', 'ok');
    } else {
      msg('msg-enroll', '未通过：' + (out.reason || out.error || ''), 'bad');
    }
  } catch (e) {
    showError('msg-enroll', e);
  }
}

async function deleteSpeaker() {
  if (!confirm('删除声纹？删除后启用状态下会拒绝所有通话。')) return;
  try {
    const out = await api('/api/speaker/remove', { method: 'POST', body: '{}' });
    if (out.ok) msg('msg-enroll', '声纹已删除，文件和内存都已清空', 'ok');
    else msg('msg-enroll', out.error || '删除失败', 'bad');
  } catch (e) {
    showError('msg-enroll', e);
  }
  await refresh();
  loadSpeaker();
}

document.getElementById('btn-rec-start').addEventListener('click', startEnroll);
document.getElementById('btn-rec-sample').addEventListener('click', recordSample);
document.getElementById('btn-rec-cancel').addEventListener('click', cancelEnroll);
document.getElementById('btn-vp-verify').addEventListener('click', verifySpeaker);
document.getElementById('btn-vp-delete').addEventListener('click', deleteSpeaker);

document.getElementById('sw-speaker').addEventListener('click', async () => {
  const on = !(state.speaker && state.speaker.enabled);
  try {
    await api('/api/speaker', { method: 'POST', body: JSON.stringify({ enabled: on }) });
    if (on && !(state.speaker && state.speaker.enrolled)) {
      // 用户刚打开声纹但还没录入：直接引导去录，否则一切通话都会被拒
      msg('msg-speaker', '已启用，但还没录入声纹——现在去下面「声纹录入」录三段，否则无法接通。', 'warn');
      const card = document.getElementById('enroll-card');
      if (card) card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    } else {
      msg('msg-speaker', on ? '已启用声纹验证' : '已关闭声纹（任何人可唤醒）',
        on ? 'ok' : 'info');
    }
  } catch (e) {
    showError('msg-speaker', e);
  }
  refresh();
});

document.getElementById('btn-speaker-save').addEventListener('click', async () => {
  const threshold = Number(document.getElementById('speaker-threshold').value);
  try {
    await api('/api/speaker', { method: 'POST', body: JSON.stringify({ threshold }) });
    msg('msg-speaker', '阈值已保存（越界会自动收敛到 0.30–0.95）', 'ok');
  } catch (e) {
    showError('msg-speaker', e);
  }
  refresh();
});

// ---------------------------------------------------------------- 系统设置

function renderSettings(s) {
  document.getElementById('set-status').textContent = s.phase || '—';
  document.getElementById('set-version').textContent = 'v' + (s.version || '?');
  document.getElementById('set-port').textContent = s.port || '—';
  document.getElementById('set-mcp').textContent = s.mcp_url || '未启用';
}

document.getElementById('btn-restart').addEventListener('click', async () => {
  if (!confirm('重启后台服务？正在进行的通话会中断。')) return;
  try {
    const out = await api('/api/service/restart', { method: 'POST', body: '{}' });
    msg('msg-settings', out.restarting ? '已请求重启，稍后刷新页面' : '重启请求已发送', 'ok');
  } catch (e) {
    showError('msg-settings', e);
  }
});

// ---------------------------------------------------------------- 状态同步

function render(s) {
  state = s;
  renderOverview(s);
  renderAgents(s);
  renderVoiceList();
  renderWake(s);
  renderSettings(s);
}

async function refresh() {
  try {
    const s = await api('/state');
    const agents = await api('/api/agents');
    const wake = await api('/api/wake');
    const voices = await api('/api/voices');
    render({ ...s, agents: agents.agents, pending: agents.pending, ...wake, voices: voices.services });
  } catch (e) {
    document.getElementById('phase').textContent = '连接失败';
    document.getElementById('phase-detail').textContent = e.message;
  }
}

async function loadProtocols() {
  try {
    const out = await api('/api/voices/protocols');
    protocols = { supported: out.supported || {}, details: out.details || {} };
    renderProtocols();
  } catch { /* 忽略：页面仍可用 */ }
}

async function loadSpeaker() {
  try {
    const sp = await api('/api/speaker');
    state.speaker = sp;
    renderWake({ ...state, speaker: sp });
  } catch { /* 忽略 */ }
}

// SSE 优先，断线回退轮询
let pollTimer = null;
function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(refresh, 3000);
}

function connectEvents() {
  try {
    const es = new EventSource('/events?token=' + encodeURIComponent(TOKEN));
    es.onmessage = (ev) => {
      try {
        const snap = JSON.parse(ev.data);
        render({ ...state, ...snap });
      } catch { /* 忽略坏帧 */ }
    };
    es.onerror = () => { startPolling(); };
  } catch {
    startPolling();
  }
}

// ---------------------------------------------------------------- 启动

(async function boot() {
  await loadProtocols();
  await refresh();
  await loadMcpConfig();
  await loadSpeaker();
  connectEvents();
  setInterval(loadSpeaker, 5000);
})();
