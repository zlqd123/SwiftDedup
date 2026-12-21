/* SwiftDedup · 公共主题 / 导航脚本
 * 主题偏好：auto（跟随系统）/ light / dark，存 localStorage。
 * 在 <head> 中同步加载，先解析主题再渲染，避免首屏闪烁。 */
(function () {
  'use strict';

  var KEY = 'swiftdedup.theme';
  var root = document.documentElement;
  var media = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  var pref = 'auto';

  try {
    var saved = localStorage.getItem(KEY);
    if (saved === 'light' || saved === 'dark' || saved === 'auto') pref = saved;
  } catch (e) { /* 隐私模式 / file:// 时忽略 */ }

  function resolved(p) {
    if (p === 'light' || p === 'dark') return p;
    return media && media.matches ? 'dark' : 'light';
  }

  function prefLabel(p) {
    return p === 'light' ? '浅色' : p === 'dark' ? '深色' : '跟随系统';
  }

  function prefText(p) {
    return p === 'light' ? '浅色' : p === 'dark' ? '深色' : '跟随';
  }

  function apply() {
    var theme = resolved(pref);
    root.setAttribute('data-theme', theme);
    root.style.colorScheme = theme;

    var btn = document.getElementById('themeToggle');
    if (!btn) return;
    var ico = btn.querySelector('.theme-ico');
    var lab = btn.querySelector('.theme-label');
    if (ico) ico.textContent = theme === 'dark' ? '☾' : '☀';
    if (lab) lab.textContent = prefText(pref);
    btn.dataset.pref = pref;
    var title = '主题：' + prefLabel(pref) + '（当前' + (theme === 'dark' ? '深色' : '浅色') + '，点击切换）';
    btn.title = title;
    btn.setAttribute('aria-label', '切换主题，当前' + prefLabel(pref));
  }

  function setPref(p) {
    pref = p === 'light' || p === 'dark' || p === 'auto' ? p : 'auto';
    try { localStorage.setItem(KEY, pref); } catch (e) { /* 忽略 */ }
    apply();
  }

  function cycle() {
    setPref(pref === 'auto' ? 'light' : pref === 'light' ? 'dark' : 'auto');
  }

  function markNav() {
    var p = location.pathname.replace(/\/+$/, '') || '/';
    var links = document.querySelectorAll('.mainnav a');
    for (var i = 0; i < links.length; i++) {
      var a = links[i];
      var href = a.getAttribute('href') || '';
      if (href.charAt(0) !== '/') continue;
      var h = href.replace(/\/+$/, '') || '/';
      var active = h === p || (h !== '/ui' && p.indexOf(h + '/') === 0);
      if (active) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    }
  }

  function bind() {
    var btn = document.getElementById('themeToggle');
    if (btn) {
      btn.addEventListener('click', cycle);
      apply();
    }
    markNav();
  }

  if (media) {
    if (media.addEventListener) media.addEventListener('change', apply);
    else if (media.addListener) media.addListener(apply);
  }

  window.addEventListener('storage', function (e) {
    if (e.key !== KEY) return;
    var v = e.newValue;
    pref = v === 'light' || v === 'dark' || v === 'auto' ? v : 'auto';
    apply();
  });

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();

  apply();
})();
