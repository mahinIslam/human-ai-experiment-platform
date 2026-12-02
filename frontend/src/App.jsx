import { useEffect, useState } from 'react';

export default function App() {
  const [status, setStatus] = useState('Checking backend and database…');

  useEffect(() => {
    const request = new AbortController();

    async function checkHealth() {
      try {
        const response = await fetch('/api/health', { signal: request.signal });
        const health = await response.json();
        if (!response.ok || health.status !== 'ok' || health.database !== 'connected') {
          throw new Error('Unhealthy response');
        }
        setStatus('Backend and MongoDB are connected.');
      } catch {
        if (!request.signal.aborted) setStatus('Backend or MongoDB is unavailable.');
      }
    }

    checkHealth();
    return () => request.abort();
  }, []);

  return (
    <main>
      <h1>Human–AI Experiment Platform</h1>
      <p role="status">{status}</p>
    </main>
  );
}
