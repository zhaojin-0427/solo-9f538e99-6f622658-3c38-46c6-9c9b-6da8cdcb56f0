/*
 * 凭单回报：本标签页录入暂存（sessionStorage）+ 已报结核对面板 + 限值即时提示。
 *
 * 设计要点：
 *  - 每个标签页启动时生成独立 tabId，草稿键含 tabId；sessionStorage 不跨标签页共享，
 *    因此同一张单开在两个标签页时，各页只恢复自己的录入。
 *  - 刷新页面 / 服务端把提交退回（校验失败、SQLite 忙、另一端已报结）后，
 *    本页草稿仍在，open 单的回报表单自动恢复实做步数、已填读数与备注。
 *  - 草稿对应的放行单已在另一端报结时，草稿不会被静默丢弃：页面并列渲染
 *    “已入账回报”与“本页未采纳的录入”供核对，由师傅手动清除，再对下一张单另填。
 *  - 草稿若与已入账内容一致（本页自己的提交成功后刷新），自动清除、不打扰。
 */
(function (root) {
  'use strict';

  var STORE_PREFIX = 'wheel-release:report-draft:';
  var TAB_ID_KEY = 'wheel-release:tab-id';
  var EPS = 1e-9;

  /* ------------------------------------------------------------------ */
  /* 纯函数（无 DOM 依赖，便于 Node 单测）                                */
  /* ------------------------------------------------------------------ */

  function ensureTabId(storage) {
    var id = storage.getItem(TAB_ID_KEY);
    if (!id) {
      id = 'tab-' + Date.now().toString(36) + '-' +
        (typeof Math.random === 'function'
          ? Math.random().toString(36).slice(2, 10)
          : '00000000');
      storage.setItem(TAB_ID_KEY, id);
    }
    return id;
  }

  function draftKey(tabId, permitId) {
    return STORE_PREFIX + tabId + ':' + String(permitId);
  }

  function readDraft(storage, tabId, permitId) {
    var raw;
    try {
      raw = storage.getItem(draftKey(tabId, permitId));
    } catch (e) {
      return null;
    }
    if (!raw) {
      return null;
    }
    try {
      var data = JSON.parse(raw);
      if (!data || typeof data !== 'object' || !data.permitId) {
        return null;
      }
      return data;
    } catch (e) {
      return null;
    }
  }

  function writeDraft(storage, tabId, draft) {
    try {
      storage.setItem(draftKey(tabId, draft.permitId), JSON.stringify(draft));
      return true;
    } catch (e) {
      return false;
    }
  }

  function removeDraft(storage, tabId, permitId) {
    try {
      storage.removeItem(draftKey(tabId, permitId));
    } catch (e) {
      /* 忽略：隐私模式或配额异常时不影响表单本身 */
    }
  }

  function numsEqual(a, b) {
    var na = parseFloat(a);
    var nb = parseFloat(b);
    if (!isFinite(na) || !isFinite(nb)) {
      return String(a) === String(b);
    }
    return Math.abs(na - nb) <= EPS;
  }

  /* 草稿是否与服务端已入账的回报完全一致（读数按数值比较，步数/备注按文本比较）。 */
  function draftMatchesReport(draft, report) {
    if (!draft || !report) {
      return false;
    }
    if (String(draft.done) !== String(report.done)) {
      return false;
    }
    if ((draft.note || '') !== (report.note || '')) {
      return false;
    }
    var dr = draft.readings || {};
    var rr = report.readings || {};
    var keys = {};
    Object.keys(dr).forEach(function (k) { keys[k] = true; });
    Object.keys(rr).forEach(function (k) { keys[k] = true; });
    var ids = Object.keys(keys);
    for (var i = 0; i < ids.length; i += 1) {
      if (!numsEqual(dr[ids[i]], rr[ids[i]])) {
        return false;
      }
    }
    return true;
  }

  /* 把本页草稿与已入账回报逐字段对齐，返回供核对面板渲染的行数据。 */
  function buildReconciliation(draft, permit, spokes) {
    var report = permit && permit.report ? permit.report : {done: null, note: '', readings: {}};
    var codeById = {};
    (spokes || []).forEach(function (sp) {
      codeById[String(sp.id)] = sp.code;
    });
    var draftReadings = (draft && draft.readings) || {};
    var reportReadings = report.readings || {};
    var ids = {};
    Object.keys(draftReadings).forEach(function (k) { ids[k] = true; });
    Object.keys(reportReadings).forEach(function (k) { ids[k] = true; });
    var rows = Object.keys(ids).sort(function (a, b) {
      return parseInt(a, 10) - parseInt(b, 10);
    }).map(function (sid) {
      return {
        spokeId: sid,
        code: codeById[sid] || ('辐条#' + sid),
        draft: draftReadings[sid] === undefined ? '' : String(draftReadings[sid]),
        accepted: reportReadings[sid] === undefined ? '' : String(reportReadings[sid]),
        same: numsEqual(draftReadings[sid], reportReadings[sid]),
      };
    });
    return {
      permitId: permit.id,
      permitNo: permit.permitNo,
      draftDone: draft ? String(draft.done) : '',
      acceptedDone: report.done === null || report.done === undefined ? '' : String(report.done),
      draftNote: draft ? (draft.note || '') : '',
      acceptedNote: report.note || '',
      rows: rows,
    };
  }

  function escapeHtml(value) {
    return String(value === null || value === undefined ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  /* ------------------------------------------------------------------ */
  /* DOM 装配（仅在浏览器环境执行）                                       */
  /* ------------------------------------------------------------------ */

  function collectDraft(form) {
    var permitId = parseInt(form.getAttribute('data-permit-id'), 10);
    var readings = {};
    form.querySelectorAll('input.reading-input').forEach(function (inp) {
      var sid = inp.name.replace('reading_', '');
      readings[sid] = inp.value;
    });
    var doneSelect = form.querySelector('select[name="done"]');
    var noteInput = form.querySelector('input[name="note"]');
    return {
      permitId: permitId,
      permitNo: form.getAttribute('data-permit-no') || '',
      claim: parseInt(form.getAttribute('data-claim') || '0', 10),
      done: doneSelect ? doneSelect.value : '',
      note: noteInput ? noteInput.value : '',
      readings: readings,
      savedAt: new Date().toISOString(),
    };
  }

  function applyDraft(form, draft) {
    var doneSelect = form.querySelector('select[name="done"]');
    if (doneSelect && draft.done !== undefined && draft.done !== null && draft.done !== '') {
      doneSelect.value = String(draft.done);
    }
    var noteInput = form.querySelector('input[name="note"]');
    if (noteInput && draft.note !== undefined) {
      noteInput.value = draft.note;
    }
    form.querySelectorAll('input.reading-input').forEach(function (inp) {
      var sid = inp.name.replace('reading_', '');
      if (Object.prototype.hasOwnProperty.call(draft.readings || {}, sid)) {
        inp.value = draft.readings[sid];
      }
    });
  }

  function refreshHint(inp) {
    var hintEl = document.querySelector(
      '[data-hint-for="' + inp.name.replace('reading_', '') + '"]'
    );
    if (!hintEl) {
      return;
    }
    var v = parseFloat(inp.value);
    if (!isFinite(v)) {
      hintEl.textContent = '';
      return;
    }
    var lo = parseFloat(inp.dataset.min);
    var hi = parseFloat(inp.dataset.max);
    if (v < lo) {
      hintEl.innerHTML = '<span class="tag tag-bad">低于下限</span>';
    } else if (v > hi) {
      hintEl.innerHTML = '<span class="tag tag-bad">高于上限</span>';
    } else if (v - lo < 0.08 * (hi - lo) || hi - v < 0.08 * (hi - lo)) {
      hintEl.innerHTML = '<span class="tag tag-warn">贴近限值</span>';
    } else {
      hintEl.innerHTML = '<span class="tag tag-ok">在限内</span>';
    }
  }

  function renderReconciliation(host, model) {
    var rowsHtml = model.rows.map(function (r) {
      return '<tr class="' + (r.same ? '' : 'row-diff') + '">' +
        '<td><b>' + escapeHtml(r.code) + '</b></td>' +
        '<td>' + escapeHtml(r.accepted || '—') + '</td>' +
        '<td>' + escapeHtml(r.draft || '—') +
          (r.same ? ' <span class="tag tag-ok">一致</span>'
                  : ' <span class="tag tag-bad">不同</span>') + '</td>' +
        '</tr>';
    }).join('');
    host.innerHTML =
      '<section class="card reconcile-card" id="reconcile-' + model.permitId + '">' +
        '<h2 class="card-title">🔎 核对：原单已入账回报 vs 本页未采纳的录入</h2>' +
        '<p class="rule-note">放行单 <b>' + escapeHtml(model.permitNo) + '</b> 已在另一端报结，' +
          '本标签页暂存的提交未入账、未改变任何进度与读数；以下逐项并列供核对，' +
          '确认后请清除本页录入，并在下方对下一张放行单另填。</p>' +
        '<div class="reconcile-meta">' +
          '<div><span class="muted">实做步数 · 已入账</span><b>' +
            escapeHtml(model.acceptedDone === '' ? '—' : model.acceptedDone) + '</b></div>' +
          '<div><span class="muted">实做步数 · 本页录入</span><b>' +
            escapeHtml(model.draftDone === '' ? '—' : model.draftDone) + '</b></div>' +
          '<div class="reconcile-note"><span class="muted">备注 · 已入账</span><span>' +
            escapeHtml(model.acceptedNote || '—') + '</span></div>' +
          '<div class="reconcile-note"><span class="muted">备注 · 本页录入</span><span>' +
            escapeHtml(model.draftNote || '—') + '</span></div>' +
        '</div>' +
        '<div class="table-scroll">' +
          '<table class="data-table reconcile-table">' +
            '<thead><tr><th>辐条</th><th>已入账实测</th><th>本页未采纳实测</th></tr></thead>' +
            '<tbody>' + rowsHtml + '</tbody>' +
          '</table>' +
        '</div>' +
        '<div class="form-actions">' +
          '<button type="button" class="btn btn-secondary" data-clear-draft="' +
            model.permitId + '">清除本页未采纳录入</button>' +
          '<a class="btn btn-primary" href="#release-panel">去对下一张放行单另填</a>' +
        '</div>' +
      '</section>';
  }

  function init() {
    var dataEl = document.getElementById('report-state-data');
    if (!dataEl) {
      return;
    }
    var state;
    try {
      state = JSON.parse(dataEl.textContent || '{}');
    } catch (e) {
      return;
    }
    var storage = window.sessionStorage;
    var tabId = ensureTabId(storage);
    var form = document.querySelector('form.report-form[data-permit-id]');
    var host = document.getElementById('reconcile-host');
    var permitsById = {};
    (state.permits || []).forEach(function (p) {
      permitsById[String(p.id)] = p;
    });

    // 1) open 单回报表单：恢复本标签页自己的草稿，并持续暂存
    if (form) {
      var permitId = form.getAttribute('data-permit-id');
      var draft = readDraft(storage, tabId, permitId);
      if (draft) {
        applyDraft(form, draft);
      }
      form.addEventListener('input', function () {
        writeDraft(storage, tabId, collectDraft(form));
      });
      form.addEventListener('change', function () {
        writeDraft(storage, tabId, collectDraft(form));
      });
      form.addEventListener('submit', function () {
        // 提交瞬间再存一次：即使服务端退回或浏览器在导航前丢事件，草稿也已落盘
        writeDraft(storage, tabId, collectDraft(form));
      });
      form.querySelectorAll('input.reading-input').forEach(function (inp) {
        inp.addEventListener('input', function () { refreshHint(inp); });
        refreshHint(inp);
      });
    }

    // 2) 扫描本标签页全部草稿：open 单已在上面恢复；已报结单则进入核对流程
    var keys = [];
    try {
      for (var i = 0; i < storage.length; i += 1) {
        var k = storage.key(i);
        if (k && k.indexOf(STORE_PREFIX + tabId + ':') === 0) {
          keys.push(k);
        }
      }
    } catch (e) {
      keys = [];
    }
    keys.forEach(function (k) {
      var pid = k.slice((STORE_PREFIX + tabId + ':').length);
      var d = readDraft(storage, tabId, pid);
      if (!d) {
        return;
      }
      var permit = permitsById[String(d.permitId)];
      // 放行单仍是 open：若本页有表单则已恢复；没有表单（如定位到其他锚点）也不打扰
      if (!permit || permit.status === 'open') {
        return;
      }
      if (permit.report && draftMatchesReport(d, permit.report)) {
        // 本页自己的提交已成功入账：草稿与入账内容一致，静默清除
        removeDraft(storage, tabId, d.permitId);
        return;
      }
      // 另一端已报结且内容不同：并列核对，保留草稿直到师傅手动清除
      if (host) {
        renderReconciliation(host, buildReconciliation(d, permit, state.spokes || []));
      }
    });

    if (host) {
      host.addEventListener('click', function (ev) {
        var btn = ev.target && ev.target.closest
          ? ev.target.closest('[data-clear-draft]')
          : null;
        if (!btn) {
          return;
        }
        removeDraft(storage, tabId, btn.getAttribute('data-clear-draft'));
        var card = document.getElementById(
          'reconcile-' + btn.getAttribute('data-clear-draft')
        );
        if (card) {
          card.remove();
        }
      });
    }
  }

  var api = {
    STORE_PREFIX: STORE_PREFIX,
    ensureTabId: ensureTabId,
    draftKey: draftKey,
    readDraft: readDraft,
    writeDraft: writeDraft,
    removeDraft: removeDraft,
    numsEqual: numsEqual,
    draftMatchesReport: draftMatchesReport,
    buildReconciliation: buildReconciliation,
    escapeHtml: escapeHtml,
    init: init,
  };

  if (typeof module !== 'undefined' && module.exports) {
    // Node 单测：导出纯函数与 init（init 依赖全局 document/window，由测试装置注入）
    module.exports = api;
  } else {
    root.WheelReportDraft = api;
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', init);
    } else {
      init();
    }
  }
})(typeof window !== 'undefined' ? window : this);
