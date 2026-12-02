from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from findmy import AsyncAppleAccount
from findmy.cloudkit.proto import cuttlefish_pb2 as cf
from findmy.icloud import AsyncFindMyClient
from findmy.keychain.escrow import EscrowRecord
from findmy.keychain.peers import Peer, PeerDirectory
from findmy.keychain.shares import (
    ShareEntry,
    ShareRecord,
    archive_sfies,
    sfies_encrypt,
    share_signed_data,
    unwrap_share,
)
from pydantic import SecretStr

from find_my_tracker.core.config import Settings
from find_my_tracker.core.container import Container
from find_my_tracker.integrations.apple.gateway import FindMyPyClient, FindMyPyClientFactory
from find_my_tracker.integrations.apple.keychain import unlock_keychain
from find_my_tracker.integrations.apple.types import AppleError, DeviceIdentity
from find_my_tracker.main import _default_apple_factory


@pytest.fixture
def recovery() -> SimpleNamespace:
    receiver = ec.generate_private_key(ec.SECP384R1())
    signer = ec.generate_private_key(ec.SECP384R1())
    known = Peer(
        hash="known-sender",
        signing_key=signer.public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo
        ),
        encryption_key=b"",
        machine_id="",
        model_id="",
    )
    peer = SimpleNamespace(
        peer_id="recovered-device", encryption_key=lambda: receiver, signing_key=lambda: signer
    )
    keys = [ec.generate_private_key(ec.SECP384R1())]
    session = SimpleNamespace(
        recover=AsyncMock(return_value=peer),
        peer_directory=AsyncMock(return_value=PeerDirectory(peers={known.hash: known})),
        pcs_keys=AsyncMock(return_value=keys),
        _cuttlefish=object(),
    )
    client = SimpleNamespace(session=session, use_keys=Mock(), unlock=AsyncMock(return_value=keys))
    return SimpleNamespace(
        client=client,
        session=session,
        peer=peer,
        receiver=receiver,
        signer=signer,
        keys=keys,
        record=cast(EscrowRecord, object()),
    )


def entry_for(
    recovery: SimpleNamespace,
    *,
    sender: str = "unreadable-sender",
    receiver: str = "recovered-device",
    view: str = "Manatee",
    encryption_key: ec.EllipticCurvePrivateKey | None = None,
) -> ShareEntry:
    material = cf.TlkKeyMaterial(uuid="tlk-id", zone_name=view, key_class="tlk", key=b"t" * 64)
    target = encryption_key or recovery.receiver
    share = ShareRecord(
        sender=sender,
        receiver=receiver,
        receiver_public_encryption_key=target.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        ),
        wrapped_key=archive_sfies(sfies_encrypt(target.public_key(), material.SerializeToString())),
        signature=b"",
        curve=1,
        epoch=1,
        poisoned=0,
        version=0,
    )
    signature = recovery.signer.sign(share_signed_data(share), ec.ECDSA(hashes.SHA256()))
    return ShareEntry(view=view, share=replace(share, signature=signature), view_keys=[])


async def test_default_uses_upstream_without_compatibility_fetch(recovery, monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr(
        "find_my_tracker.integrations.apple.keychain.fetch_recoverable_shares", fetch
    )
    keys = await unlock_keychain(recovery.client, recovery.record, "private-pin")
    assert keys == recovery.keys
    recovery.client.unlock.assert_awaited_once_with(recovery.record, "private-pin")
    recovery.session.recover.assert_not_awaited()
    fetch.assert_not_awaited()


async def test_unknown_sender_workaround_keeps_crypto_and_unverified_status(
    recovery, monkeypatch, caplog
):
    entries = [entry_for(recovery, view=view) for view in ("Manatee", "ProtectedCloudStorage")]
    directory = await recovery.session.peer_directory()
    # Reproduce the upstream failure with actual encrypted, authenticated shares.
    assert unwrap_share(entries[0], recovery.receiver, directory).plaintext is None
    fetch = AsyncMock(return_value=entries)
    monkeypatch.setattr(
        "find_my_tracker.integrations.apple.keychain.fetch_recoverable_shares", fetch
    )

    keys = await unlock_keychain(
        recovery.client, recovery.record, "private-pin", allow_unverified_senders=True
    )
    assert keys == recovery.keys
    shares = recovery.session.pcs_keys.call_args.kwargs["shares"]
    assert [s.service for s in shares] == ["Manatee", "ProtectedCloudStorage"]
    assert all(s.plaintext is not None and s.view_keys.get("tlk-id") == b"t" * 64 for s in shares)
    assert all(not s.sender_known and not s.sender_verified for s in shares)
    assert "2 authenticated under recovered keys" in caplog.text
    assert "private-pin" not in caplog.text
    assert "unreadable-sender" not in caplog.text
    fetch.assert_awaited_once_with(recovery.session._cuttlefish, "recovered-device")
    recovery.client.use_keys.assert_called_once_with(recovery.keys)
    recovery.client.unlock.assert_not_awaited()


@pytest.mark.parametrize("failure", ["other-receiver", "wrong-private-key", "damaged-ciphertext"])
async def test_workaround_rejects_mismatched_or_unauthenticated_shares(
    recovery, monkeypatch, failure
):
    entry = entry_for(recovery)
    if failure == "other-receiver":
        entry = replace(entry, share=replace(entry.share, receiver="other-device"))
    elif failure == "wrong-private-key":
        entry = entry_for(recovery, encryption_key=ec.generate_private_key(ec.SECP384R1()))
    else:
        entry = replace(entry, share=replace(entry.share, wrapped_key=b"invalid-ciphertext"))
    monkeypatch.setattr(
        "find_my_tracker.integrations.apple.keychain.fetch_recoverable_shares",
        AsyncMock(return_value=[entry]),
    )
    await unlock_keychain(
        recovery.client, recovery.record, "private-pin", allow_unverified_senders=True
    )
    shares = recovery.session.pcs_keys.call_args.kwargs["shares"]
    assert len(shares) == 1
    assert shares[0].plaintext is None and not shares[0].view_keys
    assert shares[0].error


@pytest.mark.parametrize("valid_signature", [True, False])
async def test_known_sender_signature_is_required(recovery, monkeypatch, valid_signature):
    entry = entry_for(recovery, sender="known-sender")
    if not valid_signature:
        entry = replace(entry, share=replace(entry.share, signature=b"bad-signature"))
    monkeypatch.setattr(
        "find_my_tracker.integrations.apple.keychain.fetch_recoverable_shares",
        AsyncMock(return_value=[entry]),
    )
    await unlock_keychain(
        recovery.client, recovery.record, "private-pin", allow_unverified_senders=True
    )
    shares = recovery.session.pcs_keys.call_args.kwargs["shares"]
    if valid_signature:
        assert len(shares) == 1 and shares[0].sender_verified
    else:
        assert shares == []


async def test_unrelated_keychain_views_are_not_unwrapped(recovery, monkeypatch):
    monkeypatch.setattr(
        "find_my_tracker.integrations.apple.keychain.fetch_recoverable_shares",
        AsyncMock(return_value=[entry_for(recovery, view="Passwords")]),
    )
    await unlock_keychain(
        recovery.client, recovery.record, "private-pin", allow_unverified_senders=True
    )
    assert recovery.session.pcs_keys.call_args.kwargs["shares"] == []


async def test_empty_unlock_fails_before_accessories_and_does_not_blame_pin():
    account = cast(AsyncAppleAccount, SimpleNamespace())
    client = FindMyPyClient(account)
    findmy = SimpleNamespace(unlock=AsyncMock(return_value=[]), accessories=AsyncMock())
    client._findmy = cast(AsyncFindMyClient, findmy)
    client._devices["device"] = cast(EscrowRecord, object())
    with pytest.raises(AppleError, match="not a rejected PIN") as error:
        await client.unlock("device", "private-pin")
    assert "docs/KEYCHAIN_RECOVERY.md" in str(error.value)
    findmy.accessories.assert_not_awaited()


async def test_compatibility_setting_reaches_new_and_restored_clients(tmp_path: Path):
    settings = Settings(
        secret_key=SecretStr("x" * 32),
        data_dir=tmp_path,
        keychain_allow_unverified_senders=True,
    )
    factory = _default_apple_factory(settings)
    assert isinstance(factory, FindMyPyClientFactory)
    factory.set_identity(DeviceIdentity.generate())
    first = factory.new()
    restored = factory.restore(first.export_session())
    assert first._allow_unverified_senders and restored._allow_unverified_senders
    assert not Settings(secret_key=SecretStr("x" * 32)).keychain_allow_unverified_senders
    await first.close()
    await restored.close()


def test_recovery_failure_keeps_device_step_and_pin_attempts(
    admin: TestClient, container: Container, monkeypatch: pytest.MonkeyPatch
):
    admin.post("/api/apple/wizard/start", json={"apple_id": "me@example.com", "password": "pw"})
    admin.post("/api/apple/wizard/2fa/request", json={"method_id": 0})
    admin.post("/api/apple/wizard/2fa/submit", json={"code": "123456"})
    wizard = container.wizards._wizard
    assert wizard is not None
    monkeypatch.setattr(
        wizard.client,
        "unlock",
        AsyncMock(side_effect=AppleError("No usable Find My Keychain keys were recovered.")),
    )
    export = Mock()
    monkeypatch.setattr(wizard.client, "export_keychain", export)
    result = admin.post(
        "/api/apple/wizard/unlock", json={"device_id": "dev-iphone", "passcode": "1234"}
    )
    assert result.status_code == 502
    view = admin.get("/api/apple/wizard").json()
    assert view["step"] == "device" and view["passcode_attempts_left"] == 3
    export.assert_not_called()
