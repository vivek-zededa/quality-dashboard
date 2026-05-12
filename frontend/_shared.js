// Shared utilities for ZEDEDA Quality Dashboards
// Included inline in each dashboard page

const JIRA_BASE = 'https://zededa.atlassian.net';
const CH = {}; // chart instances

function getCurrentQuarter() {
  const d = new Date();
  return `Q${Math.ceil((d.getMonth()+1)/3)} ${d.getFullYear()}`;
}

function fmtDate(iso) {
  if (!iso) return '—';
  return new Date(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

function pct(a, b) { return b > 0 ? Math.min(100, Math.round(a / b * 100)) : 0; }

function bStatus(name) {
  const n = (name || '').toLowerCase();
  if (n === 'done')            return `<span class="b b-done">Done</span>`;
  if (n.includes('progress'))  return `<span class="b b-prog">In Progress</span>`;
  if (n === 'new')             return `<span class="b b-new">New</span>`;
  return `<span class="b b-todo">${name || 'To Do'}</span>`;
}

function bPriority(name) {
  const n = (name || '').toLowerCase();
  if (n === 'p1' || n === 'critical' || n === 'highest') return `<span class="b b-p1">${name || 'P1'}</span>`;
  if (n === 'p2' || n === 'high')   return `<span class="b b-p2">${name || 'P2'}</span>`;
  return `<span class="b b-p3">${name || 'P3+'}</span>`;
}

function aggStatus(items) {
  const m = {};
  for (const n of items) {
    const s = n.fields?.status?.name || 'Unknown';
    m[s] = (m[s] || 0) + 1;
  }
  return m;
}

function aggPriority(items) {
  const m = {};
  for (const n of items) {
    const p = n.fields?.priority?.name || 'Unknown';
    m[p] = (m[p] || 0) + 1;
  }
  return m;
}

function countOpen(byStatus) {
  let open = 0;
  for (const [k, v] of Object.entries(byStatus)) {
    if (!['done', 'resolved', 'closed'].includes(k.toLowerCase())) open += v;
  }
  return open;
}

function buildTrend(nodes) {
  const weeks = {};
  for (const n of nodes) {
    const c = n.fields?.created;
    if (!c) continue;
    try {
      const dt = new Date(c);
      const d = new Date(Date.UTC(dt.getFullYear(), dt.getMonth(), dt.getDate()));
      d.setUTCDate(d.getUTCDate() + 4 - (d.getUTCDay() || 7));
      const y = d.getUTCFullYear();
      const w = Math.ceil(((d - new Date(Date.UTC(y, 0, 1))) / 86400000 + 1) / 7);
      const key = `${y}-W${String(w).padStart(2, '0')}`;
      if (!weeks[key]) weeks[key] = { week: key, done: 0, prog: 0, other: 0 };
      const s = (n.fields?.status?.name || '').toLowerCase();
      if (s === 'done') weeks[key].done++;
      else if (s.includes('progress')) weeks[key].prog++;
      else weeks[key].other++;
    } catch (_) {}
  }
  return Object.values(weeks).sort((a, b) => a.week.localeCompare(b.week));
}

function makeDoughnut(id, byStatus, colors) {
  const ctx = document.getElementById(id);
  if (!ctx) return;
  if (CH[id]) CH[id].destroy();
  const labels = Object.keys(byStatus);
  const data   = Object.values(byStatus);
  const bgColors = colors || labels.map(l => {
    const ll = l.toLowerCase();
    if (ll === 'done') return '#FF5000';
    if (ll.includes('progress')) return '#6EDBD5';
    return 'rgba(255,255,255,0.1)';
  });
  CH[id] = new Chart(ctx, {
    type: 'doughnut',
    data: { labels, datasets: [{ data, backgroundColor: bgColors, borderWidth: 2, borderColor: '#245868' }] },
    options: {
      responsive: true, maintainAspectRatio: false, cutout: '62%',
      plugins: {
        legend: { position: 'bottom', labels: { color: 'rgba(255,255,255,0.65)', font: { size: 10, family: 'Arial' }, padding: 8, usePointStyle: true } }
      }
    }
  });
}

function makeTrendBar(id, trend) {
  const ctx = document.getElementById(id);
  if (!ctx) return;
  if (CH[id]) CH[id].destroy();
  if (!trend || trend.length === 0) {
    ctx.parentElement.innerHTML = '<div class="empty">No trend data yet</div>'; return;
  }
  const slice = trend.slice(-12);
  const weeks = slice.map(t => t.week.replace(/^\d{4}-/, ''));
  CH[id] = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: weeks,
      datasets: [
        { label: 'Done',        data: slice.map(t => t.done),  backgroundColor: '#FF5000', borderRadius: 3 },
        { label: 'In Progress', data: slice.map(t => t.prog),  backgroundColor: '#6EDBD5', borderRadius: 3 },
        { label: 'Other',       data: slice.map(t => t.other), backgroundColor: 'rgba(255,255,255,0.1)', borderRadius: 3 },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: {
        x: { stacked: true, ticks: { color: 'rgba(255,255,255,0.5)', font: { size: 9, family: 'Arial' } }, grid: { display: false }, border: { color: 'rgba(255,255,255,0.1)' } },
        y: { stacked: true, ticks: { color: 'rgba(255,255,255,0.5)', font: { size: 9, family: 'Arial' } }, grid: { color: 'rgba(255,255,255,0.06)' }, border: { color: 'transparent' } }
      },
      plugins: { legend: { position: 'bottom', labels: { color: 'rgba(255,255,255,0.65)', font: { size: 10, family: 'Arial' }, padding: 8, usePointStyle: true } } }
    }
  });
}

function renderItems(containerId, nodes, showPriority) {
  const el = document.getElementById(containerId);
  if (!el) return;
  if (!nodes || nodes.length === 0) { el.innerHTML = '<div class="empty">No items found this quarter</div>'; return; }
  el.innerHTML = nodes.slice(0, 20).map(n => {
    const f = n.fields || {};
    return `<div class="item">
      <a class="item-key" href="${JIRA_BASE}/browse/${n.key}" target="_blank">${n.key}</a>
      <span class="item-name" title="${(f.summary||'').replace(/"/g,'&quot;')}">${f.summary || n.key}</span>
      <span class="item-tags">
        ${showPriority ? bPriority(f.priority?.name) : ''}
        ${bStatus(f.status?.name)}
      </span>
    </div>`;
  }).join('');
}

function renderTable(containerId, nodes, total, jiraUrl) {
  const el = document.getElementById(containerId);
  if (!el) return;
  if (!nodes || nodes.length === 0) { el.innerHTML = '<div class="empty">No items found for this quarter yet</div>'; return; }
  el.innerHTML = `<table>
    <thead><tr><th>Key</th><th>Summary</th><th>Status</th><th>Created</th></tr></thead>
    <tbody>${nodes.slice(0, 30).map(n => {
      const f = n.fields || {};
      return `<tr>
        <td><a href="${JIRA_BASE}/browse/${n.key}" target="_blank">${n.key}</a></td>
        <td class="td-s" title="${(f.summary||'').replace(/"/g,'&quot;')}">${f.summary||'—'}</td>
        <td>${bStatus(f.status?.name)}</td>
        <td>${fmtDate(f.created)}</td>
      </tr>`;
    }).join('')}</tbody>
  </table>
  ${total > 30 ? `<div class="more-note">Showing 30 of ${total}. <a class="see-all" href="${jiraUrl}" target="_blank">View all in Jira →</a></div>` : ''}`;
}

function set(id, v) { const e = document.getElementById(id); if (e) e.textContent = v ?? '—'; }
function setW(id, p) { const e = document.getElementById(id); if (e) e.style.width = p + '%'; }
function showErr(id, msg) { const e = document.getElementById(id); if (e) { e.style.display = 'block'; e.textContent = msg; } }
