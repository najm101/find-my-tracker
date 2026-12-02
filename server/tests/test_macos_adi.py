from __future__ import annotations

import base64
import copy
import plistlib
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from findmy import LocalAnisetteProvider, RemoteAnisetteProvider
from findmy.util.http import HttpResponse, HttpSession
from pydantic import SecretStr, ValidationError

from find_my_tracker.core.config import Settings
from find_my_tracker.integrations.apple.gateway import FindMyPyClientFactory, _translate
from find_my_tracker.integrations.apple.macos_adi import (
    BINARY_SHA256,
    MacOSAnisetteProvider,
    MacOSAppleAccount,
    validate_binary,
)
from find_my_tracker.integrations.apple.types import AppleAuthExpired, AppleError, DeviceIdentity


def factory(tmp_path: Path, backend: str = "macos") -> FindMyPyClientFactory:
    result = FindMyPyClientFactory(
        anisette_url=None,
        anisette_libs_path=tmp_path / "android.bin",
        anisette_backend=backend,  # type: ignore[arg-type]
    )
    result.set_identity(DeviceIdentity.generate())
    return result


@pytest.fixture
def provider(tmp_path: Path) -> MacOSAnisetteProvider:
    return factory(tmp_path).new()._account._anisette  # type: ignore[return-value]


def response(data: dict) -> HttpResponse:
    return HttpResponse(200, plistlib.dumps(data))


@pytest.fixture
def emulator(monkeypatch: pytest.MonkeyPatch) -> list:
    calls = []

    class FakeAdid:
        def __init__(self, *, binary, host_uuid):
            self.stubs = SimpleNamespace(files={})
            calls.append(("init", binary, host_uuid, threading.get_ident()))

        def is_machine_provisioned(self, ds_id):
            assert ds_id == -2
            return "/state" in self.stubs.files

        def start_provisioning(self, ds_id, spim):
            calls.append(("start", ds_id, spim, threading.get_ident()))
            return b"client-proof", 42

        def end_provisioning(self, session, ptm, tk):
            calls.append(("finish", session, ptm, tk))
            self.stubs.files["/state"] = bytearray(b"provisioned-state")

        def destroy_provisioning_session(self, session):
            calls.append(("destroy", session))

        def set_idms_routing(self, ds_id, routing):
            calls.append(("routing", ds_id, routing))

        def request_otp(self, ds_id):
            calls.append(("otp", ds_id, threading.get_ident()))
            return b"machine-secret", b"otp-secret"

    module = ModuleType("macos_adi_emulator.adi")
    module.Adid = FakeAdid  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "macos_adi_emulator.adi", module)
    monkeypatch.setattr(
        "find_my_tracker.integrations.apple.macos_adi.validate_binary", lambda _path: None
    )
    return calls


def provisioning_http(finish: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        get=AsyncMock(
            return_value=response(
                {
                    "urls": {
                        "midStartProvisioning": "https://gsa.apple.com/start",
                        "midFinishProvisioning": "https://gsa.apple.com/finish",
                    }
                }
            )
        ),
        post=AsyncMock(
            side_effect=[
                response({"Response": {"spim": base64.b64encode(b"server-proof").decode()}}),
                response(
                    {
                        "Response": finish
                        if finish is not None
                        else {
                            "ptm": base64.b64encode(b"metadata").decode(),
                            "tk": base64.b64encode(b"trust-key").decode(),
                            "X-Apple-I-MD-RINFO": "50660608",
                        }
                    }
                ),
            ]
        ),
        close=AsyncMock(),
    )


async def test_provision_headers_and_restore_without_reprovisioning(provider, emulator):
    provider._http = provisioning_http()
    headers = await provider.get_headers(provider._uid, provider._devid, with_client_info=True)
    assert headers["X-Apple-I-MD"] == base64.b64encode(b"otp-secret").decode()
    assert headers["X-Apple-I-MD-M"] == base64.b64encode(b"machine-secret").decode()
    assert headers["X-Apple-I-MD-LU"] == base64.b64encode(provider._uid.encode()).decode()
    assert headers["X-Mme-Device-Id"] == provider._devid.upper()
    assert headers["X-Apple-I-SRL-NO"] == provider.serial
    assert headers["X-Apple-I-MD-RINFO"] == "50660608"
    sent = provider._http.post.call_args_list[0].kwargs["headers"]
    assert sent["X-Apple-I-MD-LU"] == provider._uid
    assert "Mac OS X;26.0;25A354" in sent["X-MMe-Client-Info"]
    assert "Darwin/25.0.0" in sent["User-Agent"]
    assert not any(c[0] == "start" and c[-1] == threading.get_ident() for c in emulator)
    assert ("finish", 42, b"metadata", b"trust-key") in emulator
    assert ("routing", -2, 50660608) in emulator
    assert ("destroy", 42) in emulator

    state = provider.to_json()
    await provider.close()
    assert provider.to_json() == state
    restored = MacOSAnisetteProvider.from_json(state, binary=provider._binary)
    restored._http = cast(HttpSession, SimpleNamespace(close=AsyncMock()))  # no network allowed
    await restored.get_headers(restored._uid, restored._devid)
    assert restored.to_json() == state
    assert sum(c[0] == "start" for c in emulator) == 1
    assert sum(c[0] == "init" for c in emulator) == 2
    assert emulator[0][2] == next(c[2] for c in emulator[1:] if c[0] == "init")
    await restored.close()


@pytest.mark.parametrize(
    ("finish", "message"),
    [
        ({"Status": {"ec": -22406, "em": "secret-material"}}, "code -22406"),
        ({"Status": {"ec": "secret-material"}}, "code unknown"),
        ({"Status": {"ec": 0}}, "missing ptm"),
    ],
)
async def test_provisioning_failure_is_actionable_and_redacted(provider, emulator, finish, message):
    provider._http = provisioning_http(finish)
    with pytest.raises(AppleError, match=message) as error:
        await provider.get_headers(provider._uid, provider._devid)
    assert "secret-material" not in str(error.value)
    assert not any(c[0] == "finish" for c in emulator)
    assert ("destroy", 42) in emulator
    await provider.close()


async def test_simultaneous_requests_provision_once(provider, emulator):
    import asyncio

    provider._http = provisioning_http()
    await asyncio.gather(
        provider.get_headers(provider._uid, provider._devid),
        provider.get_headers(provider._uid, provider._devid),
    )
    assert sum(c[0] == "start" for c in emulator) == 1
    await provider.close()


def test_missing_or_unexpected_binary_is_rejected(tmp_path):
    path = tmp_path / "CoreADI.x86_64"
    with pytest.raises(AppleError, match="Place CoreADI"):
        validate_binary(path)
    path.write_text("<html>not an ADI binary</html>")
    with pytest.raises(AppleError, match="Unsupported CoreADI SHA-256"):
        validate_binary(path)
    assert len(BINARY_SHA256) == 64


async def test_factory_keeps_backend_state_separate_and_restores_account(tmp_path):
    selected = factory(tmp_path)
    identity = selected._identity
    assert identity is not None
    identity.anisette = {"type": "aniLocal", "prov_data": "old-android-state"}
    client = selected.new()
    assert isinstance(client._account, MacOSAppleAccount)
    session = client.export_session()
    assert session["anisette"]["type"] == "aniMacOS"
    assert session["anisette"]["files"] == {}
    assert session["ids"] == {"uid": identity.uid, "devid": identity.devid}
    restored = selected.restore(session)
    assert restored.export_session() == session
    captured = selected.identity_of(session)
    assert captured is not None
    selected.set_identity(captured)
    again = selected.new()
    assert again.export_session()["anisette"] == session["anisette"]

    default = factory(tmp_path, "android")
    with pytest.raises(AppleAuthExpired, match="backend changed"):
        default.restore(session)
    with pytest.raises(AppleAuthExpired, match="backend changed"):
        selected.restore({"anisette": {"type": "aniLocal"}})
    tampered = copy.deepcopy(session)
    tampered["ids"]["devid"] = "different-device"
    with pytest.raises(AppleAuthExpired, match="could not be restored"):
        selected.restore(tampered)
    for instance in (client, restored, again):
        await instance.close()


async def test_android_default_and_remote_are_unchanged(tmp_path):
    default = factory(tmp_path, "android")
    identity = default._identity
    assert identity is not None
    identity.anisette = {"type": "aniMacOS"}  # switching back must ignore macOS state
    client = default.new()
    assert isinstance(client._account._anisette, LocalAnisetteProvider)
    await client.close()
    remote = FindMyPyClientFactory(
        anisette_url="http://localhost:6969", anisette_libs_path=tmp_path / "android.bin"
    )
    remote.set_identity(DeviceIdentity.generate())
    client = remote.new()
    assert isinstance(client._account._anisette, RemoteAnisetteProvider)
    await client.close()


def test_invalid_saved_state_is_not_silently_reprovisioned(provider):
    for changes in ({"version": 2}, {"host_uuid": "00"}, {"uid": "another-user"}):
        with pytest.raises(ValueError):
            MacOSAnisetteProvider(
                binary=provider._binary,
                uid=provider._uid,
                devid=provider._devid,
                serial=provider.serial,
                state={**provider.to_json(), **changes},
            )


@pytest.mark.parametrize(
    ("operation", "status", "expected"),
    [
        ("complete", {"hsc": 409, "ec": 0}, "trustedDeviceSecondaryAuth"),
        ("complete", {"hsc": 409, "ec": 0, "au": "secondaryAuth"}, "secondaryAuth"),
        ("init", {"hsc": 409, "ec": 0}, None),
        ("complete", {"hsc": 200, "ec": 0}, None),
    ],
)
async def test_gsa_uses_consistent_headers_and_normalizes_2fa(
    provider, operation, status, expected
):
    provider.get_cpd = AsyncMock(return_value={"test": "cpd"})
    account = MacOSAppleAccount(provider, uid=provider._uid, devid=provider._devid)
    http = SimpleNamespace(
        post=AsyncMock(return_value=response({"Response": {"Status": status}})),
        close=AsyncMock(),
    )
    account._http = cast(HttpSession, http)
    result = await account._gsa_request({"o": operation})
    assert result["Status"].get("au") == expected
    kwargs = http.post.call_args.kwargs
    assert kwargs["headers"]["User-Agent"] == provider.akd_user_agent
    assert kwargs["headers"]["X-MMe-Client-Info"] == provider.client_akd
    assert "com.apple.dt.Xcode" not in kwargs["headers"]["X-MMe-Client-Info"]
    assert plistlib.loads(kwargs["data"])["Request"] == {"cpd": {"test": "cpd"}, "o": operation}
    await account.close()


def test_settings_require_explicit_nonconflicting_backend(tmp_path):
    assert Settings(secret_key=SecretStr("x" * 32)).anisette_backend == "android"
    settings = Settings(secret_key=SecretStr("x" * 32), anisette_backend="macos", data_dir=tmp_path)
    assert settings.macos_adi_binary_path == tmp_path / "anisette" / "CoreADI.x86_64"
    with pytest.raises(ValidationError, match="Leave ANISETTE_URL empty"):
        Settings(
            secret_key=SecretStr("x" * 32),
            anisette_backend="macos",
            anisette_url="http://localhost",
        )


def test_legacy_ptm_failure_does_not_blame_credentials():
    error = _translate(KeyError("ptm"))
    assert "provisioning before account authentication" in str(error)
    assert "docs/MACOS_ADI.md" in str(error)
