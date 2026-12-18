/* ===================== QDjob WebUI 公共脚本 ===================== */
(function () {
  'use strict';

  const APP = window.APP || {};

  // ---------- 主题 ----------
  function applyTheme(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('qdjob-theme', theme);
  }
  const themeBtn = document.getElementById('theme-btn');
  if (themeBtn) {
    themeBtn.addEventListener('click', function () {
      const order = ['auto', 'light', 'dark'];
      const cur = localStorage.getItem('qdjob-theme') || 'auto';
      const next = order[(order.indexOf(cur) + 1) % order.length];
      applyTheme(next);
      toast('主题已切换为: ' + ({ auto: '跟随系统', light: '浅色', dark: '深色' }[next]), 'ok');
    });
  }

  // ---------- 侧栏（移动端）----------
  const menuBtn = document.getElementById('menu-btn');
  const backdrop = document.getElementById('sidebar-backdrop');
  function closeSidebar() { document.body.classList.remove('sidebar-open'); }
  if (menuBtn) menuBtn.addEventListener('click', () => document.body.classList.toggle('sidebar-open'));
  if (backdrop) backdrop.addEventListener('click', closeSidebar);

  // ---------- Toast ----------
  const toastContainer = document.getElementById('toast-container');
  function toast(message, type) {
    if (!toastContainer) { console.log(message); return; }
    const el = document.createElement('div');
    el.className = 'toast ' + (type || 'info');
    el.textContent = message;
    toastContainer.appendChild(el);
    setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; }, 2600);
    setTimeout(() => el.remove(), 3000);
  }

  // ---------- Modal ----------
  const modalRoot = document.getElementById('modal-root');
  function openModal(html) {
    if (!modalRoot) return;
    modalRoot.innerHTML = '<div class="modal-backdrop"></div><div class="modal">' + html + '</div>';
    modalRoot.classList.add('open');
    const bd = modalRoot.querySelector('.modal-backdrop');
    if (bd) bd.addEventListener('click', closeModal);
  }
  function closeModal() {
    if (!modalRoot) return;
    modalRoot.classList.remove('open');
    modalRoot.innerHTML = '';
  }
  function confirmDialog(message, title) {
    return new Promise(function (resolve) {
      openModal(
        '<h3>' + escapeHtml(title || '确认') + '</h3>' +
        '<p>' + escapeHtml(message) + '</p>' +
        '<div class="modal-actions">' +
        '<button class="btn" id="dlg-cancel">取消</button>' +
        '<button class="btn danger" id="dlg-ok">确定</button>' +
        '</div>'
      );
      document.getElementById('dlg-cancel').onclick = function () { closeModal(); resolve(false); };
      document.getElementById('dlg-ok').onclick = function () { closeModal(); resolve(true); };
    });
  }

  // ---------- 内联状态提示（按钮附近持久显示） ----------
  function status(target, type, title, detail) {
    const el = typeof target === 'string' ? qs(target) : target;
    if (!el) return;
    const icons = { ok: '✅', err: '❌', warn: '⚠️', info: 'ℹ️' };
    el.innerHTML = '<div class="inline-msg ' + (type || 'info') + '">' +
      '<span class="icon">' + (icons[type] || icons.info) + '</span>' +
      '<div class="body"><div class="title">' + escapeHtml(title || '') + '</div>' +
      (detail ? '<div class="detail">' + detail + '</div>' : '') +
      '</div></div>';
  }

  function clearStatus(target) {
    const el = typeof target === 'string' ? qs(target) : target;
    if (el) el.innerHTML = '';
  }

  // ---------- 工具 ----------
  function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  // ---------- 轻量 Markdown 渲染（用于 GitHub Release 说明）----------
  function safeUrl(url) {
    const value = String(url || '').trim();
    return /^https?:\/\//i.test(value) ? value : '';
  }

  function renderEmphasis(source) {
    let text = String(source || '');
    text = text.replace(/~~([^~]+)~~/g, '<del>$1</del>');
    text = text.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    text = text.replace(/__([^_]+)__/g, '<strong>$1</strong>');
    text = text.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
    text = text.replace(/(^|[^_])_([^_\n]+)_/g, '$1<em>$2</em>');
    return text;
  }

  function renderInline(source) {
    if (source === null || source === undefined) return '';
    let text = escapeHtml(String(source));
    const stash = [];
    function hold(html) {
      stash.push(html);
      return '\u0000I' + (stash.length - 1) + '\u0000';
    }
    // 行内代码
    text = text.replace(/`([^`\n]+)`/g, function (m, code) {
      return hold('<code>' + code + '</code>');
    });
    // 图片
    text = text.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, function (m, alt, url) {
      const safe = safeUrl(url);
      if (!safe) return m;
      return hold('<img src="' + safe + '" alt="' + alt + '" loading="lazy">');
    });
    // Markdown 链接
    text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (m, label, url) {
      const safe = safeUrl(url);
      if (!safe) return m;
      return hold('<a href="' + safe + '" target="_blank" rel="noopener noreferrer">' +
        renderEmphasis(label) + '</a>');
    });
    // <https://...> 自动链接（转义后为 &lt;...&gt;）
    text = text.replace(/&lt;(https?:\/\/[^\s&]+(?:&amp;[^\s&]+)*)&gt;/g, function (m, url) {
      const safe = safeUrl(url);
      if (!safe) return m;
      return hold('<a href="' + safe + '" target="_blank" rel="noopener noreferrer">' + safe + '</a>');
    });
    // 裸链接
    text = text.replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, function (m, pre, url) {
      let trail = '';
      while (/[.,;:!?]$/.test(url)) {
        trail = url.slice(-1) + trail;
        url = url.slice(0, -1);
      }
      const safe = safeUrl(url);
      if (!safe) return m;
      return pre + hold('<a href="' + safe + '" target="_blank" rel="noopener noreferrer">' +
        safe + '</a>') + trail;
    });
    text = renderEmphasis(text);
    // 还原占位符（链接文本里可能还嵌套了行内代码等，多轮还原）
    for (let round = 0; round < 4; round++) {
      let changed = false;
      text = text.replace(/\u0000I(\d+)\u0000/g, function (m, idx) {
        changed = true;
        return stash[Number(idx)] || '';
      });
      if (!changed) break;
    }
    return text;
  }

  function splitTableRow(line) {
    return String(line || '').trim().replace(/^\|/, '').replace(/\|$/, '').split('|')
      .map(function (cell) { return cell.trim(); });
  }

  function renderMarkdown(source) {
    if (source === null || source === undefined) return '';
    let text = String(source).replace(/\r\n?/g, '\n');
    const codeBlocks = [];
    function extractFence(regex) {
      text = text.replace(regex, function (m, lang, code) {
        const language = String(lang || '').trim();
        const cls = language
          ? ' class="language-' + escapeHtml(language.replace(/[^0-9A-Za-z_+-]/g, '')) + '"' : '';
        codeBlocks.push('<pre class="md-code"><code' + cls + '>' +
          escapeHtml(String(code || '').replace(/\n$/, '')) + '</code></pre>');
        return '\n\u0000CODEBLOCK' + (codeBlocks.length - 1) + '\u0000\n';
      });
    }
    extractFence(/```[ \t]*([^\n`]*)\n([\s\S]*?)```/g);
    extractFence(/~~~[ \t]*([^\n~]*)\n([\s\S]*?)~~~/g);

    const lines = text.split('\n');
    const out = [];
    let i = 0;
    let paragraph = [];

    function isBlank(line) { return !line || !line.trim(); }
    function flushParagraph() {
      if (!paragraph.length) return;
      out.push('<p>' + paragraph.map(renderInline).join('<br>') + '</p>');
      paragraph = [];
    }
    function listInfo(line) {
      const m = /^(\s*)([-*+])\s+(.*)$/.exec(line);
      if (m) return { indent: m[1].length, ordered: false, text: m[3] };
      const o = /^(\s*)(\d+)[.)]\s+(.*)$/.exec(line);
      if (o) return { indent: o[1].length, ordered: true, text: o[3] };
      return null;
    }
    function parseList(start) {
      const first = listInfo(lines[start]);
      const baseIndent = first.indent;
      const ordered = first.ordered;
      let index = start;
      const items = [];
      while (index < lines.length) {
        const info = listInfo(lines[index]);
        if (!info) {
          if (!isBlank(lines[index]) && items.length) {
            const indent = lines[index].search(/\S/);
            if (indent > baseIndent) {
              items[items.length - 1].extra.push(lines[index].trim());
              index++;
              continue;
            }
          }
          break;
        }
        if (info.indent > baseIndent) {
          if (!items.length) break;
          const child = parseList(index);
          items[items.length - 1].children.push(child.html);
          index = child.next;
          continue;
        }
        if (info.indent < baseIndent || info.ordered !== ordered) break;
        let itemText = info.text;
        let task = null;
        const taskMatch = /^\[([ xX])\]\s+(.*)$/.exec(itemText);
        if (taskMatch) {
          task = taskMatch[1].toLowerCase() === 'x';
          itemText = taskMatch[2];
        }
        items.push({ text: itemText, children: [], extra: [], task: task });
        index++;
      }
      let html = ordered ? '<ol>' : '<ul>';
      items.forEach(function (item) {
        let content = item.task === null ? ''
          : '<input type="checkbox" disabled' + (item.task ? ' checked' : '') + '> ';
        content += renderInline(item.text);
        if (item.extra.length) content += '<br>' + item.extra.map(renderInline).join('<br>');
        html += '<li>' + content + item.children.join('') + '</li>';
      });
      html += ordered ? '</ol>' : '</ul>';
      return { html: html, next: index };
    }
    function alignAttr(value) {
      if (value === 'center') return ' style="text-align:center"';
      if (value === 'right') return ' style="text-align:right"';
      return '';
    }

    while (i < lines.length) {
      const line = lines[i];
      if (isBlank(line)) {
        flushParagraph();
        i++;
        continue;
      }
      let m = /^\u0000CODEBLOCK(\d+)\u0000$/.exec(line.trim());
      if (m) {
        flushParagraph();
        out.push(codeBlocks[Number(m[1])] || '');
        i++;
        continue;
      }
      m = /^(#{1,6})\s+(.*?)\s*#*\s*$/.exec(line);
      if (m) {
        flushParagraph();
        const level = m[1].length;
        out.push('<h' + level + '>' + renderInline(m[2]) + '</h' + level + '>');
        i++;
        continue;
      }
      if (/^\s{0,3}([-*_])\s*(?:\1\s*){2,}$/.test(line)) {
        flushParagraph();
        out.push('<hr>');
        i++;
        continue;
      }
      if (/^\s{0,3}>\s?/.test(line)) {
        flushParagraph();
        const quoted = [];
        while (i < lines.length && /^\s{0,3}>\s?/.test(lines[i])) {
          quoted.push(lines[i].replace(/^\s{0,3}>\s?/, ''));
          i++;
        }
        out.push('<blockquote>' + quoted.map(renderInline).join('<br>') + '</blockquote>');
        continue;
      }
      if (line.indexOf('|') >= 0 && i + 1 < lines.length &&
          /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(lines[i + 1])) {
        flushParagraph();
        const header = splitTableRow(line);
        const aligns = splitTableRow(lines[i + 1]).map(function (cell) {
          const left = cell.charAt(0) === ':';
          const right = cell.charAt(cell.length - 1) === ':';
          if (left && right) return 'center';
          return right ? 'right' : (left ? 'left' : '');
        });
        i += 2;
        const rows = [];
        while (i < lines.length && !isBlank(lines[i]) && lines[i].indexOf('|') >= 0) {
          rows.push(splitTableRow(lines[i]));
          i++;
        }
        let html = '<div class="md-table-wrap"><table class="md-table"><thead><tr>';
        header.forEach(function (cell, idx) {
          html += '<th' + alignAttr(aligns[idx]) + '>' + renderInline(cell) + '</th>';
        });
        html += '</tr></thead><tbody>';
        rows.forEach(function (row) {
          html += '<tr>';
          header.forEach(function (cell, idx) {
            html += '<td' + alignAttr(aligns[idx]) + '>' + renderInline(row[idx] || '') + '</td>';
          });
          html += '</tr>';
        });
        html += '</tbody></table></div>';
        out.push(html);
        continue;
      }
      if (listInfo(line)) {
        flushParagraph();
        const parsed = parseList(i);
        out.push(parsed.html);
        i = parsed.next;
        continue;
      }
      paragraph.push(line);
      i++;
    }
    flushParagraph();
    return out.join('');
  }

  // ---------- API ----------
  async function api(method, url, data, opts) {
    opts = opts || {};
    const headers = { 'Accept': 'application/json' };
    if (data !== undefined && data !== null) headers['Content-Type'] = 'application/json';
    if (APP.csrfToken) headers['X-CSRF-Token'] = APP.csrfToken;
    let resp;
    try {
      resp = await fetch(url, {
        method: method,
        headers: headers,
        credentials: 'same-origin',
        body: (data !== undefined && data !== null) ? JSON.stringify(data) : undefined,
      });
    } catch (e) {
      if (!opts.silent) toast('网络请求失败: ' + e.message, 'err');
      throw e;
    }
    if (resp.status === 401) {
      toast('登录已失效，正在跳转...', 'warn');
      setTimeout(() => { window.location.href = '/login'; }, 800);
      throw new Error('unauthorized');
    }
    let json = null;
    try { json = await resp.json(); } catch (e) { json = { ok: false, message: '服务器返回异常' }; }
    if (!json.ok && !opts.silent) toast(json.message || '操作失败', 'err');
    return json;
  }

  function qs(sel, root) { return (root || document).querySelector(sel); }
  function qsa(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  // 暴露到全局
  window.UI = {
    api, toast, openModal, closeModal, confirmDialog,
    escapeHtml, qs, qsa, applyTheme, solveCaptcha, status, clearStatus,
    renderMarkdown,
  };

  // ---------- 腾讯验证码（内嵌浏览器，替代 pywebview）----------
  var CAPTCHA_APPID = '1600000770';
  var captchaLoading = null;

  function ensureCaptchaScript() {
    if (window.TencentCaptcha) return Promise.resolve(true);
    if (captchaLoading) return captchaLoading;
    captchaLoading = new Promise(function (resolve) {
      var s = document.createElement('script');
      s.src = 'https://turing.captcha.qcloud.com/TJCaptcha.js';
      s.onload = function () { resolve(true); };
      s.onerror = function () { captchaLoading = null; resolve(false); };
      document.head.appendChild(s);
    });
    return captchaLoading;
  }

  /**
   * 触发腾讯验证码，成功返回 {randstr, ticket}；失败返回 null。
   * 若验证码脚本无法加载（网络受限），使用与原 template.html 一致的兜底逻辑。
   */
  function solveCaptcha() {
    return new Promise(function (resolve) {
      function fallback() {
        var ticket = 'trerror_1001_' + CAPTCHA_APPID + '_' + Math.floor(Date.now() / 1000);
        resolve({
          randstr: '@' + Math.random().toString(36).slice(2),
          ticket: ticket,
          fallback: true,
        });
      }
      function callback(res) {
        if (res && res.ret === 0) resolve({ randstr: res.randstr, ticket: res.ticket });
        else resolve(null);
      }
      ensureCaptchaScript().then(function (loaded) {
        if (!loaded || typeof window.TencentCaptcha === 'undefined') { fallback(); return; }
        try {
          var cap = new window.TencentCaptcha(CAPTCHA_APPID, callback, { userLanguage: 'zh-cn' });
          cap.show();
        } catch (e) { fallback(); }
      });
    });
  }

  // ---------- 更新提示 ----------
  function dismissUpdatePopup(version) {
    try {
      fetch('/api/update/dismiss', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Accept': 'application/json',
          'X-CSRF-Token': APP.csrfToken || '',
        },
        credentials: 'same-origin',
        body: JSON.stringify({ version: version || '' }),
        keepalive: true,
      }).catch(function () { });
    } catch (e) { /* ignore */ }
  }

  function maybeShowUpdatePopup() {
    const info = APP.updateNotification || {};
    const rel = info.release;
    if (!info.popup || !rel || !rel.tag) return;
    const notes = rel.notes || '';
    const published = rel.published_at ? String(rel.published_at).slice(0, 10) : '';
    const html =
      '<div class="update-popup-head">' +
        '<div><h3>发现新版本 <span class="tag ok">' + escapeHtml(rel.tag) + '</span></h3>' +
        '<div class="muted update-popup-meta">当前版本 ' + escapeHtml(APP.version || '') +
        (published ? ' · 发布于 ' + escapeHtml(published) : '') + '</div></div>' +
        '<button class="icon-btn" id="upd-popup-close" aria-label="关闭">×</button>' +
      '</div>' +
      '<div class="release-notes md-body" id="upd-popup-notes">' +
        (renderMarkdown(notes) || '<p class="muted">（无更新说明）</p>') +
      '</div>' +
      '<div class="modal-actions">' +
        '<button class="btn" id="upd-popup-later">暂不更新</button>' +
        '<a class="btn primary" href="/update" id="upd-popup-view">查看并更新</a>' +
      '</div>';
    openModal(html);
    // 弹窗每个版本只展示一次；红点由服务端状态一直保留，直到版本被更新
    dismissUpdatePopup(rel.tag);
    const closeBtn = document.getElementById('upd-popup-close');
    const laterBtn = document.getElementById('upd-popup-later');
    if (closeBtn) closeBtn.addEventListener('click', closeModal);
    if (laterBtn) laterBtn.addEventListener('click', closeModal);
  }

  maybeShowUpdatePopup();
})();

