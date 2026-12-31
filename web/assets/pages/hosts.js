import {
  api, state, isCurrent, setView, skeletonPage, pageHead, emptyState, icon,
  esc, attr, num, compact, bytes, fmtDate, fmtDuration, relTime,
  showToast, showModal, confirmDialog, navigate
} from '../core.js';

const AUTH_LABELS = {
  key_file: '密钥文件',
  key_content: '粘贴私钥',
  password: '密码',
  agent: 'SSH Agent'
};

const HOST_STATUS = {
  idle: { label: '等待同步', cls: 'neutral' },
  ok: { label: '连接正常', cls: 'accent' },
  syncing: { label: '同步中', cls: 'blue' },
  error: { label: '同步异常', cls: 'rose' },
  disabled: { label: '已停用', cls: 'neutral' }
};

const RUN_STATUS = {
  queued: { label: '排队中', cls: 'blue' },
  running: { label: '同步中', cls: 'blue' },
  success: { label: '已完成', cls: 'accent' },
  partial: { label: '部分完成', cls: 'amber' },
  failed: { label: '失败', cls: 'rose' },
  cancelled: { label: '已取消', cls: 'neutral' }
};

function hostStatusBadge(status) {
  const meta = HOST_STATUS[status] || HOST_STATUS.idle;
  return '<span class="badge ' + meta.cls + '"><span class="dot"></span>' + esc(meta.label) + '</span>';
}

function runStatusBadge(status) {
  const meta = RUN_STATUS[status] || { label: status || '未知', cls: 'neutral' };
  return '<span class="badge ' + meta.cls + '"><span class="dot"></span>' + esc(meta.label) + '</span>';
}

function hostStatusColor(status) {
  if (status === 'ok') return '#0b7a63';
  if (status === 'error') return '#bf3a2b';
  if (status === 'syncing') return '#2f63c8';
  return '#8a8478';
}

function shortPath(path) {
  const value = String(path || '');
  if (value.length <= 42) return value;
  return '…' + value.slice(-41);
}

function shortFingerprint(value) {
  const text = String(value || '');
  if (text.length <= 26) return text;
  return text.slice(0, 18) + '…' + text.slice(-6);
}

let lastRuns = [];
let hostRefreshing = false;
let hostRefreshQueued = false;

function isBusyRun(run) {
  return run.status === 'queued' || run.status === 'running';
}

function activeRunsByHost(runs) {
  const active = {};
  (runs || []).forEach(function (run) {
    if (isBusyRun(run) && !active[run.host_key]) active[run.host_key] = run;
  });
  return active;
}

function hostSyncButtonInner(syncing) {
  return icon(syncing ? 'refresh' : 'zap') + '<span>' + (syncing ? '同步中' : '立即同步') + '</span>';
}

function hostProgressHtml(run, host) {
  const raw = Number((run && run.progress) || 0);
  const progress = Math.max(0, Math.min(100, Number.isFinite(raw) ? raw : 0));
  const message = (run && run.message) || host.status_message || '';
  return '<div class="task-progress"><div class="progress-line"><i data-host-progress-bar style="width:' + progress + '%"></i></div><span data-host-progress-pct>' + progress + '%</span></div>' +
    '<div class="cell-sub" data-host-progress-msg title="' + attr(message) + '">' + esc(message) + '</div>';
}

function lastSyncText(host) {
  return host.last_success_at
    ? '上次同步 ' + relTime(host.last_success_at)
    : (host.last_test_at ? '上次测试 ' + relTime(host.last_test_at) : '尚未同步');
}

function hostSummaryHtml(hosts) {
  const enabled = hosts.filter(function (host) { return host.enabled; }).length;
  const errors = hosts.filter(function (host) { return host.status === 'error'; }).length;
  const totalSessions = hosts.reduce(function (sum, host) { return sum + Number(host.sessions_synced || 0); }, 0);
  const totalEvents = hosts.reduce(function (sum, host) { return sum + Number(host.events_synced || 0); }, 0);
  return '<span class="summary-item"><span class="status-dot ok"></span><b>' + enabled + '</b> 个已启用</span><span class="summary-sep"></span>' +
    '<span class="summary-item">' + icon('server') + '<b>' + num(hosts.length) + '</b> 台远程主机</span><span class="summary-sep"></span>' +
    '<span class="summary-item">' + icon('message') + '<b>' + compact(totalSessions) + '</b> 会话</span><span class="summary-sep"></span>' +
    '<span class="summary-item">' + icon('layers') + '<b>' + compact(totalEvents) + '</b> 事件</span>' +
    (errors ? '<span class="summary-sep"></span><span class="summary-item"><span class="status-dot error"></span><b>' + errors + '</b> 台异常</span>' : '') +
    '<span class="summary-note">SSH 只读探测 · 按会话 updated_at + id 游标增量拉取</span>';
}

function runProgressHtml(run) {
  const raw = Number(run.progress || 0);
  const progress = Math.max(0, Math.min(100, Number.isFinite(raw) ? raw : 0));
  return '<div class="task-progress"><div class="progress-line"><i data-run-progress-bar style="width:' + progress + '%"></i></div><span data-run-progress-pct>' + progress + '%</span></div>';
}

function runMetricsHtml(run) {
  if (isBusyRun(run)) return runProgressHtml(run);
  return '<span class="mono">' + num(run.sessions_synced) + ' 会话</span><div class="cell-sub">' +
    num(run.events_inserted) + ' 新增 · ' + num(run.events_updated) + ' 更新</div>';
}

function runScanHtml(run) {
  return '<div class="cell-main mono">' + num(run.events_seen) + '</div><div class="cell-sub">去重 ' + num(run.duplicates) + '</div>';
}

function runTriggerHtml(run) {
  return '<span class="tag">' + esc(run.trigger || 'manual') + '</span>' +
    (run.skipped_agents ? '<div class="cell-sub">跳过 ' + num(run.skipped_agents) + ' 个未知 Agent</div>' : '');
}

function runTimeHtml(run) {
  return '<div class="cell-main">' + fmtDate(run.started_at || run.created_at) + '</div>' +
    '<div class="cell-sub">' + fmtDuration(run.started_at, run.finished_at) + '</div>';
}

function runMessageHtml(run) {
  return run.error
    ? '<div class="task-error" title="' + attr(run.error) + '">' + esc(run.error) + '</div>'
    : '<div class="task-msg" title="' + attr(run.message || '') + '">' + esc(run.message || '—') + '</div>';
}

function runsTableRowHtml(run) {
  return '<tr data-run-row="' + attr(run.id) + '" data-run-busy="' + (isBusyRun(run) ? '1' : '0') + '">' +
    '<td><span class="mono dim">#' + run.id + '</span></td>' +
    '<td><div class="cell-main">' + esc(run.host_name || run.host_key) + '</div><div class="cell-sub mono">' + esc(run.host_key) + '</div></td>' +
    '<td data-run-status>' + runStatusBadge(run.status) + '</td>' +
    '<td data-run-metrics>' + runMetricsHtml(run) + '</td>' +
    '<td data-run-scan>' + runScanHtml(run) + '</td>' +
    '<td data-run-trigger>' + runTriggerHtml(run) + '</td>' +
    '<td data-run-time>' + runTimeHtml(run) + '</td>' +
    '<td data-run-message>' + runMessageHtml(run) + '</td></tr>';
}

function runsTableRowsHtml(runs) {
  if (!runs.length) return '<tr data-run-empty><td colspan="8" class="table-empty">还没有远程同步记录</td></tr>';
  return runs.map(runsTableRowHtml).join('');
}

function updateCellHtml(row, selector, html) {
  const cell = row.querySelector(selector);
  if (cell && cell.innerHTML !== html) cell.innerHTML = html;
}

function patchRunRow(row, run) {
  const busy = isBusyRun(run);
  const wasBusy = row.dataset.runBusy === '1';
  const metrics = row.querySelector('[data-run-metrics]');
  if (metrics) {
    if (busy) {
      if (!wasBusy || !metrics.querySelector('[data-run-progress-bar]')) {
        metrics.innerHTML = runProgressHtml(run);
      } else {
        const raw = Number(run.progress || 0);
        const progress = Math.max(0, Math.min(100, Number.isFinite(raw) ? raw : 0));
        const width = progress + '%';
        const bar = metrics.querySelector('[data-run-progress-bar]');
        if (bar && bar.style.width !== width) bar.style.width = width;
        const pct = metrics.querySelector('[data-run-progress-pct]');
        if (pct && pct.textContent !== width) pct.textContent = width;
      }
    } else {
      const html = runMetricsHtml(run);
      if (metrics.innerHTML !== html) metrics.innerHTML = html;
    }
  }
  row.dataset.runBusy = busy ? '1' : '0';
  updateCellHtml(row, '[data-run-status]', runStatusBadge(run.status));
  updateCellHtml(row, '[data-run-scan]', runScanHtml(run));
  updateCellHtml(row, '[data-run-trigger]', runTriggerHtml(run));
  updateCellHtml(row, '[data-run-time]', runTimeHtml(run));
  updateCellHtml(row, '[data-run-message]', runMessageHtml(run));
}

function patchRunsTable(tbody, runs) {
  if (!runs.length) {
    if (!tbody.querySelector('[data-run-empty]')) {
      tbody.innerHTML = runsTableRowsHtml([]);
    }
    return;
  }
  const empty = tbody.querySelector('[data-run-empty]');
  if (empty) empty.remove();
  const existing = {};
  Array.from(tbody.querySelectorAll('[data-run-row]')).forEach(function (row) {
    existing[row.dataset.runRow] = row;
  });
  const liveIds = {};
  runs.forEach(function (run) { liveIds[String(run.id)] = true; });
  Object.keys(existing).forEach(function (id) {
    if (!liveIds[id]) existing[id].remove();
  });
  runs.forEach(function (run, index) {
    let row = existing[String(run.id)];
    if (!row) {
      const holder = document.createElement('tbody');
      holder.innerHTML = runsTableRowHtml(run);
      row = holder.firstElementChild;
    }
    const target = tbody.children[index] || null;
    if (target !== row) tbody.insertBefore(row, target);
    patchRunRow(row, run);
  });
}

export async function render(params, token, signal) {
  setView(skeletonPage('远程主机'));
  if (state.hostTimer) { clearInterval(state.hostTimer); state.hostTimer = null; }
  lastRuns = [];
  hostRefreshing = false;
  hostRefreshQueued = false;
  let hostsData;
  let runsData;
  try {
    const results = await Promise.all([
      api.get('/api/hosts'),
      api.get('/api/hosts/runs?limit=20')
    ]);
    hostsData = results[0];
    runsData = results[1];
  } catch (error) {
    if (!isCurrent(token)) return;
    setView('<div class="page"><div class="panel"><div class="panel-body">' +
      emptyState('远程主机加载失败', error.message, 'alert-circle') +
      '<div class="empty-panel"><button class="btn btn-secondary btn-sm" data-action="reload-page">重新加载</button></div></div></div></div>');
    return;
  }
  if (!isCurrent(token)) return;
  const hosts = hostsData.items || [];
  state.hosts = hosts;
  draw(hosts, runsData.items || [], token, signal);
}

function draw(hosts, runs, token, signal) {
  if (state.hostTimer) { clearInterval(state.hostTimer); state.hostTimer = null; }
  const activeByHost = activeRunsByHost(runs);

  const summary = '<div class="agent-summary" data-host-summary>' + hostSummaryHtml(hosts) + '</div>';

  const cards = hosts.map(function (host) {
    const activeRun = activeByHost[host.host_key];
    const syncing = host.status === 'syncing' || !!activeRun;
    const color = hostStatusColor(host.status);
    return '<article class="agent-card host-card ' + (host.enabled ? '' : 'disabled ') + (syncing ? 'syncing' : '') + '" data-host-card="' + attr(host.host_key) + '" style="--agent-color:' + attr(color) + '">' +
      '<div class="agent-card-head">' +
      '<span class="agent-glyph host-glyph" style="--agent-color:' + attr(color) + '">' + icon('server') + '</span>' +
      '<div class="agent-card-title"><h3>' + esc(host.name) + ' <span class="tag">' + esc(host.host_key) + '</span></h3>' +
      '<p class="mono">' + esc(host.username) + '@' + esc(host.hostname) + ':' + Number(host.port || 22) + '</p>' +
      '<div class="agent-status-line"><span data-host-badge>' + hostStatusBadge(host.status) + '</span>' +
      '<span data-host-lastsync>' + esc(lastSyncText(host)) + '</span></div></div>' +
      '<span class="badge neutral">' + esc(AUTH_LABELS[host.auth_type] || host.auth_type) + '</span>' +
      '</div>' +
      '<div class="agent-roots">' +
      '<span class="root-chip" title="' + attr(host.remote_db_path) + '">' + icon('database') + esc(shortPath(host.remote_db_path)) + '</span>' +
      (host.host_fingerprint ? '<span class="root-chip" title="' + attr(host.host_fingerprint) + '">' + icon('fingerprint') + esc(shortFingerprint(host.host_fingerprint)) + '</span>' : '') +
      '</div>' +
      '<div class="agent-meta-grid">' +
      '<div class="agent-meta-cell"><b data-host-stat-sessions>' + compact(host.sessions_synced || 0) + '</b><span>已同步会话</span></div>' +
      '<div class="agent-meta-cell"><b data-host-stat-events>' + compact(host.events_synced || 0) + '</b><span>已同步事件</span></div>' +
      '<div class="agent-meta-cell"><b>' + Number(host.interval_minutes || 30) + 'm</b><span>' + (host.auto_sync ? '自动同步' : '仅手动') + '</span></div>' +
      '</div>' +
      '<p class="host-status-message" data-host-message' + (host.status_message ? ' title="' + attr(host.status_message) + '"' : '') + (host.status_message && !syncing ? '' : ' hidden') + '>' + esc(syncing ? '' : (host.status_message || '')) + '</p>' +
      '<div class="task-error" data-host-error' + (host.last_error ? ' title="' + attr(host.last_error) + '"' : '') + (host.last_error && !syncing ? '' : ' hidden') + '>' + esc(syncing ? '' : (host.last_error || '')) + '</div>' +
      '<div class="host-progress" data-host-progress' + (syncing ? '' : ' hidden') + '>' + (syncing ? hostProgressHtml(activeRun, host) : '') + '</div>' +
      '<div class="agent-card-foot host-card-foot">' +
      '<button class="btn btn-secondary btn-xs" data-host-sync="' + attr(host.host_key) + '" data-host-sync-btn' + (syncing ? ' disabled' : '') + '>' + hostSyncButtonInner(syncing) + '</button>' +
      '<button class="btn btn-ghost btn-xs" data-host-test="' + attr(host.host_key) + '">测试</button>' +
      '<button class="btn btn-ghost btn-xs" data-host-edit="' + attr(host.host_key) + '">编辑</button>' +
      '<button class="btn btn-ghost btn-xs" data-host-reset="' + attr(host.host_key) + '">重置</button>' +
      '<button class="btn btn-ghost btn-xs text-danger host-delete" data-host-delete="' + attr(host.host_key) + '" title="删除主机">' + icon('trash') + '</button>' +
      '</div></article>';
  }).join('');

  const runRows = runsTableRowsHtml(runs);

  const header = pageHead({
    title: '远程主机',
    subtitle: 'Mode B · 通过 SSH 只读拉取其他机器上的 AgentTrail 档案库，按游标增量合并到本机。',
    actions: '<button class="btn btn-secondary btn-sm" data-host-sync-all>' + icon('refresh') + '<span>全部同步</span></button>' +
      '<button class="btn btn-primary btn-sm" data-host-add>' + icon('plus') + '<span>添加主机</span></button>' +
      '<button class="icon-btn page-refresh" type="button" data-host-refresh title="刷新状态" aria-label="刷新状态">' + icon('refresh') + '</button>'
  });

  const grid = hosts.length
    ? '<div class="agent-grid">' + cards + '</div>'
    : '<div class="panel"><div class="panel-body">' +
      emptyState('还没有远程主机', '添加一台已运行 AgentTrail 的 Spoke 主机，本机作为 Hub 会通过 SSH 读取它的数据库并增量同步。', 'server') +
      '<div class="empty-panel"><button class="btn btn-primary btn-sm" data-host-add>' + icon('plus') + '<span>添加主机</span></button></div></div></div>';

  const runsPanel = '<section class="panel"><div class="panel-head"><div><h2 class="panel-title">最近同步记录</h2>' +
    '<p class="panel-sub">每次手动或自动同步都会记录游标进度、会话与事件统计。</p></div></div>' +
    '<div class="table-wrap"><table class="data-table host-runs-table"><thead><tr><th>ID</th><th>主机</th><th>状态</th><th>会话 / 事件</th><th class="num">扫描</th><th>触发</th><th>开始</th><th>消息 / 异常</th></tr></thead><tbody data-host-runs-body>' + runRows + '</tbody></table></div></section>';

  setView('<div class="page" data-hosts-page>' + header + summary + grid + runsPanel + '</div>', function (root, sig) {
    root.addEventListener('click', async function (event) {
      const refresh = event.target.closest('[data-host-refresh]');
      if (refresh) { event.preventDefault(); refreshHostStatus(token, signal); return; }
      const add = event.target.closest('[data-host-add]');
      if (add) { event.preventDefault(); openHostModal(null); return; }
      const edit = event.target.closest('[data-host-edit]');
      if (edit) {
        event.preventDefault();
        const host = (state.hosts || []).find(function (item) { return item.host_key === edit.dataset.hostEdit; });
        if (host) openHostModal(host);
        return;
      }
      const syncAll = event.target.closest('[data-host-sync-all]');
      if (syncAll) {
        event.preventDefault();
        syncAll.disabled = true;
        try {
          const result = await api.post('/api/hosts/sync-all', {});
          const items = result.items || [];
          const queued = items.filter(function (item) { return item.run_id; }).length;
          showToast(queued ? '已排队 ' + queued + ' 个远程同步任务' : '没有可同步的远程主机', queued ? 'success' : 'info');
          if (queued) startHostPolling(token, signal);
          await refreshHostStatus(token, signal);
        } catch (error) {
          showToast(error.message, 'error', '同步失败');
        } finally {
          syncAll.disabled = false;
        }
        return;
      }
      const sync = event.target.closest('[data-host-sync]');
      if (sync) {
        event.preventDefault();
        await syncHost(sync.dataset.hostSync, sync, token, signal);
        return;
      }
      const test = event.target.closest('[data-host-test]');
      if (test) {
        event.preventDefault();
        await testHost(test.dataset.hostTest, test, token, signal);
        return;
      }
      const reset = event.target.closest('[data-host-reset]');
      if (reset) {
        event.preventDefault();
        const host = (state.hosts || []).find(function (item) { return item.host_key === reset.dataset.hostReset; });
        const confirmed = await confirmDialog({
          title: '重置同步游标',
          body: '将清除 <strong>' + esc(host ? host.name : reset.dataset.hostReset) + '</strong> 的增量游标，下次同步会重新读取远端全部会话。事件指纹会阻止重复写入。',
          confirmText: '重置游标',
          danger: true
        });
        if (!confirmed) return;
        try {
          await api.post('/api/hosts/' + encodeURIComponent(reset.dataset.hostReset) + '/reset', {});
          showToast('同步游标已重置', 'success');
          await refreshHostStatus(token, signal);
        } catch (error) {
          showToast(error.message, 'error', '重置失败');
        }
        return;
      }
      const remove = event.target.closest('[data-host-delete]');
      if (remove) {
        event.preventDefault();
        const host = (state.hosts || []).find(function (item) { return item.host_key === remove.dataset.hostDelete; });
        const confirmed = await confirmDialog({
          title: '删除远程主机',
          body: '将删除 <strong>' + esc(host ? host.name : remove.dataset.hostDelete) + '</strong> 的配置、加密凭据与同步记录。已合并到本机的会话不会删除。',
          confirmText: '删除主机',
          danger: true
        });
        if (!confirmed) return;
        try {
          await api.del('/api/hosts/' + encodeURIComponent(remove.dataset.hostDelete));
          showToast('远程主机已删除', 'success');
          navigate('hosts', {}, true);
        } catch (error) {
          showToast(error.message, 'error', '删除失败');
        }
      }
    }, { signal: sig });
  });

  ensureHostPolling(token, signal, hosts, runs);
}

function patchHostsDom(hosts, runs) {
  const root = document.querySelector('[data-hosts-page]');
  if (!root) return;
  const activeByHost = activeRunsByHost(runs);
  hosts.forEach(function (host) {
    const card = root.querySelector('[data-host-card="' + host.host_key + '"]');
    if (!card) return;
    const activeRun = activeByHost[host.host_key];
    const syncing = host.status === 'syncing' || !!activeRun;
    card.classList.toggle('disabled', !host.enabled);
    card.classList.toggle('syncing', syncing);
    card.style.setProperty('--agent-color', hostStatusColor(host.status));
    const badge = card.querySelector('[data-host-badge]');
    if (badge) {
      const html = hostStatusBadge(host.status);
      if (badge.innerHTML !== html) badge.innerHTML = html;
    }
    const lastSync = card.querySelector('[data-host-lastsync]');
    if (lastSync) lastSync.textContent = lastSyncText(host);
    const sessions = card.querySelector('[data-host-stat-sessions]');
    if (sessions) sessions.textContent = compact(host.sessions_synced || 0);
    const events = card.querySelector('[data-host-stat-events]');
    if (events) events.textContent = compact(host.events_synced || 0);
    const message = card.querySelector('[data-host-message]');
    if (message) {
      const text = host.status_message || '';
      if (message.textContent !== text) message.textContent = text;
      if (message.title !== text) message.title = text;
      message.hidden = syncing || !text;
    }
    const error = card.querySelector('[data-host-error]');
    if (error) {
      const text = host.last_error || '';
      if (error.textContent !== text) error.textContent = text;
      if (error.title !== text) error.title = text;
      error.hidden = syncing || !text;
    }
    const progress = card.querySelector('[data-host-progress]');
    if (progress) {
      progress.hidden = !syncing;
      if (syncing) {
        if (!progress.querySelector('[data-host-progress-bar]')) {
          progress.innerHTML = hostProgressHtml(activeRun, host);
        } else {
          const raw = Number((activeRun && activeRun.progress) || 0);
          const value = Math.max(0, Math.min(100, Number.isFinite(raw) ? raw : 0));
          const width = value + '%';
          const bar = progress.querySelector('[data-host-progress-bar]');
          if (bar && bar.style.width !== width) bar.style.width = width;
          const pct = progress.querySelector('[data-host-progress-pct]');
          if (pct && pct.textContent !== width) pct.textContent = width;
          const msg = (activeRun && activeRun.message) || host.status_message || '';
          const msgEl = progress.querySelector('[data-host-progress-msg]');
          if (msgEl) {
            if (msgEl.textContent !== msg) msgEl.textContent = msg;
            if (msgEl.title !== msg) msgEl.title = msg;
          }
        }
      } else if (progress.innerHTML) {
        progress.innerHTML = '';
      }
    }
    const button = card.querySelector('[data-host-sync-btn]');
    if (button) {
      button.disabled = syncing;
      const html = hostSyncButtonInner(syncing);
      if (button.innerHTML !== html) button.innerHTML = html;
    }
  });
  const summary = root.querySelector('[data-host-summary]');
  if (summary) {
    const html = hostSummaryHtml(hosts);
    if (summary.innerHTML !== html) summary.innerHTML = html;
  }
  const tbody = root.querySelector('[data-host-runs-body]');
  if (tbody) patchRunsTable(tbody, runs);
}

function startHostPolling(token, signal) {
  if (!state.hostTimer) {
    state.hostTimer = setInterval(function () { refreshHostStatus(token, signal); }, 1000);
  }
}

function ensureHostPolling(token, signal, hosts, runs) {
  const active = (runs || []).some(isBusyRun) ||
    (hosts || []).some(function (host) { return host.status === 'syncing'; });
  if (active) startHostPolling(token, signal);
  else if (state.hostTimer) {
    clearInterval(state.hostTimer);
    state.hostTimer = null;
  }
}

async function refreshHostStatus(token, signal) {
  if (hostRefreshing) {
    hostRefreshQueued = true;
    return;
  }
  hostRefreshing = true;
  try {
    const results = await Promise.all([
      api.get('/api/hosts', { silent: true }),
      api.get('/api/hosts/runs?limit=20', { silent: true })
    ]);
    if (!isCurrent(token)) {
      if (state.hostTimer) { clearInterval(state.hostTimer); state.hostTimer = null; }
      return;
    }
    const hosts = results[0].items || [];
    const runs = results[1].items || [];
    state.hosts = hosts;
    lastRuns = runs;
    patchHostsDom(hosts, runs);
    ensureHostPolling(token, signal, hosts, runs);
  } catch (error) {
    // Keep last state; next tick retries.
  } finally {
    hostRefreshing = false;
    if (hostRefreshQueued) {
      hostRefreshQueued = false;
      if (isCurrent(token)) refreshHostStatus(token, signal);
    }
  }
}

async function syncHost(hostKey, button, token, signal) {
  const original = button.innerHTML;
  button.disabled = true;
  button.innerHTML = '<span class="spinner tiny"></span><span>排队中</span>';
  try {
    const result = await api.post('/api/hosts/' + encodeURIComponent(hostKey) + '/sync', {});
    showToast(result.notice || '远程同步任务已排队', result.notice ? 'info' : 'success');
    startHostPolling(token, signal);
    await refreshHostStatus(token, signal);
  } catch (error) {
    if (document.body.contains(button)) {
      button.disabled = false;
      button.innerHTML = original;
    }
    showToast(error.message, 'error', '同步失败');
  }
}

async function testHost(hostKey, button, token, signal) {
  const original = button.innerHTML;
  button.disabled = true;
  button.innerHTML = '<span class="spinner tiny"></span>';
  try {
    const data = await api.post('/api/hosts/' + encodeURIComponent(hostKey) + '/test', {});
    const result = data.result || {};
    showToast('连接正常 · 远端 ' + num(result.sessions_count || 0) + ' 会话 / ' + num(result.events_count || 0) + ' 事件', 'success', '测试成功');
    await refreshHostStatus(token, signal);
  } catch (error) {
    showToast(error.message, 'error', '测试失败');
  } finally {
    if (document.body.contains(button)) {
      button.disabled = false;
      button.innerHTML = original;
    }
  }
}

function openHostModal(host) {
  const editing = !!host;
  const current = host || {
    host_key: '', name: '', hostname: '', port: 22, username: '',
    auth_type: 'key_file', key_path: '', remote_db_path: '~/AI-Chatlog-Collector/data/agenttrail.db',
    enabled: true, auto_sync: true, interval_minutes: 30,
    host_fingerprint: '', has_password: false, has_passphrase: false, has_key_content: false
  };
  const authOptions = Object.keys(AUTH_LABELS).map(function (key) {
    return '<option value="' + key + '"' + (current.auth_type === key ? ' selected' : '') + '>' + esc(AUTH_LABELS[key]) + '</option>';
  }).join('');
  const body = '<form id="host-form" novalidate>' +
    '<div class="settings-form">' +
    '<div class="field"><label class="field-label" for="host-key">主机标识 host_key</label><input class="input" id="host-key" value="' + attr(current.host_key) + '" placeholder="office-pc" spellcheck="false"' + (editing ? ' readonly' : '') + '><span class="field-help">用于会话来源标记，只能包含字母、数字、下划线和连字符。</span></div>' +
    '<div class="field"><label class="field-label" for="host-name">显示名称</label><input class="input" id="host-name" value="' + attr(current.name) + '" placeholder="办公室主机"></div>' +
    '<div class="field"><label class="field-label" for="host-hostname">SSH 地址</label><input class="input" id="host-hostname" value="' + attr(current.hostname) + '" placeholder="192.168.1.20 或 host.example.com" spellcheck="false"></div>' +
    '<div class="field"><label class="field-label" for="host-port">SSH 端口</label><input class="input" id="host-port" type="number" min="1" max="65535" value="' + Number(current.port || 22) + '"></div>' +
    '<div class="field"><label class="field-label" for="host-username">SSH 用户名</label><input class="input" id="host-username" value="' + attr(current.username) + '" placeholder="administrator" spellcheck="false" autocomplete="off"></div>' +
    '<div class="field"><label class="field-label" for="host-auth-type">认证方式</label><select class="select" id="host-auth-type">' + authOptions + '</select></div>' +
    '</div>' +
    '<div class="host-auth-block" id="host-auth-key-file"><label class="field-label" for="host-key-path">私钥文件路径 <span class="field-label-note">（远端/本机 SSH 客户端可读取的私钥路径）</span></label><input class="input" id="host-key-path" value="' + attr(current.key_path || '') + '" placeholder="~/.ssh/id_ed25519" spellcheck="false"></div>' +
    '<div class="host-auth-block" id="host-auth-key-content"><label class="field-label" for="host-private-key">粘贴私钥内容</label><textarea class="textarea" id="host-private-key" rows="4" spellcheck="false" placeholder="' + attr(editing && current.has_key_content ? '已保存私钥，留空保持不变' : '-----BEGIN OPENSSH PRIVATE KEY-----') + '"></textarea></div>' +
    '<div class="host-auth-block" id="host-auth-passphrase"><label class="field-label" for="host-passphrase">私钥口令 <span class="field-label-note">（可选）</span></label><input class="input" id="host-passphrase" type="password" value="" autocomplete="new-password" placeholder="' + attr(editing && current.has_passphrase ? '已保存口令，留空保持不变' : '私钥未加密则留空') + '"></div>' +
    '<div class="host-auth-block" id="host-auth-password"><label class="field-label" for="host-password">SSH 密码</label><input class="input" id="host-password" type="password" value="" autocomplete="new-password" placeholder="' + attr(editing && current.has_password ? '已保存密码，留空保持不变' : '请输入 SSH 登录密码') + '"></div>' +
    '<label class="field-label" for="host-remote-db">远端数据库路径</label><input class="input" id="host-remote-db" value="' + attr(current.remote_db_path || '~/AI-Chatlog-Collector/data/agenttrail.db') + '" spellcheck="false">' +
    '<p class="field-help">远端路径使用 Spoke 机器上的用户主目录（<code>~</code>）。测试连接时会自动探测常见默认路径并校验 SQLite 只读访问（含 WAL）。</p>' +
    '<div class="inline-switch"><div class="inline-switch-copy"><strong>启用该主机</strong><span>停用后自动调度会跳过该主机，已归档数据仍然保留。</span></div><label class="switch"><input id="host-enabled" type="checkbox"' + (current.enabled ? ' checked' : '') + '><span></span></label></div>' +
    '<div class="inline-switch"><div class="inline-switch-copy"><strong>自动同步</strong><span>按配置间隔由调度器增量拉取远端会话与事件。</span></div><label class="switch"><input id="host-auto-sync" type="checkbox"' + (current.auto_sync !== false ? ' checked' : '') + '><span></span></label></div>' +
    '<div class="settings-form"><div class="field"><label class="field-label" for="host-interval">同步间隔（分钟）</label><input class="input" id="host-interval" type="number" min="1" max="1440" value="' + Number(current.interval_minutes || 30) + '"></div></div>' +
    '<p class="field-help">密码、私钥与口令会加密保存在本机数据库。编辑时留空密码 / 口令 / 私钥会保留已保存的凭据；切换认证方式会清理不相关的旧凭据。</p>' +
    '<div id="host-test-result" class="host-test-result" hidden></div>' +
    '</form>';

  const instance = showModal({
    title: editing ? '编辑远程主机' : '添加远程主机',
    subtitle: '只读 SSH 同步 · 不会修改远端数据库',
    wide: true,
    body: body,
    footer: '<button class="btn btn-ghost" type="button" data-modal-close>取消</button>' +
      '<button class="btn btn-secondary" type="button" id="host-test-btn">' + icon('activity') + '<span>测试连接并探测 DB</span></button>' +
      '<button class="btn btn-primary" type="submit" form="host-form">' + (editing ? '保存修改' : '添加主机') + '</button>',
    onMount: function (element) {
      const authType = element.querySelector('#host-auth-type');
      const testBox = element.querySelector('#host-test-result');
      const testButton = element.querySelector('#host-test-btn');

      function syncAuthFields() {
        const type = authType.value;
        element.querySelector('#host-auth-key-file').hidden = type !== 'key_file';
        element.querySelector('#host-auth-key-content').hidden = type !== 'key_content';
        element.querySelector('#host-auth-password').hidden = type !== 'password';
        element.querySelector('#host-auth-passphrase').hidden = !(type === 'key_file' || type === 'key_content');
      }

      function collectPayload() {
        const hostKey = element.querySelector('#host-key').value.trim();
        const payload = {
          host_key: hostKey,
          name: element.querySelector('#host-name').value.trim(),
          hostname: element.querySelector('#host-hostname').value.trim(),
          port: Number(element.querySelector('#host-port').value || 22),
          username: element.querySelector('#host-username').value.trim(),
          auth_type: authType.value,
          key_path: element.querySelector('#host-key-path').value.trim(),
          remote_db_path: element.querySelector('#host-remote-db').value.trim(),
          enabled: !!element.querySelector('#host-enabled').checked,
          auto_sync: !!element.querySelector('#host-auto-sync').checked,
          interval_minutes: Number(element.querySelector('#host-interval').value || 30)
        };
        const password = element.querySelector('#host-password').value;
        const passphrase = element.querySelector('#host-passphrase').value;
        const privateKey = element.querySelector('#host-private-key').value;
        if (password) payload.password = password;
        if (passphrase) payload.passphrase = passphrase;
        if (privateKey) payload.private_key = privateKey;
        return payload;
      }

      function suggestedHostKey() {
        const source = (element.querySelector('#host-hostname').value || element.querySelector('#host-name').value || '')
          .toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+|[-_]+$/g, '').slice(0, 40);
        return source || ('host-' + Math.random().toString(36).slice(2, 8));
      }

      function showTestError(message) {
        testBox.hidden = false;
        testBox.className = 'host-test-result error';
        testBox.innerHTML = '<div class="host-test-head">' + icon('alert-circle') + '<strong>连接失败</strong></div><p>' + esc(message || '请检查地址、认证方式与远端数据库路径') + '</p>';
      }

      function showTestResult(result) {
        testBox.hidden = false;
        testBox.className = 'host-test-result ok';
        const agents = (result.agents || []).length ? result.agents.join(', ') : '—';
        testBox.innerHTML = '<div class="host-test-head">' + icon('circle-check') + '<strong>连接成功 · 远端数据库可用</strong></div>' +
          '<div class="host-test-grid">' +
          '<div><span>SSH 指纹</span><b class="mono" title="' + attr(result.fingerprint || '') + '">' + esc(result.fingerprint || '—') + '</b></div>' +
          '<div><span>远端 Python</span><b class="mono">' + esc(result.python_version || '—') + '</b></div>' +
          '<div><span>数据库大小</span><b>' + bytes(result.size_bytes || 0) + '</b></div>' +
          '<div><span>会话 / 事件</span><b>' + num(result.sessions_count || 0) + ' / ' + num(result.events_count || 0) + '</b></div>' +
          '<div class="wide"><span>远端数据库路径</span><b class="mono" title="' + attr(result.resolved_db_path || '') + '">' + esc(result.resolved_db_path || '—') + '</b></div>' +
          '<div class="wide"><span>包含的 Agent</span><b>' + esc(agents) + '</b></div>' +
          '</div>';
      }

      authType.addEventListener('change', syncAuthFields);
      syncAuthFields();

      testButton.addEventListener('click', async function () {
        const payload = collectPayload();
        if (!payload.host_key) delete payload.host_key;
        const original = testButton.innerHTML;
        testButton.disabled = true;
        testButton.innerHTML = '<span class="spinner tiny"></span><span>正在测试…</span>';
        testBox.hidden = true;
        try {
          const data = await api.post('/api/hosts/test', payload);
          showTestResult(data.result || {});
        } catch (error) {
          showTestError(error.message);
        } finally {
          testButton.disabled = false;
          testButton.innerHTML = original;
        }
      });

      element.querySelector('#host-form').addEventListener('submit', async function (event) {
        event.preventDefault();
        const payload = collectPayload();
        if (!payload.host_key) {
          payload.host_key = suggestedHostKey();
          element.querySelector('#host-key').value = payload.host_key;
        }
        try {
          if (editing) {
            await api.patch('/api/hosts/' + encodeURIComponent(host.host_key), payload);
            showToast(host.name + ' 配置已保存', 'success');
          } else {
            await api.post('/api/hosts', payload);
            showToast(payload.name + ' 已添加', 'success');
          }
          instance.close();
          navigate('hosts', {}, true);
        } catch (error) {
          showTestError(error.message);
          showToast(error.message, 'error', '保存失败');
        }
      });
    }
  });
}
