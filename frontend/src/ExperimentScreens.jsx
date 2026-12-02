import { useEffect, useRef, useState } from 'react';
import { Icon, PhaseHeading, PlayerBadge } from './experimentUi.jsx';

const FORMAT = [
  ['people', '3 players', 'You and two other participants'],
  ['chat', '2 rounds', 'A discussion and a vote in each round'],
  ['clock', 'About 2–3 minutes', 'After the experiment starts'],
];

export function Welcome({ busy, onJoin }) {
  return (
    <section className="surface welcome">
      <div className="screen-icon"><Icon name="people" /></div>
      <h1 tabIndex="-1">Welcome to the experiment</h1>
      <p className="intro">You’ll discuss who should be your group’s <strong>Decision Maker</strong>, then vote at the end of each round.</p>
      <ul className="format-grid">
        {FORMAT.map(([icon, title, detail]) => (
          <li key={title}>
            <Icon name={icon} />
            <strong>{title}</strong>
            <span>{detail}</span>
          </li>
        ))}
      </ul>
      <button className="primary welcome-button" onClick={onJoin} disabled={busy}>
        {busy ? 'Joining…' : 'Join Experiment'}
      </button>
    </section>
  );
}

export function Waiting({ player, players }) {
  return (
    <section className="surface centered waiting">
      <div className="screen-icon"><Icon name="clock" /></div>
      <h1 tabIndex="-1">Waiting for the experiment to begin</h1>
      <p className="intro">You’re Player {player}. The first discussion starts automatically when the group is ready.</p>
      <ul className="player-row" aria-label="Group participants">
        {players.map((label) => (
          <li key={label}>
            <PlayerBadge player={label} current={label === player} />
            <strong>Player {label}</strong>
            {label === player && <span className="you-label">You</span>}
          </li>
        ))}
      </ul>
      <p className="note"><Icon name="clock" /> Please keep this tab open while you wait.</p>
    </section>
  );
}

const messageTime = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', second: '2-digit' });

export function Discussion({ round, seconds, messages, player, disabled, onSend }) {
  const [draft, setDraft] = useState('');
  const transcript = useRef(null);
  const atBottom = useRef(true);

  useEffect(() => {
    const list = transcript.current;
    if (list && (atBottom.current || messages.at(-1)?.sender === player)) list.scrollTop = list.scrollHeight;
  }, [messages.length, player]);

  function submit(event) {
    event.preventDefault();
    const text = draft.trim();
    if (!disabled && text && onSend(text)) setDraft('');
  }

  return (
    <section className="surface workspace">
      <PhaseHeading title="Group discussion" round={round} seconds={seconds} />
      <p className="note"><Icon name="chat" /> Discuss who would be the most suitable Decision Maker for your group.</p>
      <div className="transcript" ref={transcript} role="log" aria-label="Group discussion messages"
        onScroll={(event) => {
          const { scrollHeight, scrollTop, clientHeight } = event.currentTarget;
          atBottom.current = scrollHeight - scrollTop - clientHeight < 60;
        }}
      >
        {messages.length === 0 && (
          <div className="empty-chat">
            <Icon name="chat" />
            <strong>The discussion is open</strong>
            <p>Start by sharing what you’d look for in a Decision Maker.</p>
          </div>
        )}
        {messages.map((message, index) => {
          const own = message.sender === player;
          return (
            <div key={message.message_id}>
              {round === 2 && messages[index - 1]?.round !== message.round &&
                <p className="round-divider">Round {message.round}</p>}
              <article className={`message${own ? ' message-own' : ''}`}>
                <PlayerBadge player={message.sender} current={own} />
                <div>
                  <div className="message-byline">
                    <strong>Player {message.sender}{own ? ' (you)' : ''}</strong>
                    <time dateTime={message.created_at}>{messageTime.format(new Date(message.created_at))}</time>
                  </div>
                  <p>{message.text}</p>
                </div>
              </article>
            </div>
          );
        })}
      </div>
      <form className="composer" onSubmit={submit}>
        <label className="sr-only" htmlFor="chat-message">Message</label>
        <input id="chat-message" autoComplete="off" maxLength={1000} value={draft}
          onChange={(event) => setDraft(event.target.value)} placeholder="Write a message…" disabled={disabled} />
        <button className="primary" type="submit" disabled={disabled || !draft.trim()}>Send</button>
      </form>
      {seconds === 0 && <p className="phase-closed" role="status">Discussion has ended. Waiting for the next phase.</p>}
    </section>
  );
}

export function Voting({ round, seconds, player, players, voted, pending, disabled, onVote }) {
  const [candidate, setCandidate] = useState('');
  return (
    <section className="surface workspace">
      <PhaseHeading title="Voting" round={round} seconds={seconds} />
      {voted ? (
        <div className="vote-confirmation" role="status">
          <div className="screen-icon"><Icon name="check" /></div>
          <h2>Vote recorded</h2>
          <p>Waiting for this round to finish. You can keep this tab open.</p>
        </div>
      ) : (
        <form className="vote-form" onSubmit={(event) => {
          event.preventDefault();
          if (candidate && !disabled && !pending) onVote(candidate);
        }}>
          <fieldset disabled={disabled || pending}>
            <legend>Who should be the Decision Maker?</legend>
            <p className="muted vote-hint" id="vote-hint">Choose one player. Your vote is final once you submit it.</p>
            <div className="candidate-list" aria-describedby="vote-hint">
              {players.map((label) => (
                <label key={label} className={`candidate${candidate === label ? ' candidate-selected' : ''}`}>
                  <PlayerBadge player={label} current={label === player} />
                  <span><strong>Player {label}</strong>{label === player && <span className="muted"> (you)</span>}</span>
                  <input type="radio" name="candidate" value={label} checked={candidate === label}
                    onChange={() => setCandidate(label)} />
                </label>
              ))}
            </div>
          </fieldset>
          <button className="primary" type="submit" disabled={disabled || pending || !candidate}>
            {pending ? 'Submitting…' : 'Submit Vote'}
          </button>
          {seconds === 0 && <p className="phase-closed" role="status">Voting has ended. Waiting for the next phase.</p>}
        </form>
      )}
    </section>
  );
}

export function Results({ result, players, busy, onStartNew }) {
  const maxVotes = result ? Math.max(1, ...Object.values(result.combined_totals)) : 1;
  return (
    <section className="surface results">
      <div className="centered">
        <div className="screen-icon success-icon"><Icon name="check" /></div>
        <h1 tabIndex="-1">Experiment completed</h1>
        <p className="intro">The decision is based on votes from both rounds.</p>
      </div>
      {result ? (
        <>
          <div className="winner">
            <span>Selected Decision Maker</span>
            <strong>Player {result.decision_maker}</strong>
          </div>
          <div className="result-grid">
            <section aria-labelledby="combined-heading">
              <h2 id="combined-heading">Combined vote totals</h2>
              <ul className="vote-totals">
                {players.map((label) => (
                  <li key={label} className={label === result.decision_maker ? 'winning-total' : ''}>
                    <span>Player {label}</span>
                    <span aria-hidden="true" className="bar-track">
                      <span style={{ width: `${100 * result.combined_totals[label] / maxVotes}%` }} />
                    </span>
                    <strong>{result.combined_totals[label]}</strong>
                  </li>
                ))}
              </ul>
            </section>
            <section aria-labelledby="per-round-heading">
              <h2 id="per-round-heading">Per-round results</h2>
              <table aria-labelledby="per-round-heading">
                <thead><tr><th scope="col">Round</th>{players.map((label) => <th scope="col" key={label}>{label}</th>)}</tr></thead>
                <tbody>
                  {result.round_totals.map(({ round, counts }) => (
                    <tr key={round}><th scope="row">Round {round}</th>{players.map((label) => <td key={label}>{counts[label]}</td>)}</tr>
                  ))}
                </tbody>
              </table>
            </section>
          </div>
        </>
      ) : <p className="note" role="status">Vote totals are unavailable for this completed experiment.</p>}
      <button className="primary results-button" onClick={onStartNew} disabled={busy}>
        {busy ? 'Starting…' : 'Start New Experiment'}
      </button>
    </section>
  );
}
