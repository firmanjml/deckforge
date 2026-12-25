"""Receives short messages from DeckForge Workbench, to show on the Deck.

Workbench runs its own engine over SSH, so this plugin does not otherwise know
when it changes the game. Its agent (tools/workbench/agent.py) sends each message
as one UTF-8 datagram to the address below. Nothing is sent back.
"""

from __future__ import annotations

import asyncio
import socket
from typing import Callable

# An abstract socket: no file to clean up, and it goes away with the plugin.
# Keep in sync with tools/workbench/agent.py.
ADDRESS = "\0deckforge-workbench-notices"
MAX_LENGTH = 200


class _Receiver(asyncio.DatagramProtocol):
    def __init__(self, on_notice: Callable[[str], None]):
        self._on_notice = on_notice

    def datagram_received(self, data: bytes, addr) -> None:
        text = " ".join(data.decode("utf-8", "replace").split())
        if len(text) > MAX_LENGTH:
            text = text[: MAX_LENGTH - 1] + "…"
        if text:
            self._on_notice(text)


async def listen(on_notice: Callable[[str], None]) -> asyncio.BaseTransport:
    """Call ``on_notice`` for each message until the transport is closed."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        sock.bind(ADDRESS)
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Receiver(on_notice), sock=sock
        )
    except BaseException:
        sock.close()
        raise
    return transport
