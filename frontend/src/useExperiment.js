import { useEffect, useReducer, useRef, useState } from 'react';
import { experimentSocket, sessionRequest } from './experimentApi.js';

const TOKEN_KEY = 'group-decision-token';
const EXPIRED = 'Your previous session is no longer available. You can join a new experiment.';
const NEW_EXPERIMENT = 'A new experiment is ready. Join when you’re ready.';

function storedToken() {
  try {
    return sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

function storeToken(token) {
  try {
    if (token) sessionStorage.setItem(TOKEN_KEY, token);
    else sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    // Participation still works in this tab when browser storage is disabled.
  }
}

export function useDeadline(deadline, serverOffset) {
  const [, tick] = useReducer((count) => count + 1, 0);
  useEffect(() => {
    if (!deadline) return;
    const timer = window.setInterval(tick, 200);
    return () => window.clearInterval(timer);
  }, [deadline]);
  return deadline ? Math.max(0, Math.ceil((Date.parse(deadline) - Date.now() - serverOffset) / 1000)) : null;
}

export function useExperiment() {
  const [token, setToken] = useState(storedToken);
  const [participant, setParticipant] = useState(null);
  const [connection, setConnection] = useState(() => storedToken() ? 'connecting' : 'idle');
  const [retry, setRetry] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [serverOffset, setServerOffset] = useState(0);
  const [votedRounds, setVotedRounds] = useState([]);
  const [pendingRound, setPendingRound] = useState(null);
  const pending = useRef(null);
  const socket = useRef(null);
  const sessionId = useRef(null);

  function clearPending() {
    pending.current = null;
    setPendingRound(null);
  }

  function markVoted(round) {
    setVotedRounds((rounds) => rounds.includes(round) ? rounds : [...rounds, round]);
  }

  function leaveSession(message) {
    storeToken(null);
    setToken(null);
    setParticipant(null);
    sessionId.current = null;
    setConnection('idle');
    setVotedRounds([]);
    clearPending();
    setError('');
    setNotice(message);
  }

  function adoptSession(data, offset) {
    sessionId.current = data.session.session_id;
    storeToken(data.token);
    setServerOffset(offset);
    setParticipant({ player: data.player, session: data.session });
    setConnection('connecting');
    setVotedRounds([]);
    clearPending();
    setToken(data.token);
  }

  useEffect(() => {
    if (!token) return;
    const controller = new AbortController();
    let active = true;
    let attempts = 0;
    let retryTimer;
    let handshakeTimer;
    let currentSocket;

    function retryConnection() {
      if (!active) return;
      setConnection('reconnecting');
      retryTimer = window.setTimeout(restore, Math.min(800 * 2 ** attempts++, 5000));
    }

    function applySnapshot(player, session) {
      if (sessionId.current && session.session_id !== sessionId.current) return;
      sessionId.current = session.session_id;
      setParticipant((current) => current && current.session.revision > session.revision
        ? current : { player, session });
    }

    async function restore() {
      try {
        const { data, serverOffset: offset } = await sessionRequest('reconnect', { token }, controller.signal);
        if (!active) return;
        setServerOffset(offset);
        setVotedRounds(data.voted_rounds ?? []);
        applySnapshot(data.player, data.session);
        currentSocket = experimentSocket();
        socket.current = currentSocket;
      } catch (failure) {
        if (!active) return;
        if (failure.status === 401 || failure.status === 422) leaveSession(EXPIRED);
        else retryConnection();
        return;
      }

      const ws = currentSocket;
      const restoredSessionId = sessionId.current;
      handshakeTimer = window.setTimeout(() => ws.close(), 8000);
      ws.onopen = () => {
        if (active) ws.send(JSON.stringify({ type: 'authenticate', token }));
      };
      ws.onmessage = ({ data }) => {
        if (!active || sessionId.current !== restoredSessionId) return;
        let event;
        try {
          event = JSON.parse(data);
        } catch {
          return;
        }
        if (event.type === 'session_snapshot') {
          window.clearTimeout(handshakeTimer);
          attempts = 0;
          if (Number.isFinite(event.server_time_ms)) {
            setServerOffset(event.server_time_ms - Date.now());
          }
          applySnapshot(event.player, event.session);
          setConnection('connected');
        } else if (event.type === 'vote_accepted') {
          markVoted(event.round);
          clearPending();
        } else if (event.type === 'error') {
          if (event.code === 'duplicate_vote' && pending.current !== null) {
            markVoted(pending.current);
          } else {
            setError(event.detail);
          }
          clearPending();
        } else if (event.type === 'experiment_created') {
          leaveSession(NEW_EXPERIMENT);
        }
      };
      ws.onclose = ({ code }) => {
        window.clearTimeout(handshakeTimer);
        if (socket.current === ws) socket.current = null;
        if (!active || sessionId.current !== restoredSessionId) return;
        clearPending();
        if (code === 4001) setConnection('replaced');
        else if (code === 4002) leaveSession(NEW_EXPERIMENT);
        else retryConnection();
      };
    }

    restore();
    return () => {
      active = false;
      controller.abort();
      window.clearTimeout(retryTimer);
      window.clearTimeout(handshakeTimer);
      currentSocket?.close();
      if (socket.current === currentSocket) socket.current = null;
    };
  }, [token, retry]);

  async function join() {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const { data, serverOffset: offset } = await sessionRequest('join');
      adoptSession(data, offset);
    } catch (failure) {
      setError(failure.status === 409
        ? 'This experiment is full or already underway. Try again when a new one opens.'
        : 'Could not join the experiment. Please try again.');
    } finally {
      setBusy(false);
    }
  }

  async function startNew() {
    setBusy(true);
    setError('');
    try {
      const { data, serverOffset: offset } = await sessionRequest('new', { token, session_id: participant.session.session_id });
      if (data.token) adoptSession(data, offset);
      else leaveSession(NEW_EXPERIMENT);
    } catch (failure) {
      if (failure.status === 401) leaveSession(EXPIRED);
      else setError('Could not start a new experiment. Please try again.');
    } finally {
      setBusy(false);
    }
  }

  function send(type, round, fields) {
    if (connection !== 'connected' || socket.current?.readyState !== WebSocket.OPEN) {
      setError('The connection is interrupted. Please wait for it to reconnect.');
      return false;
    }
    if (type === 'vote' && (pending.current !== null || votedRounds.includes(round))) return false;
    setError('');
    try {
      socket.current.send(JSON.stringify({
        type, round, session_id: participant.session.session_id, ...fields,
      }));
      if (type === 'vote') {
        pending.current = round;
        setPendingRound(round);
      }
      return true;
    } catch {
      setError('Could not send your action. Please try again after reconnecting.');
      return false;
    }
  }

  function reconnect() {
    setError('');
    setConnection('reconnecting');
    setRetry((count) => count + 1);
  }

  return {
    participant, restoring: !!token && !participant, connection, busy, error, notice, serverOffset,
    votedRounds, pendingRound, join, startNew, reconnect, send,
  };
}
