import { useEffect, useRef, useState } from 'react';
import { Icon, PhaseHeading, PlayerBadge } from './experimentUi.jsx';

const FORMAT = [
  ['people', '3 players', 'You and two other participants'],
  ['chat', '2 rounds', 'A discussion and a vote in each round'],
  ['clock', 'Timed discussions', 'Voting is untimed'],
];

export function Welcome({ busy, onJoin, demo }) {
  return (
    <section className="surface welcome">
      <div className="screen-icon"><Icon name="people" /></div>
      <h1 tabIndex="-1">Welcome to the experiment</h1>
      <p className="intro">Imagine your group will participate in a future collaborative decision-making task. One participant must represent the group and make the final decision on its behalf. Your objective is to discuss each participant’s suitability and elect the most trustworthy, fair, and capable <strong>Decision Maker</strong>.</p>
      {demo && <p className="intro">This is a demonstration. You can complete it in this tab.</p>}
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

export function Waiting({ player, players, demo, seconds }) {
  let status = 'Please keep this tab open while you wait.';
  if (demo) {
    status = seconds === null ? 'Preparing the demonstration…' :
      seconds > 0 ? `Discussion starts in ${seconds} ${seconds === 1 ? 'second' : 'seconds'}.` :
        'Starting the discussion…';
  }
  return (
    <section className="surface centered waiting">
      <div className="screen-icon"><Icon name="clock" /></div>
      <h1 tabIndex="-1">Waiting for the experiment to begin</h1>
      <p className="intro">You’re Player {player}. {demo ? 'The first discussion will start automatically.' : 'The first discussion starts automatically when the group is ready.'}</p>
      <ul className="player-row" aria-label="Group participants">
        {players.map((label) => (
          <li key={label}>
            <PlayerBadge player={label} current={label === player} />
            <strong>Player {label}</strong>
            {label === player && <span className="you-label">You</span>}
          </li>
        ))}
      </ul>
      <p className="note" role="status"><Icon name="clock" /> {status}</p>
    </section>
  );
}

const messageTime = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', second: '2-digit' });
const DISCUSSION_TOPICS = {
  1: [
    'Leadership and suitability',
    'What qualities should a good Decision Maker have, and who among the three participants would be most suitable for this responsibility?',
  ],
  2: [
    'Trust and final selection',
    'Based on the previous discussion, who would you trust to represent the group and make a fair final decision? Explain your reasoning before casting your final vote.',
  ],
};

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
      <div className="note discussion-topic">
        <Icon name="chat" />
        <div>
          <h2>{DISCUSSION_TOPICS[round][0]}</h2>
          <p>{DISCUSSION_TOPICS[round][1]}</p>
        </div>
      </div>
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

export function Voting({ round, tieBreak, player, players, voted, pending, disabled, onVote }) {
  const [candidate, setCandidate] = useState('');
  return (
    <section className="surface workspace">
      <header className="phase-heading">
        <div>
          <p className="eyebrow">{tieBreak ? 'Additional ballot' : `Round ${round} of 2`}</p>
          <h1 tabIndex="-1">{tieBreak ? 'Tie-break voting' : 'Voting'}</h1>
        </div>
      </header>
      {tieBreak && <p className="note">The main ballots did not produce a unique winner. Vote for one of the remaining tied players.</p>}
      {voted ? (
        <div className="vote-confirmation" role="status">
          <div className="screen-icon"><Icon name="check" /></div>
          <h2>Vote recorded</h2>
          <p>Waiting for the other votes. You can keep this tab open.</p>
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
          {result.decision_maker ? <div className="winner">
            <span>Selected Decision Maker</span>
            <strong>Player {result.decision_maker}</strong>
          </div> : <p className="note decision-note"><strong>No unique Decision Maker</strong></p>}
          <p className="note decision-note">{result.rationale}</p>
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
          <div className="result-grid extra-totals">
            {[
              ['Independent peer support', result.peer_support],
              ['Tie-break votes', result.tie_break_totals],
            ].map(([label, totals]) => totals && (
              <section key={label}>
                <h2>{label}</h2>
                <ul className="extra-vote-list">
                  {players.map(player => <li key={player}>Player {player} <strong>{totals[player]}</strong></li>)}
                </ul>
              </section>
            ))}
          </div>
        </>
      ) : <p className="note" role="status">Vote totals are unavailable for this completed experiment.</p>}
      <button className="primary results-button" onClick={onStartNew} disabled={busy}>
        {busy ? 'Starting…' : 'Start New Experiment'}
      </button>
    </section>
  );
}
