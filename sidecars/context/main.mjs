// Sidecar backend for the Context Usage panel.
//
// Serves the panel and a /api/report endpoint that runs context_report.py (the
// same parser as the /context skill) on the open conversation's database. The
// model's context window and display name come from the app's live model
// catalog (GetAvailableModels), like the agy CLI.

import { execFile } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';

const HERE = dirname(fileURLToPath(import.meta.url));
const SCRIPT = join(HERE, 'context_report.py');
const USAGE_SCRIPT = join(HERE, 'usage_stats.py');
const GEMINI_DIR = process.env.ANTIGRAVITY_GEMINI_DIR || join(homedir(), '.gemini');
const CONVERSATIONS = join(GEMINI_DIR, 'antigravity', 'conversations');
const DATA_DIR = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR || join(HERE, '.data');
const CATALOG_PATH = join(DATA_DIR, 'model-catalog.json');
const PRICING_PATH = join(DATA_DIR, 'pricing.json');
const USAGE_CACHE_PATH = join(DATA_DIR, 'usage-cache.json');
const QUOTA_CONFIG_PATH = join(DATA_DIR, 'quota-config.json');
const CATALOG_TTL_MS = 10 * 60 * 1000;
const QUOTA_TTL_MS = 30 * 1000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

const app = new SidecarApp();

// --- python -------------------------------------------------------------------

const PYTHON_CANDIDATES = process.platform === 'win32'
  ? [['python', []], ['py', ['-3']], ['python3', []]]
  : [['python3', []], ['python', []]];
let python = null;

function run(cmd, args, timeout = 20000) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, {
      timeout,
      maxBuffer: 16 * 1024 * 1024,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
      windowsHide: true,
    }, (err, stdout, stderr) => (err ? reject(new Error((stderr || err.message).trim())) : resolve(stdout)));
  });
}

async function findPython() {
  if (python) return python;
  for (const [cmd, pre] of PYTHON_CANDIDATES) {
    try {
      const out = await run(cmd, [...pre, '--version'], 5000);
      if (/^Python 3\./.test(out.trim())) {
        python = { cmd, pre };
        return python;
      }
    } catch { /* try the next candidate */ }
  }
  throw new Error('Python 3 not found. Install it from python.org and restart Antigravity.');
}

// --- live model catalog -------------------------------------------------------

let catalogFetchedAt = 0;

function lsRequest(method, body) {
  const addr = (process.env.ANTIGRAVITY_LS_ADDRESS || '').trim();
  const csrf = (process.env.ANTIGRAVITY_CSRF_TOKEN || '').trim();
  if (!addr || !csrf) return Promise.reject(new Error('no language server address'));
  const base = new URL(addr.startsWith('http') ? addr : `http://${addr}`);
  const data = JSON.stringify(body);
  const transport = base.protocol === 'https:' ? https : http;
  return new Promise((resolve, reject) => {
    const req = transport.request({
      hostname: base.hostname,
      port: base.port,
      path: `/exa.language_server_pb.LanguageServerService/${method}`,
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Connect-Protocol-Version': '1',
        'x-codeium-csrf-token': csrf,
        'Content-Length': Buffer.byteLength(data),
      },
      timeout: 5000,
      rejectUnauthorized: false,
    }, (res) => {
      let text = '';
      res.on('data', (chunk) => { text += chunk; });
      res.on('end', () => {
        if (res.statusCode < 200 || res.statusCode >= 300) {
          reject(new Error(`${method}: HTTP ${res.statusCode}`));
          return;
        }
        try { resolve(JSON.parse(text)); } catch (e) { reject(e); }
      });
    });
    req.on('timeout', () => req.destroy(new Error(`${method}: timeout`)));
    req.on('error', reject);
    req.end(data);
  });
}

async function refreshCatalog() {
  if (Date.now() - catalogFetchedAt < CATALOG_TTL_MS && existsSync(CATALOG_PATH)) return;
  catalogFetchedAt = Date.now();
  try {
    const resp = await lsRequest('GetAvailableModels', { metadata: { ideName: 'antigravity', extensionName: 'antigravity' } });
    const models = resp?.response?.models || resp?.models || {};
    const catalog = {};
    for (const [id, m] of Object.entries(models)) {
      const maxTokens = Number(m?.maxTokens) || 0;
      if (maxTokens > 0) catalog[id] = { maxTokens, displayName: m.displayName || '' };
    }
    if (Object.keys(catalog).length) {
      mkdirSync(DATA_DIR, { recursive: true });
      writeFileSync(CATALOG_PATH, JSON.stringify(catalog));
    }
  } catch (err) {
    console.error('[context] model catalog unavailable, using built-in limits:', err.message);
  }
}

// --- report -------------------------------------------------------------------

const cache = new Map(); // conversationId -> { key, report }

function workspacePath(uri) {
  if (!uri || !uri.startsWith('file:')) return '';
  let p = decodeURIComponent(uri.replace(/^file:\/\//, ''));
  if (/^\/[A-Za-z]:/.test(p)) p = p.slice(1);
  return p;
}

function fileStamp(path) {
  try {
    const s = statSync(path);
    return `${s.mtimeMs}:${s.size}`;
  } catch {
    return '-';
  }
}

async function report(conversationId, workspaceUri) {
  if (!UUID.test(conversationId || '')) {
    return { error: 'no-conversation' };
  }
  const db = join(CONVERSATIONS, `${conversationId}.db`);
  if (!existsSync(db)) {
    return { error: 'no-database' };
  }
  await refreshCatalog();
  const workspace = workspacePath(workspaceUri);
  const key = [fileStamp(db), fileStamp(`${db}-wal`), workspace, fileStamp(CATALOG_PATH)].join('|');
  const cached = cache.get(conversationId);
  if (cached && cached.key === key) return cached.report;

  const { cmd, pre } = await findPython();
  const args = [...pre, SCRIPT, '--db', db, '--json'];
  if (existsSync(CATALOG_PATH)) args.push('--model-catalog', CATALOG_PATH);
  if (workspace) args.push('--workspace', workspace);
  const out = await run(cmd, args);
  const result = { ...JSON.parse(out), updatedAt: new Date().toISOString() };
  cache.set(conversationId, { key, report: result });
  return result;
}

const sessionUsageCache = new Map(); // conversationId -> { key, fetchedAt, data }

async function sessionUsage(conversationId) {
  if (!UUID.test(conversationId || '')) {
    return { error: 'no-conversation' };
  }
  const db = join(CONVERSATIONS, `${conversationId}.db`);
  if (!existsSync(db)) {
    return { error: 'no-database' };
  }
  const key = [fileStamp(db), fileStamp(`${db}-wal`), fileStamp(PRICING_PATH)].join('|');
  const cached = sessionUsageCache.get(conversationId);
  if (cached && cached.key === key) {
    const isSwarm = Boolean(cached.data?.swarm);
    if (!isSwarm || Date.now() - (cached.fetchedAt || 0) < 15000) {
      return cached.data;
    }
  }

  const { cmd, pre } = await findPython();
  const args = [...pre, USAGE_SCRIPT, '--mode', 'session', '--db', db];
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args);
  const result = { ...JSON.parse(out), updatedAt: new Date().toISOString() };
  sessionUsageCache.set(conversationId, { key, fetchedAt: Date.now(), data: result });
  return result;
}

async function historyUsage(range, start, end) {
  const validRange = ['today', '7d', '30d', 'all', 'custom'].includes(range) ? range : '7d';
  const { cmd, pre } = await findPython();
  const args = [
    ...pre,
    USAGE_SCRIPT,
    '--mode', 'history',
    '--conversations-dir', CONVERSATIONS,
    '--range', validRange,
    '--cache-file', USAGE_CACHE_PATH,
  ];
  if (validRange === 'custom') {
    if (ISO_DATE.test(start || '')) args.push('--start', start);
    if (ISO_DATE.test(end || '')) args.push('--end', end);
  }
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args, 30000);
  return { ...JSON.parse(out), updatedAt: new Date().toISOString() };
}

async function getPricing() {
  const { cmd, pre } = await findPython();
  const args = [...pre, USAGE_SCRIPT, '--mode', 'pricing'];
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args);
  return JSON.parse(out);
}

async function savePricing(body) {
  const payload = typeof body === 'string' ? JSON.parse(body) : (body || {});
  if (payload.reset) {
    if (existsSync(PRICING_PATH)) unlinkSync(PRICING_PATH);
    sessionUsageCache.clear();
    return getPricing();
  }
  const rules = Array.isArray(payload.rules) ? payload.rules : [];
  const cleaned = rules
    .filter((r) => r && typeof r.prefix === 'string' && r.prefix.trim())
    .map((r) => ({
      prefix: r.prefix.trim().toLowerCase(),
      label: String(r.label || r.prefix).trim(),
      input: Math.max(0, Number(r.input) || 0),
      cache_read: Math.max(0, Number(r.cache_read) || 0),
      cache_write: Math.max(0, Number(r.cache_write) || 0),
      output: Math.max(0, Number(r.output) || 0),
    }));
  mkdirSync(DATA_DIR, { recursive: true });
  writeFileSync(PRICING_PATH, JSON.stringify({ rules: cleaned }, null, 2));
  sessionUsageCache.clear();
  return getPricing();
}

// --- quota & limits -----------------------------------------------------------

let liveQuotaCache = { fetchedAt: 0, data: null };

function parseIsoSec(val) {
  if (!val) return null;
  if (typeof val === 'number' && Number.isFinite(val)) {
    return val > 1e12 ? Math.floor(val / 1000) : Math.floor(val);
  }
  if (typeof val === 'object' && val.seconds != null) {
    const s = Number(val.seconds);
    return Number.isFinite(s) && s > 0 ? Math.floor(s) : null;
  }
  const ms = Date.parse(String(val));
  return Number.isFinite(ms) && ms > 0 ? Math.floor(ms / 1000) : null;
}

function classifyWindow(resetSec, nowSec, hint = '') {
  const h = String(hint || '').toLowerCase();
  if (h.includes('week') || h.includes('7d') || h.includes('1w')) return '1w';
  if (h.includes('5h') || h.includes('short') || h.includes('hour')) return '5h';
  if (!resetSec) return null;
  const delta = resetSec - nowSec;
  if (delta <= 0) return null;
  if (delta <= 6 * 3600) return '5h';
  if (delta <= 8 * 86400) return '1w';
  return null;
}

function toPctFromRemaining(raw, isPercentHint = false) {
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0) return null;
  if (n > 1 || (isPercentHint && n > 1)) {
    const clamped = Math.max(0, Math.min(100, n));
    return { remaining_pct: Number(clamped.toFixed(2)), used_pct: Number((100 - clamped).toFixed(2)) };
  }
  const clamped = Math.max(0, Math.min(1, n));
  return { remaining_pct: Number((clamped * 100).toFixed(2)), used_pct: Number(((1 - clamped) * 100).toFixed(2)) };
}

function toPctFromUsed(raw, isPercentHint = false) {
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0) return null;
  if (n > 1 || (isPercentHint && n > 1)) {
    const clamped = Math.max(0, Math.min(100, n));
    return { used_pct: Number(clamped.toFixed(2)), remaining_pct: Number((100 - clamped).toFixed(2)) };
  }
  const clamped = Math.max(0, Math.min(1, n));
  return { used_pct: Number((clamped * 100).toFixed(2)), remaining_pct: Number(((1 - clamped) * 100).toFixed(2)) };
}

function extractQuotaItem(q, label, modelId, nowSec, hint = '', priority = 1) {
  if (!q || typeof q !== 'object') return null;
  let pcts = null;
  if (q.remainingFraction != null) pcts = toPctFromRemaining(q.remainingFraction, false);
  else if (q.remaining_fraction != null) pcts = toPctFromRemaining(q.remaining_fraction, false);
  else if (q.remainingPercentage != null) pcts = toPctFromRemaining(q.remainingPercentage, true);
  else if (q.remaining_percentage != null) pcts = toPctFromRemaining(q.remaining_percentage, true);
  else if (q.remainingPercent != null) pcts = toPctFromRemaining(q.remainingPercent, true);
  else if (q.remaining_percent != null) pcts = toPctFromRemaining(q.remaining_percent, true);
  else if (q.usedFraction != null) pcts = toPctFromUsed(q.usedFraction, false);
  else if (q.used_fraction != null) pcts = toPctFromUsed(q.used_fraction, false);
  else if (q.usedPercentage != null) pcts = toPctFromUsed(q.usedPercentage, true);
  else if (q.used_percentage != null) pcts = toPctFromUsed(q.used_percentage, true);

  const resetSec = parseIsoSec(
    q.resetTime || q.reset_time || q.nextResetTime || q.next_reset_time
    || q.refreshTime || q.refresh_time || q.nextRefreshTime || q.next_refresh_time
    || q.resetsAt || q.resets_at || q.refreshesAt || q.refreshes_at,
  );
  if (!pcts && resetSec == null) return null;
  const winHint = q.windowType || q.window || q.period || hint || q.name || '';
  const win = classifyWindow(resetSec, nowSec, winHint);
  const isWeeklyHint = /week|7d|1w/i.test(`${winHint}`);
  return {
    label: label || modelId || (isWeeklyHint ? 'Weekly Limit' : 'Account'),
    model_id: modelId || '',
    used_pct: pcts ? pcts.used_pct : null,
    remaining_pct: pcts ? pcts.remaining_pct : null,
    next_reset_ts: resetSec,
    window: win,
    priority: isWeeklyHint ? Math.max(priority, 2) : priority,
  };
}

function walkQuotaTree(node, path, nowSec, pushItem, depth = 0) {
  if (!node || typeof node !== 'object' || depth > 8) return;
  if (Array.isArray(node)) {
    node.forEach((el, i) => walkQuotaTree(el, `${path}[${i}]`, nowSec, pushItem, depth + 1));
    return;
  }
  const keys = Object.keys(node);
  const label = node.label || node.displayName || node.display_name || node.name || '';
  const mid = node.modelOrAlias?.model || node.modelId || node.model_id || '';
  const isAccountPath = !/clientModelConfigs|models\./i.test(path);
  const basePriority = isAccountPath ? 2 : 1;

  // Check for explicit weekly sibling fields on the same object
  const wRemKey = keys.find((k) => /^weekly.*(remain|fraction|percent)/i.test(k));
  const wResetKey = keys.find((k) => /^weekly.*(reset|refresh)/i.test(k));
  if (wRemKey || wResetKey) {
    const pcts = wRemKey ? toPctFromRemaining(node[wRemKey], /percent/i.test(wRemKey)) : null;
    const resetSec = wResetKey ? parseIsoSec(node[wResetKey]) : null;
    if (pcts || resetSec) {
      pushItem({
        label: label || 'Weekly Limit',
        model_id: mid,
        used_pct: pcts ? pcts.used_pct : null,
        remaining_pct: pcts ? pcts.remaining_pct : null,
        next_reset_ts: resetSec,
        window: '1w',
        priority: 3,
      });
    }
  }

  // Check if this node itself is a quota-like object
  const hasQuotaField = keys.some((k) => /(remaining|used)(Fraction|Percent|Percentage|_fraction|_percent|_percentage)|(reset|refresh)(Time|_time|At|_at)/i.test(k));
  if (hasQuotaField) {
    const item = extractQuotaItem(node, label || path.split('.').slice(-2).join('.'), mid, nowSec, path, basePriority);
    if (item) pushItem(item);
  }

  for (const k of keys) {
    if (/token|secret|password|email|avatar|key|prompt|instruction|system/i.test(k)) continue;
    // Skip per-model config subtrees (already parsed explicitly into modelItems / pools)
    if (/^(?:clientModelConfigs|cascadeModelConfigData|models|modelConfigs|groupedModels)$/i.test(k)) continue;
    const v = node[k];
    if (v && typeof v === 'object') {
      walkQuotaTree(v, path ? `${path}.${k}` : k, nowSec, pushItem, depth + 1);
    }
  }
}

function stripThinkingTier(label) {
  return String(label || '')
    .replace(/\s*\((?:low|medium|high|xhigh|minimal|standard|fast|thinking)\)\s*$/i, '')
    .trim();
}

function isInternalTabModel(label, modelId) {
  const s = `${label || ''} ${modelId || ''}`.toLowerCase();
  return /(?:^|[\s/])tab[_-]/.test(s);
}

function quotaGroupForModel(label, modelId) {
  const s = `${label || ''} ${modelId || ''}`.toLowerCase();
  if (s.includes('claude') || s.includes('oss')) return 'claude';
  return 'gemini';
}

function extractGroupedQuotaSummary(root, nowSec) {
  const out = {
    gemini: { live5h: null, live1w: null, families: [] },
    claude: { live5h: null, live1w: null, families: [] },
  };
  const visit = (node, depth = 0) => {
    if (!node || typeof node !== 'object' || depth > 5) return;
    if (Array.isArray(node.groups)) {
      for (const g of node.groups) {
        if (!g || typeof g !== 'object' || !Array.isArray(g.buckets)) continue;
        const gText = `${g.name || ''} ${g.description || ''} ${g.buckets.map((b) => b?.id || '').join(' ')}`.toLowerCase();
        const gid = /(?:claude|gpt|3p|anthropic|oss)/.test(gText)
          ? 'claude'
          : (gText.includes('gemini') ? 'gemini' : null);
        if (!gid) continue;
        const mDesc = String(g.description || '').match(/Models within this group:\s*(.+)$/i);
        if (mDesc) {
          out[gid].families = mDesc[1].split(',').map((s) => s.trim()).filter((s) => s && !/^orchestrator/i.test(s));
        }
        for (const b of g.buckets) {
          const item = extractQuotaItem(b, b?.name || g.name, b?.id || '', nowSec, b?.window || b?.id || '', 4);
          if (!item) continue;
          if (item.window === '5h' && !out[gid].live5h) out[gid].live5h = item;
          if (item.window === '1w' && !out[gid].live1w) out[gid].live1w = item;
        }
      }
    }
    for (const v of Object.values(node)) {
      if (v && typeof v === 'object' && !Array.isArray(v)) visit(v, depth + 1);
    }
  };
  visit(root, 0);
  return out;
}

function buildGroupLiveSignals(modelItems) {
  const groups = {
    gemini: { families: new Set(), live5h: null, live1w: null },
    claude: { families: new Set(), live5h: null, live1w: null },
  };
  const pickBetter = (cur, cand) => {
    if (!cur) return cand;
    const curUsed = (cur.used_pct ?? 0) > 0 ? 1 : 0;
    const candUsed = (cand.used_pct ?? 0) > 0 ? 1 : 0;
    if (candUsed !== curUsed) return candUsed > curUsed ? cand : cur;
    if ((cand.used_pct ?? -1) !== (cur.used_pct ?? -1)) {
      return (cand.used_pct ?? -1) > (cur.used_pct ?? -1) ? cand : cur;
    }
    return (cand.next_reset_ts ?? Infinity) < (cur.next_reset_ts ?? Infinity) ? cand : cur;
  };
  for (const m of modelItems) {
    const gid = quotaGroupForModel(m.label, m.model_id);
    const g = groups[gid];
    const fam = stripThinkingTier(m.label) || m.label || m.model_id;
    if (fam && !/^orchestrator/i.test(fam)) g.families.add(fam);
    if (m.window === '5h' && (m.next_reset_ts || m.used_pct != null)) {
      g.live5h = pickBetter(g.live5h, m);
    }
  }
  return {
    gemini: { families: [...groups.gemini.families], live5h: groups.gemini.live5h },
    claude: { families: [...groups.claude.families], live5h: groups.claude.live5h },
  };
}

async function fetchLiveQuota(force = false) {
  if (!force && liveQuotaCache.data && Date.now() - liveQuotaCache.fetchedAt < QUOTA_TTL_MS) {
    return liveQuotaCache.data;
  }
  const nowSec = Math.floor(Date.now() / 1000);
  const meta = { metadata: { ideName: 'antigravity', extensionName: 'antigravity' } };
  const [userStatusResp, availResp, quotaSummaryResp] = await Promise.all([
    lsRequest('GetUserStatus', meta).catch(() => null),
    lsRequest('GetAvailableModels', meta).catch(() => null),
    lsRequest('RetrieveUserQuotaSummary', meta).catch(() => null),
  ]);

  const items = [];
  const modelItems = [];
  const seenKey = new Set();
  const seenModelKey = new Set();
  const pushItem = (it, isModel = false) => {
    if (!it) return;
    const k = `${it.label}|${it.window || ''}|${it.next_reset_ts || ''}|${it.used_pct ?? ''}`;
    if (!seenKey.has(k)) {
      seenKey.add(k);
      items.push(it);
    }
    if (isModel && it.label && !isInternalTabModel(it.label, it.model_id)) {
      const mk = `${it.model_id || it.label}|${it.next_reset_ts || ''}`;
      if (!seenModelKey.has(mk)) {
        seenModelKey.add(mk);
        modelItems.push(it);
      }
    }
  };

  let planName = '';
  const us = userStatusResp?.userStatus || userStatusResp?.response?.userStatus || userStatusResp;
  if (us && typeof us === 'object') {
    planName = us.planStatus?.planInfo?.planName
      || us.userTier?.name
      || us.planInfo?.planName
      || '';
    const configs = us.cascadeModelConfigData?.clientModelConfigs || [];
    for (const c of configs) {
      const label = c.label || c.displayName || '';
      const mid = c.modelId || c.modelOrAlias?.model || '';
      pushItem(extractQuotaItem(c.quotaInfo, label, mid, nowSec, 'model', 1), true);
      pushItem(extractQuotaItem(c.weeklyQuotaInfo, label, mid, nowSec, 'weekly', 2), false);
    }
    walkQuotaTree(us, 'userStatus', nowSec, (it) => pushItem(it, false));
  }

  const availModels = availResp?.response?.models || availResp?.models || {};
  for (const [id, m] of Object.entries(availModels)) {
    const label = m?.displayName || id;
    pushItem(extractQuotaItem(m?.quotaInfo, label, id, nowSec, 'model', 1), true);
    pushItem(extractQuotaItem(m?.weeklyQuotaInfo, label, id, nowSec, 'weekly', 2), false);
  }
  if (availResp && typeof availResp === 'object') {
    walkQuotaTree(availResp, 'avail', nowSec, (it) => pushItem(it, false));
  }
  if (quotaSummaryResp && typeof quotaSummaryResp === 'object') {
    walkQuotaTree(quotaSummaryResp, 'quotaSummary', nowSec, (it) => pushItem({ ...it, priority: Math.max(it.priority ?? 1, 3) }, false));
  }

  const groupSignals = buildGroupLiveSignals(modelItems);
  const summaryGroups = extractGroupedQuotaSummary({ quotaSummaryResp, us }, nowSec);

  // Pick account-level weekly signal (only priority >= 2 and never a per-model 7d entry or 3p/claude bucket)
  const pickAccountWeekly = () => {
    const cands = items.filter((x) => {
      if (x.window !== '1w') return false;
      if (!x.next_reset_ts && x.used_pct == null) return false;
      if ((x.priority ?? 1) <= 1) return false;
      if (/argon|neon|hydrogen|carbon|flash|claude|oss|3p|gpt/i.test(`${x.label || ''} ${x.model_id || ''}`)) return false;
      return true;
    });
    if (!cands.length) return null;
    cands.sort((a, b) => ((b.priority ?? 1) - (a.priority ?? 1)) || ((b.used_pct ?? -1) - (a.used_pct ?? -1)));
    return cands[0];
  };

  for (const gid of ['gemini', 'claude']) {
    if (!groupSignals[gid].families.length && summaryGroups[gid].families.length) {
      groupSignals[gid].families = summaryGroups[gid].families;
    }
    if (summaryGroups[gid].live5h) groupSignals[gid].live5h = summaryGroups[gid].live5h;
    if (summaryGroups[gid].live1w) groupSignals[gid].live1w = summaryGroups[gid].live1w;
  }
  if (!groupSignals.gemini.live1w) {
    groupSignals.gemini.live1w = pickAccountWeekly();
  }

  const result = {
    available: items.length > 0 || Boolean(groupSignals.gemini.live5h || groupSignals.gemini.live1w),
    plan: planName,
    group_signals: groupSignals,
    detected_weekly: groupSignals.gemini.live1w,
    models: modelItems.slice(0, 40),
  };
  liveQuotaCache = { fetchedAt: Date.now(), data: result };
  return result;
}

const VALID_QUOTA_IDS = ['gemini-5h', 'gemini-1w', 'claude-5h', 'claude-1w'];
const LEGACY_QUOTA_ALIAS = { '5h': 'gemini-5h', '1w': 'gemini-1w' };

function normalizeQuotaWid(raw) {
  const w = LEGACY_QUOTA_ALIAS[raw] || raw;
  return VALID_QUOTA_IDS.includes(w) ? w : 'gemini-5h';
}

function readQuotaConfig() {
  if (!existsSync(QUOTA_CONFIG_PATH)) return {};
  try {
    const raw = JSON.parse(readFileSync(QUOTA_CONFIG_PATH, 'utf8'));
    if (!raw || typeof raw !== 'object') return {};
    // Migrate legacy '5h' / '1w' keys to 'gemini-5h' / 'gemini-1w' in memory
    const out = { ...raw };
    if (out['5h'] && !out['gemini-5h']) out['gemini-5h'] = out['5h'];
    if (out['1w'] && !out['gemini-1w']) out['gemini-1w'] = out['1w'];
    return out;
  } catch {
    return {};
  }
}

async function getQuota(forceLive = false) {
  const live = await fetchLiveQuota(forceLive);
  const cfg = readQuotaConfig();
  const gs = live.group_signals || {
    gemini: { families: [], live5h: null },
    claude: { families: [], live5h: null },
  };

  const buildSpec = (id, durationSec, det, filter) => {
    const man = cfg[id];
    if (man && man.enabled) {
      return {
        id,
        duration_sec: durationSec,
        next_reset_ts: man.next_reset_ts || (det ? det.next_reset_ts : null),
        used_pct: man.used_pct != null ? Number(man.used_pct) : (det ? det.used_pct : null),
        source: 'manual',
        ...filter,
      };
    }
    if (det) {
      return {
        id,
        duration_sec: durationSec,
        next_reset_ts: det.next_reset_ts,
        used_pct: det.used_pct,
        source: 'live',
        ...filter,
      };
    }
    return { id, duration_sec: durationSec, next_reset_ts: null, used_pct: null, source: 'rolling', ...filter };
  };

  const geminiFilter = { exclude_prefixes: ['claude', 'gpt-oss'] };
  const claudeFilter = { model_prefixes: ['claude', 'gpt-oss'] };

  const specs = [
    buildSpec('gemini-5h', 18000, gs.gemini?.live5h || null, geminiFilter),
    buildSpec('gemini-1w', 604800, gs.gemini?.live1w || live.detected_weekly || null, geminiFilter),
    buildSpec('claude-5h', 18000, gs.claude?.live5h || null, claudeFilter),
    buildSpec('claude-1w', 604800, gs.claude?.live1w || null, claudeFilter),
  ];

  const { cmd, pre } = await findPython();
  const args = [
    ...pre,
    USAGE_SCRIPT,
    '--mode', 'quota',
    '--conversations-dir', CONVERSATIONS,
    '--cache-file', USAGE_CACHE_PATH,
    '--windows-json', JSON.stringify(specs),
  ];
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args, 30000);
  const parsed = JSON.parse(out);
  const wins = parsed.windows || {};

  const groups = [
    {
      id: 'gemini',
      families: gs.gemini?.families || [],
      w5: wins['gemini-5h'] || null,
      w1: wins['gemini-1w'] || null,
    },
    {
      id: 'claude',
      families: gs.claude?.families || [],
      w5: wins['claude-5h'] || null,
      w1: wins['claude-1w'] || null,
    },
  ];

  return {
    now_ts: parsed.now_ts,
    total_databases: parsed.total_databases,
    windows: {
      '5h': wins['gemini-5h'] || null,
      '1w': wins['gemini-1w'] || null,
    },
    groups,
    plan: live.plan,
    live_available: live.available,
    config: cfg,
    updatedAt: new Date().toISOString(),
  };
}

async function saveQuotaConfig(body) {
  const payload = typeof body === 'string' ? JSON.parse(body) : (body || {});
  if (payload.reset) {
    if (existsSync(QUOTA_CONFIG_PATH)) unlinkSync(QUOTA_CONFIG_PATH);
    return getQuota(true);
  }
  const current = readQuotaConfig();
  for (const [rawWid, entry] of Object.entries(payload)) {
    const wid = normalizeQuotaWid(rawWid);
    if (!VALID_QUOTA_IDS.includes(wid)) continue;
    if (!entry || entry.clear) {
      delete current[wid];
      if (wid === 'gemini-5h') delete current['5h'];
      if (wid === 'gemini-1w') delete current['1w'];
    } else {
      const used = entry.used_pct != null && entry.used_pct !== '' ? Math.max(0, Math.min(100, Number(entry.used_pct))) : null;
      const nextTs = parseIsoSec(entry.next_reset_ts);
      current[wid] = {
        enabled: true,
        used_pct: Number.isFinite(used) ? used : null,
        next_reset_ts: nextTs,
        saved_at: Math.floor(Date.now() / 1000),
      };
    }
  }
  mkdirSync(DATA_DIR, { recursive: true });
  writeFileSync(QUOTA_CONFIG_PATH, JSON.stringify(current, null, 2));
  return getQuota(false);
}

app.page('/', () => new Response(readFileSync(join(HERE, 'index.html'), 'utf8'), { contentType: 'text/html' }));

app.api('/api/report', async (data) => {
  try {
    return await report(data.conversationId, data.workspace);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/usage/session', async (data) => {
  try {
    return await sessionUsage(data.conversationId);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/usage/history', async (data) => {
  try {
    return await historyUsage(data.range, data.start, data.end);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/pricing', async () => {
  try {
    return await getPricing();
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/pricing/save', async (data) => {
  try {
    const rules = typeof data.rules === 'string' ? JSON.parse(data.rules) : data.rules;
    return await savePricing({ rules });
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/pricing/reset', async () => {
  try {
    return await savePricing({ reset: true });
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/quota', async (data) => {
  try {
    return await getQuota(data.force === '1' || data.force === 'true');
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/quota/save', async (data) => {
  try {
    const wid = normalizeQuotaWid(data.wid);
    return await saveQuotaConfig({
      [wid]: {
        used_pct: data.used_pct,
        next_reset_ts: data.next_reset_ts ? Number(data.next_reset_ts) : null,
      },
    });
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/quota/clear', async (data) => {
  try {
    const wid = normalizeQuotaWid(data.wid);
    return await saveQuotaConfig({ [wid]: { clear: true } });
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.run();
refreshCatalog();
