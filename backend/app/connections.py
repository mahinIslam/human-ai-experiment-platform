import asyncio
from dataclasses import dataclass, field

from .config import Player
from .models import PublicSession, SessionSnapshot


@dataclass(frozen=True)
class ExperimentCreated:
    session: PublicSession


ConnectionUpdate = SessionSnapshot | ExperimentCreated | None


@dataclass(eq=False)
class ParticipantConnection:
    session_id: str
    player: Player
    updates: asyncio.Queue[ConnectionUpdate] = field(
        default_factory=lambda: asyncio.Queue(maxsize=1)
    )

    def offer(self, snapshot: ConnectionUpdate) -> None:
        # Every event is a complete snapshot. A slow client only needs the newest one.
        if self.updates.full():
            self.updates.get_nowait()
        self.updates.put_nowait(snapshot)


class ConnectionManager:
    """Called under the session lock. Socket I/O happens in the WebSocket handler."""

    def __init__(self) -> None:
        self._connections: dict[tuple[str, Player], ParticipantConnection] = {}

    def register(self, player: Player, snapshot: SessionSnapshot) -> ParticipantConnection:
        key = (snapshot.session_id, player)
        previous = self._connections.get(key)
        if previous is not None:
            previous.offer(None)
        connection = ParticipantConnection(*key)
        connection.offer(snapshot)
        self._connections[key] = connection
        return connection

    def unregister(self, connection: ParticipantConnection) -> None:
        key = (connection.session_id, connection.player)
        if self._connections.get(key) is connection:
            del self._connections[key]

    def is_current(self, connection: ParticipantConnection) -> bool:
        return self._connections.get((connection.session_id, connection.player)) is connection

    def has_participants(self, session_id: str) -> bool:
        return any(key[0] == session_id for key in self._connections)

    def broadcast(self, snapshot: SessionSnapshot) -> None:
        for connection in self._connections.values():
            if connection.session_id == snapshot.session_id:
                connection.offer(snapshot)

    def end_session(self, session_id: str, successor: PublicSession) -> None:
        for key in list(self._connections):
            if key[0] == session_id:
                self._connections.pop(key).offer(ExperimentCreated(successor))

    def retire_participant(self, session_id: str, player: Player) -> None:
        connection = self._connections.pop((session_id, player), None)
        if connection is not None:
            connection.offer(None)
