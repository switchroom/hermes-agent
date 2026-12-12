"""The viewer refresh a committed claim publishes (``publish_pending_off_loop``).

Split out of ``session_authority`` so the facade stays under its file cap; ``self`` is the authority.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import asdict, dataclass

from gateway.session_contract import CANONICAL_GATEWAY_PROTOCOL, SubscriptionSnapshot
from persistence.core.errors import STORE_FAILURES, CorruptStoreError, StoreReplaced

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PendingProjection:
    version: int
    execution: tuple
    settling: dict
    steering: tuple[str, ...]
    launch_source: str | None


@dataclass
class ClaimRefresh:
    published: bool = False
    attachment: tuple[PendingProjection, SubscriptionSnapshot] | None = None


def session_info_payload(self, ref, handle, pending):
    # Turns bump runtime_revision without session.updated. Prepared mutations need this CAS revision.
    return {
        'stored_session_id': ref.session_id, 'pending': [asdict(row) for row in pending], 'authority_epoch': self.epoch,
        'desktop_protocol': CANONICAL_GATEWAY_PROTOCOL,
        'running': handle.execution_state == 'running',
        'execution_generation': handle.execution_generation,
        'revision': handle.revision,
    }


async def publish_pending_off_loop(self, ref, live, generation):
    """Read without the stream lock: loop-side attaches and publishers also take that lock."""
    from gateway.session_runtime_workers import read_claim_projection

    stream = live.event_stream
    with stream.lock:
        if (self.retiring or self.sessions.get(ref.session_id) is not live
                or stream.execution.get('execution_generation') != generation):
            return
        execution = stream.execution
        refresh = live.claim_refresh = ClaimRefresh()

    def current_refresh():
        return (not self.retiring and self.sessions.get(ref.session_id) is live
                and live.event_stream is stream and stream.execution is execution and not refresh.published)

    try:
        # One retry for a concurrent queue change. A stale viewer frame never
        # holds up the committed claim indefinitely; the drain later publishes settlement state.
        for _ in range(2):
            async with self._claim_read_lock:
                with stream.lock:
                    if not current_refresh():
                        break
                    view = pending_projection(self, ref, live)
                    live.pending_ticket += 1
                    ticket = live.pending_ticket
                payload = await read_claim_projection(lambda r, v: read_session_info(self, r, v), ref, view)
            with stream.lock:
                if not current_refresh() or live.pending_published > ticket:
                    break  # a read that started later already published newer state
                current = pending_projection(self, ref, live)
                if view != current:
                    if refresh.attachment is None or refresh.attachment[0] != current:
                        continue
                    snapshot = refresh.attachment[1]
                    payload = session_info_payload(self, ref, snapshot.handle, snapshot.pending)
                payload['revision'] = max(payload['revision'], stream.viewer_revision)
                live.pending_published = ticket
                stream.publish(ref.session_id, payload, event_type='session.info')
                break
    except (CorruptStoreError, StoreReplaced):
        raise  # the authority's storage is fenced even though the refresh itself is optional
    except (OSError, sqlite3.OperationalError, *STORE_FAILURES) as exc:
        # The durable claim and its start frame already landed. Retrying the claim here would
        # leave its started row blocking the FIFO. Settlement will publish the next snapshot.
        _log.warning('Session %s claim viewer refresh failed (%s)', ref.session_id, type(exc).__name__)
    finally:
        live.claim_refresh = None
    from gateway.session_bot_mailbox import wake_bot_receipts
    if not self.retiring and self.sessions.get(ref.session_id) is live:
        wake_bot_receipts(self, ref.session_id)


def mask_settling(rows, settling):
    if not settling:
        return rows
    rows = {row['admission_id']: row for row in rows}
    rows.update(settling)
    return sorted(rows.values(), key=lambda row: row['seq'])


def pending_projection(self, ref, live):
    from gateway.session_queued_controls import steering_admissions
    stream = live.event_stream
    return PendingProjection(stream.pending_version, tuple(stream.execution.items()), dict(live.settling),
                              steering_admissions(self, ref), self.launch_sources.get(ref.session_id))


def read_session_info(self, ref, view):
    from gateway.session_authority import admission_row, authority_persistence
    from persistence.core.errors import AuthorityRefusal
    snapshot = authority_persistence(self).admissions.pending_snapshot(
        session_id=ref.session_id, transfer_ids=view.steering)
    if snapshot is None:
        raise AuthorityRefusal('not_found')
    rows = mask_settling([admission_row(row) for row in snapshot.rows], view.settling)
    handle = self._handle_from_rows(ref, snapshot, rows)
    launch_source = view.launch_source if view.launch_source is not None else snapshot.source
    receipts = (self._pending_receipt(row, launch_source=launch_source) for row in rows)
    return session_info_payload(self, ref, handle, receipts)
