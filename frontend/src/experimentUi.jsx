const iconPaths = {
  people: <><circle cx="9" cy="8" r="3" /><path d="M3 19v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2M16 5a3 3 0 0 1 0 6m4 8v-2a4 4 0 0 0-3-4" /></>,
  chat: <path d="M5 5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H9l-5 3v-4a2 2 0 0 1-1-2V7a2 2 0 0 1 2-2Z" />,
  clock: <><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></>,
  check: <path d="m5 12 4 4L19 6" />,
};

export function Icon({ name }) {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
      {iconPaths[name]}
    </svg>
  );
}

export function PlayerBadge({ player, current = false }) {
  return <span aria-hidden="true" className={`player-badge${current ? ' is-current' : ''}`}>{player}</span>;
}

export function PhaseHeading({ title, round, seconds }) {
  const mins = String(Math.floor(seconds / 60)).padStart(2, '0');
  const secs = String(seconds % 60).padStart(2, '0');
  return (
    <header className="phase-heading">
      <div>
        <p className="eyebrow">Round {round} of 2</p>
        <h1 tabIndex="-1">{title}</h1>
      </div>
      <div className={`countdown${seconds <= 10 ? ' countdown-ending' : ''}`} role="timer" aria-label="Time remaining">
        <Icon name="clock" />
        <span>{mins}:{secs}</span>
      </div>
    </header>
  );
}
