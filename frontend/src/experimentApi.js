const apiOrigin = import.meta.env.VITE_API_ORIGIN || window.location.origin;

export class RequestError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export async function sessionRequest(action, body, signal) {
  const started = Date.now();
  const response = await fetch(new URL(`/api/session/${action}`, apiOrigin), {
    method: 'POST',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal,
    cache: 'no-store',
  });
  const serverTime = Number(response.headers.get('X-Experiment-Time'));
  const serverOffset = serverTime > 0 ? serverTime - (started + Date.now()) / 2 : 0;
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    throw new RequestError(response.status, 'The experiment server is temporarily unavailable. Please try again.');
  }
  return { data, serverOffset };
}

export function experimentSocket() {
  const url = new URL('/ws', apiOrigin);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  return new WebSocket(url);
}

export async function activeExperiment(signal) {
  const response = await fetch(new URL('/api/session', apiOrigin), { signal, cache: 'no-store' });
  if (!response.ok) throw new RequestError(response.status, 'Could not load the experiment');
  return response.json();
}
