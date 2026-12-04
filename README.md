# Multi-Participant Human–AI Experiment Platform

## Project Overview

Three players discuss who should represent their group as Decision Maker. A waiting room leads into two rounds, each with a discussion and a vote. The results screen shows the combined and per-round vote totals, the outcome, and the reason it was reached. Players can start a fresh experiment while completed runs remain stored.

## Technology Stack

| Layer | Technology |
| --- | --- |
| Frontend | React and Vite |
| Backend | Python and FastAPI, served by Uvicorn |
| Persistence | MongoDB with PyMongo |
| Communication | HTTP for joining and reconnecting, WebSockets for live state, chat, and votes |
| Local infrastructure | Docker Compose and Nginx, which serves the frontend and proxies the API and WebSocket requests |

## Getting Started

Install Git and start Docker Desktop or Docker Engine with Docker Compose v2.

```bash
git clone https://github.com/mahinIslam/human-ai-experiment-platform.git
cd human-ai-experiment-platform
docker compose up --build -d --wait
```

Open [http://localhost:8080](http://localhost:8080). To stop the application, run `docker compose down`. The named MongoDB volume retains experiment history.

## Experiment Configuration

Set `slot_types` in [config.yml](config.yml) using one of these three configurations. The other settings in the file include `discussion_seconds: 60` and `demo_mode: false`.

**3 Humans**

```yaml
slot_types: {A: human, B: human, C: human}
```

**2 Humans + 1 AI Agent**

```yaml
slot_types: {A: human, B: human, C: ai}
```

**1 Human + 2 AI Agents**

```yaml
slot_types: {A: human, B: ai, C: ai}
```

With `demo_mode: false`, participants share one experiment, which starts when every human slot is claimed. For local testing, open one fresh tab per human slot and enter the URL in each tab. With `demo_mode: true`, each visitor joins an independent session. The backend simulates the remaining human slots, runs the configured AI agents, and starts the discussion after a three-second countdown. Simulation roles and the session mode are recorded internally.

After changing the YAML, recreate the backend and frontend.

```bash
docker compose up -d --force-recreate backend frontend
```

Sessions with joined participants retain their original settings. To apply the new configuration to a fresh normal session, finish the current run and click **Start New Experiment**.

## Key Design Decisions and Trade-offs

- **Server-authoritative state.** FastAPI validates actions and advances phases. React renders the current state from WebSocket snapshots and displays countdowns from server deadlines. Discussion is timed. Voting is untimed and advances after one immutable ballot from each player. Self-voting is allowed.
- **Context-aware automated participants.** Rule-based players use recent chat and earlier discussion to vary replies and choose candidates. Distinct perspectives and persisted chat history reduce repetition. This approach requires no external model API.
- **Anonymity and reconnection.** The interface uses neutral Player A, B, and C labels. The browser keeps a participant token in `sessionStorage`, and MongoDB stores its hash. The token restores the same session and player after a refresh. Participant roles and individual ballots stay private.
- **Session isolation.** Each demo visitor gets separate chat, ballots, and results. Normal mode uses a single shared session.
- **Deterministic scoring.** The winner has the highest combined vote total. Ties are narrowed by second-round votes, then by votes from other players across both rounds. If needed, all players vote in a ballot restricted to the remaining candidates. A further tie yields no unique Decision Maker. MongoDB stores the outcome and rationale.
- **Scope trade-offs.** The four-hour assessment brief informed the choice of a single backend worker, in-process scheduling, and token-based access without accounts. This keeps local setup simple. Running multiple backend workers would require shared coordination for timers and WebSocket broadcasts.

## Testing and Limitations

Run the regression suite in a separate Compose project.

```bash
docker compose -p experiment-readme-check run --build --rm -T \
  -v "$PWD/backend/tests:/tests:ro" backend python -m unittest discover -s /tests -v
docker compose -p experiment-readme-check down
```

The Docker production build and **40 regression tests passed**, covering all three experimental conditions in both modes, reconnection, isolation, automated conversation, and result calculation. Two simultaneous browser runs also completed successfully. Automated conversation is limited to cues recognized by the rule set. An unfinished normal experiment can wait for missing ballots until participants return or inactive-session recovery allows a fresh run.

## Public Deployment

The [GitHub Actions workflow](.github/workflows/pages.yml) builds the frontend for GitHub Pages at `/human-ai-experiment-platform/`. Select **GitHub Actions** as the Pages source and set the repository variable `VITE_API_ORIGIN` to the backend’s HTTPS origin.

The [Render blueprint](render.yaml) configures a single FastAPI worker with WebSocket support and loads [config.public.yml](config.public.yml). Set `MONGODB_URI` as a secret using a separate MongoDB Atlas database. Set `ALLOWED_ORIGINS` to the Pages origin, such as `https://mahinislam.github.io`. The frontend uses WSS for an HTTPS backend. The blueprint requires a manual backend deploy. Public availability has not been verified.

## Application Preview
<img width="1536" height="1024" alt="Group Decision Experiment Interface" src="https://github.com/user-attachments/assets/06b372cd-aefc-48f9-a7bf-c39fc4b3ab9c" />


![Screenshots of the welcome screen, waiting room, group discussion, voting, and final results](application-preview.png)
