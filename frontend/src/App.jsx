import { useEffect, useRef, useState } from 'react';
import { activeExperiment } from './experimentApi.js';
import { Discussion, Results, Voting, Waiting, Welcome } from './ExperimentScreens.jsx';
import { Icon } from './experimentUi.jsx';
import { useDeadline, useExperiment } from './useExperiment.js';
import './experiment.css';

export default function App() {
  const experiment = useExperiment();
  const { participant, connection, restoring, busy, error, notice } = experiment;
  const session = participant?.session;
  const player = participant?.player;
  const phase = session?.phase;
  const seconds = useDeadline(session?.phase_deadline_at, experiment.serverOffset);
  const tieBreak = phase === 'tie_break_voting';
  const round = tieBreak ? 3 : phase?.startsWith('round_2') ? 2 : 1;
  const disabled = connection !== 'connected' || seconds === 0;
  const view = useRef(null);
  const screen = phase ?? (restoring ? 'restoring' : 'welcome');
  const [welcomeDemo, setWelcomeDemo] = useState(false);
  const demo = session?.demo_mode ?? welcomeDemo;

  useEffect(() => {
    view.current?.querySelector('h1')?.focus({ preventScroll: true });
  }, [screen]);

  useEffect(() => {
    if (screen !== 'welcome') return;
    const request = new AbortController();
    activeExperiment(request.signal)
      .then(({ demo_mode }) => {
        if (!request.signal.aborted) setWelcomeDemo(demo_mode);
      })
      .catch(() => {});
    return () => request.abort();
  }, [screen]);

  let content;
  if (restoring) {
    content = (
      <section className="surface centered loading">
        <h1 tabIndex="-1">Restoring your session</h1>
        <p className="intro" role="status">Connecting to the experiment…</p>
      </section>
    );
  } else if (phase === 'waiting') {
    content = <Waiting player={player} players={session.players} demo={demo} seconds={seconds} />;
  } else if (phase?.endsWith('_discussion')) {
    content = <Discussion key={phase} round={round} seconds={seconds} messages={session.messages}
      player={player} disabled={disabled} onSend={(text) => experiment.send('chat', round, { text })} />;
  } else if (phase?.endsWith('_voting')) {
    content = <Voting key={phase} round={round} tieBreak={tieBreak} player={player}
      players={tieBreak ? session.tie_break_candidates : session.players}
      disabled={connection !== 'connected'} voted={experiment.votedRounds.includes(round)}
      pending={experiment.pendingRound === round}
      onVote={(candidate) => experiment.send('vote', round, { candidate })} />;
  } else if (phase === 'results') {
    content = <Results result={session.result} players={session.players} busy={busy} onStartNew={experiment.startNew} />;
  } else {
    content = <Welcome busy={busy} onJoin={experiment.join} demo={demo} />;
  }

  return (
    <>
      <header className="masthead">
        <div className="masthead-inner">
          <div className="brand"><span className="brand-mark"><Icon name="people" /></span>Group Decision Experiment</div>
          <div className="masthead-labels">
            {demo && <span className="identity">Demo mode</span>}
            {player && <span className="identity">Player {player} <span>· You</span></span>}
          </div>
        </div>
      </header>
      <main className="page" ref={view}>
        {connection === 'reconnecting' && (
          <div className="banner" role="status">
            <span>Connection interrupted. Reconnecting…</span>
            <button type="button" className="text-button" onClick={experiment.reconnect}>Retry now</button>
          </div>
        )}
        {connection === 'replaced' && (
          <div className="banner" role="status">
            <span>This session is open in another tab.</span>
            <button type="button" className="text-button" onClick={experiment.reconnect}>Resume here</button>
          </div>
        )}
        {participant && connection === 'connecting' && <p className="banner" role="status">Connecting to live updates…</p>}
        {notice && <p className="banner" role="status">{notice}</p>}
        {error && <p className="banner banner-error" role="alert">{error}</p>}
        {content}
      </main>
    </>
  );
}
