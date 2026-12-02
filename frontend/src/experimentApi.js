export class RequestError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export async function sessionRequest(action, body, signal) {
  const started = Date.now();
  const response = await fetch(`/api/session/${action}`, {
    method: 'POST',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal,
    cache: 'no-store',
  });
  const serverDate = Date.parse(response.headers.get('Date'));
  const serverOffset = Number.isFinite(serverDate) ? serverDate + 500 - (started + Date.now()) / 2 : 0;
  const data = await response.json().catch(() => null);
  if (!response.ok || !data) {
    throw new RequestError(response.status, 'The experiment server is temporarily unavailable. Please try again.');
  }
  return { data, serverOffset };
}

export function experimentSocket() {
  const url = new URL('/ws', window.location.href);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  return new WebSocket(url);
}
