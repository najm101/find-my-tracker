"""Read-only, opt-in recovery workaround for OpenTagViewer issue #245.

Some newer peers are dropped by the pinned FindMy permanent-info parser. Until
their signing keys can be parsed, shares from them cannot have their sender
identity verified. This is a deliberate trust tradeoff, never a silent fallback.
"""

from __future__ import annotations

import logging

from cryptography.hazmat.primitives.asymmetric import ec
from findmy.icloud import AsyncFindMyClient
from findmy.keychain.escrow import EscrowRecord
from findmy.keychain.shares import (
    NEEDED_VIEWS,
    KeyShare,
    fetch_recoverable_shares,
    unwrap_share,
    verify_share_signature,
)

logger = logging.getLogger(__name__)


async def unlock_keychain(
    client: AsyncFindMyClient,
    record: EscrowRecord,
    passcode: str,
    *,
    allow_unverified_senders: bool = False,
) -> list[ec.EllipticCurvePrivateKey]:
    if not allow_unverified_senders:
        return await client.unlock(record, passcode)

    session = client.session
    peer = await session.recover(record, passcode)
    directory = await session.peer_directory()
    entries = await fetch_recoverable_shares(session._cuttlefish, peer.peer_id)
    encryption_key = peer.encryption_key()
    alternates = {"signing": peer.signing_key()}
    shares: list[KeyShare] = []
    unverified = 0
    authenticated = 0
    invalid_signatures = 0
    for entry in entries:
        # This app only needs these views, never the rest of the user's Keychain.
        if entry.view not in NEEDED_VIEWS:
            continue
        sender = directory.get(entry.share.sender)
        if sender is not None and not verify_share_signature(entry.share, sender):
            invalid_signatures += 1
            continue
        missing_sender = sender is None
        if missing_sender:
            unverified += 1
        # None bypasses only the upstream refusal for a missing sender. Receiver
        # matching, ECIES authentication and view-key unwrapping still run.
        share = unwrap_share(
            entry,
            encryption_key,
            None if missing_sender else directory,
            alternates=alternates,
            expected_receiver=peer.peer_id,
        )
        if missing_sender and share.plaintext is not None:
            authenticated += 1
        shares.append(share)

    logger.warning(
        "Keychain compatibility mode: tried %d share(s) without sender verification; "
        "%d authenticated under recovered keys; rejected %d known-sender signature(s).",
        unverified,
        authenticated,
        invalid_signatures,
    )
    keys = await session.pcs_keys(peer, shares=shares)
    client.use_keys(keys)
    return keys
