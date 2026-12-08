import {realpathSync} from 'node:fs';
import {dirname, join} from 'node:path';

const real = (p) => {
  try { return {real: realpathSync(p)}; } catch (e) { return {code: String(e?.code || '')}; }
};

function pendingName(p) {
  const tail = [];
  for (let cur = p; ;) {
    const r = real(cur);
    if (r.real) {
      if (tail.some((s) => s === '.' || s === '..')) return null;
      return join(r.real, ...tail);
    }
    if (r.code !== 'ENOENT') return null;
    const up = dirname(cur);
    if (up === cur) return null;
    tail.unshift(cur.slice(up === '/' ? 1 : up.length + 1));
    cur = up;
  }
}

/**
 * Whether two session references are the same file: `same`, `different`, or `unknown` when that cannot be
 * checked. Pi creates a new session file late, so two missing files with one name in one directory are the same.
 */
export function sessionIdentity(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || !a || !b) return 'unknown';
  const ra = real(a), rb = real(b);
  if (ra.real && rb.real) return ra.real === rb.real ? 'same' : 'different';
  if (ra.code !== 'ENOENT' || rb.code !== 'ENOENT') return 'unknown';
  const na = pendingName(a), nb = pendingName(b);
  return na && nb && na === nb ? 'same' : 'unknown';
}

// Pi may use only the descriptor and credentials of this Office home and native session.
export function piEndpointIdentity(home, descriptor, session, endpoint) {
  if (!home || !descriptor || !endpoint?.socketPath || !endpoint?.tokenFile) return 'invalid';
  try {
    const dir = realpathSync(join(home, 'sock'));
    if (dirname(realpathSync(descriptor)) !== dir || dirname(realpathSync(endpoint.tokenFile)) !== dir
        || realpathSync(endpoint.socketPath) !== join(dir, 'officed.sock')) return 'invalid';
  } catch { return 'unknown'; }
  return sessionIdentity(endpoint.hostSessionRef, session);
}
