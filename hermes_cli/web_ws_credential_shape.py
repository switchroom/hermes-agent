"""Fork: which credential shapes a gated WebSocket upgrade may present together.

Hermes Mobile dials ``/api/ws`` with its one-use ticket and its sign-in ``?token=`` together,
so a ticket beside a token is a normal upgrade: the ticket alone judges it, and the token is
never consulted, so it can never rescue a ticket that fails. It also offers that ticket twice,
as a ``Sec-WebSocket-Protocol`` entry and as ``?ticket=``; like native Hermes the subprotocol
ticket is then the one consumed and the query copy is ignored. What stays ambiguous, and is
refused before any ticket is consumed: a credential key given twice in the query, and the
server's own ``?internal=`` credential mixed with anything else.
"""

from __future__ import annotations

from typing import Optional

_QUERY_CREDENTIALS = ("internal", "ticket", "token")


def credential_shape_conflict(query_params, protocol_ticket: str) -> Optional[str]:
    """The refusal reason for an ambiguous credential set, else None."""
    items = query_params.multi_items() if hasattr(query_params, "multi_items") else query_params.items()
    keys = [key for key, _ in items if key in _QUERY_CREDENTIALS]
    if len(keys) != len(set(keys)):
        return "multiple credentials: repeated"
    if "internal" in keys and (len(keys) > 1 or protocol_ticket):
        return "multiple credentials: internal"
    return None


def presents_ticket(query_params, protocol_ticket: str) -> bool:
    """True when the upgrade offers a ticket, even an empty ``?ticket=``: then the ticket decides."""
    return bool(protocol_ticket) or "ticket" in query_params
