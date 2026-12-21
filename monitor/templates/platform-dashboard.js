/* SwiftDedup · 平台监控面板公共脚本
 * 页面在加载本脚本前将 window.__DASHBOARD__ 填入 apiBase/profileUrl/latestCell/renderStats。 */
'use strict';

function $(s) { return document.querySelector(s); }

function clockOf(ts) {
  return ts == null ? '—' : new Date(ts * 1000).toTimeString().slice(0, 8);
}
function fmtCN(ts) {
  if (ts == null) return '—';
  const d = new Date(ts * 1000);
  return `${d.getMonth() + 1}月${d.getDate()}日 ${d.toTimeString().slice(0, 5)}`;
}
function fmtHeart(s) {
  if (s == null) return '—';
  if (s < 60) return '1分钟内';
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  if (h) return m ? `${h}小时${m}分钟` : `${h}小时`;
  return `${m}分钟`;
}

let paused = false, lvOn = {DEBUG: true, INFO: true, WARNING: true, ERROR: true};
let buf = [], total = 0, q = '', cfgApplied = false;
let pollMs = 3000, pollTimer = null;
var zhColl = ('Intl' in window) ? new Intl.Collator('zh-CN') : null;
const LV_ORDER = ['DEBUG', 'INFO', 'WARNING', 'ERROR'];
const dotColors = {capture: 'var(--green)', warn: 'var(--yellow)', info: 'var(--accent)'};

function applyCfgLevel(lv) {
  let idx = LV_ORDER.indexOf((lv || 'DEBUG').toUpperCase());
  if (idx < 0) idx = 0;
  document.querySelectorAll('[data-lv]').forEach(b => {
    const on = LV_ORDER.indexOf(b.dataset.lv) >= idx;
    lvOn[b.dataset.lv] = on;
    b.classList.toggle('on', on);
  });
}

// 只在内容真的变化时才重写 innerHTML，避免每次轮询把 <a> 链接拆掉
function setHTML(el, html) {
  if (el.__h !== html) { el.__h = html; el.innerHTML = html; }
}

function pollBtns() {
  return [1000, 3000, 5000, 10000, 0].map(ms =>
    '<span class="btn ' + (pollMs === ms ? 'on' : '') + '" data-ms="' + ms + '">' +
    (ms ? (ms / 1000) + 's' : '暂停') + '</span>'
  ).join('');
}

function setPoll(ms) {
  pollMs = ms;
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  if (ms) pollTimer = setInterval(poll, ms);
  document.querySelectorAll('#hdr [data-ms]')
    .forEach(x => x.classList.toggle('on', Number(x.dataset.ms) === pollMs));
}

function renderAccounts(d) {
  const D = window.__DASHBOARD__;
  const accts = (d.accounts || []).slice();
  const testLast = (a, b) => {
    const da = /^\d/.test(a.name), db = /^\d/.test(b.name);
    if (da !== db) return da ? 1 : -1;
    return zhColl ? zhColl.compare(a.name, b.name) : a.name.localeCompare(b.name);
  };
  accts.sort(testLast);
  const nameCell = a => /^\d/.test(a.name) ? a.name :
    `<a class="plink" href="${D.profileUrl(a.uid)}" target="_blank" rel="noopener">${a.name}</a>`;
  const newCls = v => v > 0 ? 'fresh' : 'dim';
  setHTML($('#acct tbody'), accts.map(a =>
    `<tr><td>${nameCell(a)}</td><td style="color:var(--dim)">${a.uid}</td>` +
    `<td>${a.req_total || 0}</td>` +
    `<td class="${newCls(a.today_new)}">${a.today_new || 0}</td>` +
    `<td class="small">${D.latestCell(a)}</td></tr>`).join(''));
}

async function poll() {
  try {
    const D = window.__DASHBOARD__;
    const r = await fetch(D.apiBase + '/stats');
    const d = await r.json();
    const sys = d.system, mem = sys.memory;
    if (!cfgApplied) { applyCfgLevel(d.page_level); cfgApplied = true; }
    $('#tstamp').textContent = clockOf(d.ts);
    setHTML($('#hdr'),
      `<span class="tag" style="border:none;padding-left:2px">刷新</span>` + pollBtns());
    setHTML($('#sys'), D.renderStats(d, sys));
    renderAccounts(d);
    const others = d.others || [];
    $('#othersPanel').style.display = others.length ? '' : 'none';
    setHTML($('#othert tbody'), others.map(o =>
      `<tr><td>${o.name}</td>` +
      `<td>${o.count}</td>` +
      `<td>${o.last || '—'}</td></tr>`).join(''));
    setHTML($('#events'), d.events.map(e =>
      `<div class="event"><span class="e-time">${e.t}</span>` +
      `<span class="e-dot" style="background:${dotColors[e.kind] || 'var(--accent)'}"></span>` +
      `<span>${e.msg}</span></div>`).join(''));
  } catch (e) {
    $('#tstamp').textContent = '⚠️ 拉取失败';
  }
}

function renderLog(stick = true) {
  const k = (q || '').toLowerCase();
  $('#log').innerHTML = buf.filter(x =>
    lvOn[x.lv] && (!k || x.msg.toLowerCase().includes(k) || x.t.includes(k)))
    .slice(-300)
    .map(x => `<div class="ll"><span class="t">${x.t}</span> | ` +
      `<span class="lv-${x.lv}">${(x.lv + '      ').slice(0, 7)}</span> ${x.msg}</div>`).join('');
  const el = $('#log');
  if (stick) el.scrollTop = el.scrollHeight;
  $('#preset').textContent = `显示 ${el.childElementCount} / 总 ${total}`;
}

window.SwiftDashboard = {
  start() {
    const D = window.__DASHBOARD__;
    $('#hdr').addEventListener('click', e => {
      const b = e.target.closest('[data-ms]');
      if (b) setPoll(Number(b.dataset.ms));
    });
    $('#pause').onclick = e => { paused = !paused; e.target.classList.toggle('on', !paused); };
    document.querySelectorAll('[data-lv]').forEach(b => b.onclick = () => {
      lvOn[b.dataset.lv] = !lvOn[b.dataset.lv];
      b.classList.toggle('on', lvOn[b.dataset.lv]);
      renderLog(false);
    });
    $('#q').oninput = e => { q = e.target.value; renderLog(false); };
    const es = new EventSource(D.apiBase + '/api/events/stream');
    es.onopen = () => $('#preset').classList.add('badge');
    es.onerror = () => $('#preset').classList.remove('badge');
    es.onmessage = ev => {
      try {
        const it = JSON.parse(ev.data);
        buf.push(it); if (buf.length > 600) buf.shift(); total++;
        if (!paused) renderLog();
      } catch (e) { /* ignore malformed */ }
    };
    setPoll(3000);
    poll();
  },
};
