/** Direct Act API client — every call goes to the real FastAPI backend (/api/v1). */
import axios from 'axios';

// Sign-in uses an HttpOnly session cookie set by the server: this code never sees
// the session token. The CSRF token for the session is kept in memory only.
const LEGACY_TOKEN_KEY = 'directact_token';
try { localStorage.removeItem(LEGACY_TOKEN_KEY); } catch { /* storage unavailable */ }

let csrfToken = null;
export const setCsrfToken = (t) => { csrfToken = t || null; };

export const http = axios.create({ baseURL: '/api/v1', timeout: 30000, withCredentials: true });

const SAFE = new Set(['get', 'head', 'options']);
http.interceptors.request.use((config) => {
  if (csrfToken && !SAFE.has(String(config.method || 'get').toLowerCase())) {
    config.headers['X-CSRF-Token'] = csrfToken;
  }
  return config;
});

let onUnauthorized = null;
export const setUnauthorizedHandler = (fn) => { onUnauthorized = fn; };
http.interceptors.response.use(
  (r) => r,
  (err) => {
    if (err?.response?.status === 401 && onUnauthorized && !String(err.config?.url || '').startsWith('/auth/')) {
      onUnauthorized();
    }
    return Promise.reject(err);
  },
);

/** Human-readable message for an axios error (FastAPI `detail` aware). */
export function errorMessage(err, fallback = 'Something went wrong. Please try again.') {
  const detail = err?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return detail[0].msg.replace(/^Value error, /, '');
  if (detail && typeof detail === 'object' && detail.message) return String(detail.message);
  if (err?.code === 'ECONNABORTED') return 'The server took too long to answer.';
  if (err && !err.response && err.request) return 'Cannot reach the Direct Act server. Is the backend running?';
  return fallback;
}

// ── Auth ──
export const authApi = {
  register: (body) => http.post('/auth/register', body).then((r) => r.data),
  login: (body) => http.post('/auth/login', body).then((r) => r.data),
  session: () => http.get('/auth/session').then((r) => r.data),
  me: () => http.get('/auth/me').then((r) => r.data),
  logout: () => http.post('/auth/logout'),
  logoutAll: () => http.post('/auth/logout-all'),
};

// ── Public contact form (no sign-in needed) ──
export const contactApi = {
  send: (body) => http.post('/contact', body).then((r) => r.data),
};

// ── Conversations (sessions) + messages ──
export const sessionsApi = {
  list: () => http.get('/sessions', { params: { limit: 100 } }).then((r) => r.data),
  create: (name = 'New conversation') => http.post('/sessions', { name }).then((r) => r.data),
  remove: (id) => http.delete(`/sessions/${id}`),
  messages: (id) => http.get(`/chat/${id}/messages`).then((r) => r.data),
};

// ── Chrome profiles + persistent browser session ──
export const browserApi = {
  profiles: () => http.get('/chrome/profiles').then((r) => r.data),
  authorize: (id) => http.post(`/chrome/profiles/${encodeURIComponent(id)}/authorize`).then((r) => r.data),
  revoke: (id) => http.delete(`/chrome/profiles/${encodeURIComponent(id)}/authorize`).then((r) => r.data),
  activate: (id) => http.post(`/chrome/profiles/${encodeURIComponent(id)}/activate`).then((r) => r.data),
  status: () => http.get('/browser/status').then((r) => r.data),
  networkAllowlist: () => http.get('/browser/network-allowlist').then((r) => r.data.entries),
  setNetworkAllowlist: (entries) => http.put('/browser/network-allowlist', { entries }).then((r) => r.data.entries),
  // Up to ~90 s: in "existing" mode Chrome asks the person to Allow the connection first.
  connect: () => http.post('/browser/connect', null, { timeout: 120000 }).then((r) => r.data),
  mode: () => http.get('/browser/mode').then((r) => r.data),
  setMode: (mode) => http.put('/browser/mode', { mode }).then((r) => r.data),
  close: () => http.post('/browser/close', { confirm: true }).then((r) => r.data),
};

// ── Desktop applications, authorized folders, emergency stop ──
export const desktopApi = {
  status: () => http.get('/desktop/status').then((r) => r.data),
  update: (patch) => http.put('/desktop/settings', patch).then((r) => r.data),
  apps: (refresh = false) => http.get('/desktop/apps', { params: { refresh }, timeout: 60000 }).then((r) => r.data),
  authorizedApps: () => http.get('/desktop/apps/authorized').then((r) => r.data.apps),
  revokeApp: (id) => http.delete(`/desktop/apps/authorized/${encodeURIComponent(id)}`).then((r) => r.data),
  folders: () => http.get('/desktop/folders').then((r) => r.data.folders),
  standardFolders: () => http.get('/desktop/folders').then((r) => r.data.standard_folders || []),
  addFolder: (body) => http.post('/desktop/folders', body).then((r) => r.data),
  updateFolder: (id, patch) => http.patch(`/desktop/folders/${id}`, patch).then((r) => r.data),
  removeFolder: (id) => http.delete(`/desktop/folders/${id}`).then((r) => r.data),
  searchFiles: (q) => http.get('/desktop/files/search', { params: { q } }).then((r) => r.data),
  tasks: () => http.get('/desktop/tasks').then((r) => r.data.tasks),
  emergencyStop: () => http.post('/desktop/emergency-stop').then((r) => r.data),
};

// ── Memory, history, documents ──
export const memoryApi = {
  tasks: (params = {}) => http.get('/memory/tasks', { params: { limit: 200, ...params } }).then((r) => r.data.tasks),
  task: (id) => http.get(`/memory/tasks/${id}`).then((r) => r.data),
  deleteTask: (id) => http.delete(`/memory/tasks/${id}`),
  search: (q, limit = 30) => http.get('/memory/search', { params: { q, limit } }).then((r) => r.data.results),
  deleteAll: () => http.delete('/memory', { params: { confirm: true } }).then((r) => r.data.deleted_tasks),
  retention: (days) => http.post('/memory/retention', { days }).then((r) => r.data.deleted_tasks),
  artifacts: () => http.get('/memory/artifacts').then((r) => r.data.artifacts),
  artifact: (id) => http.get(`/memory/artifacts/${id}`).then((r) => r.data),
  artifactBlob: (id) => http.get(`/memory/artifacts/${id}/file`, { responseType: 'blob', timeout: 120000 }).then((r) => r.data),
};

export const healthApi = {
  basic: () => http.get('/health').then((r) => r.data),
};
