import asyncio
from dataclasses import dataclass, field

from .config import Player
from .models import PublicSession


@dataclass(eq=False)
class ParticipantConnection:
    session_id: str
    player: Player
    updates: asyncio.Queue[PublicSession | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=1)
    )

    def offer(self, snapshot: PublicSession | None) -> None:
        # Every event is a complete snapshot. A slow client only needs the newest one.
        if self.updates.full():
            self.updates.get_nowait()
        self.updates.put_nowait(snapshot)


class ConnectionManager:
    """Called under the session lock. Socket I/O happens in the WebSocket handler."""

    def __init__(self) -> None:
        self._connections: dict[tuple[str, Player], ParticipantConnection] = {}

    def register(self, player: Player, snapshot: PublicSession) -> ParticipantConnection:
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

    def broadcast(self, snapshot: PublicSession) -> None:
        for connection in self._connections.values():
            if connection.session_id == snapshot.session_id:
                connection.offer(snapshot)
