"""Opt-in CoreADI provider, adapting FindMy.py #279 and Anisette.py #6.

Keeps the existing Keychain-capable FindMy fork and Android provider installed.
Only this provider imports the optional, pinned macOS emulator. Provisioning state
is exported inside the app's encrypted installation/session blobs, never to disk.
See docs/MACOS_ADI.md for sources, binary provenance and setup.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import plistlib
import uuid
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, cast

from findmy import AsyncAppleAccount, util
from findmy.errors import UnhandledProtocolError
from findmy.reports.anisette import BaseAnisetteProvider
from findmy.reports.anisette import DeviceIdentity as ClientIdentity

from find_my_tracker.integrations.apple.types import AppleError

if TYPE_CHECKING:
    # Optional extra: the default installation deliberately omits this module.
    from macos_adi_emulator.adi import Adid  # pyright: ignore[reportMissingImports]

PROVIDER_TYPE = "aniMacOS"
BINARY_SHA256 = "4b6b320f08edcf5d65ed1141399b76a8d9323fee2045c577c5d2f30f35a5dae1"
_MAX_BINARY_SIZE = 32 * 1024 * 1024
_DS_ID = -2
logger = logging.getLogger(__name__)
_CLIENT_IDENTITY = ClientIdentity(
    model="MacBookPro16,2",
    os_name="Mac OS X",
    os_version="26.0",
    os_build="25A354",
    cfnetwork="3860.100.1",
    darwin="25.0.0",
)


def validate_binary(path: Path) -> None:
    """Never download or execute an arbitrary library as a fallback."""
    try:
        if path.stat().st_size > _MAX_BINARY_SIZE:
            raise AppleError("The CoreADI binary exceeds the supported size.")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as e:
        raise AppleError(f"Place CoreADI.x86_64 at {path}. See docs/MACOS_ADI.md.") from e
    if digest != BINARY_SHA256:
        raise AppleError("Unsupported CoreADI SHA-256. See docs/MACOS_ADI.md.")


class MacOSAnisetteProvider(BaseAnisetteProvider):
    """One provisioned emulated Mac, with the installation's existing UUIDs and serial."""

    def __init__(
        self,
        *,
        binary: Path,
        uid: str,
        devid: str,
        serial: str,
        state: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(serial=serial, identity=_CLIENT_IDENTITY)
        self._binary = binary
        self._uid, self._devid = uid, devid
        self._host_uuid = uuid.uuid4().bytes
        self._files: dict[str, bytes] = {}
        self._routing = 17106176
        if state is not None:
            if state.get("type") != PROVIDER_TYPE or state.get("version") != 1:
                raise ValueError("Unsupported macOS Anisette state.")
            if (state["uid"], state["devid"], state["serial"]) != (uid, devid, serial):
                raise ValueError("Saved macOS Anisette state belongs to another device.")
            self._host_uuid = bytes.fromhex(state["host_uuid"])
            if len(self._host_uuid) != 16:
                raise ValueError("Invalid macOS ADI host UUID.")
            self._files = {
                name: base64.b64decode(value, validate=True)
                for name, value in state["files"].items()
            }
            self._routing = int(state["routing"])
            if not 0 <= self._routing < 1 << 64:
                raise ValueError("Invalid macOS ADI routing information.")
        self._adi: Adid | None = None
        self._http = util.http.HttpSession(timeout=30)
        self._headers: dict[str, str] = {}
        self._async_lock = asyncio.Lock()
        self._emulator_lock = RLock()

    def _initialize(self) -> None:
        with self._emulator_lock:
            if self._adi is not None:
                return
            validate_binary(self._binary)
            try:
                from macos_adi_emulator.adi import Adid  # pyright: ignore[reportMissingImports]
            except ImportError as e:
                raise AppleError(
                    "The macOS backend requires the macos-adi extra. "
                    "Rebuild with INSTALL_MACOS_ADI=true."
                ) from e
            adi = Adid(binary=self._binary, host_uuid=self._host_uuid)
            for name, contents in self._files.items():
                adi.stubs.files[name] = bytearray(contents)
            self._adi = adi

    def _call(self, name: str, *args: Any) -> Any:
        with self._emulator_lock:
            self._initialize()
            return getattr(self._adi, name)(*args)

    @property
    def otp(self) -> str:
        return self._headers.get("X-Apple-I-MD", "")

    @property
    def machine(self) -> str:
        return self._headers.get("X-Apple-I-MD-M", "")

    @property
    def router(self) -> str:
        return str(self._routing)

    @property
    def timestamp(self) -> str:
        return datetime.now(UTC).replace(microsecond=0).isoformat()

    async def _request(self, url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {
            "User-Agent": self.akd_user_agent,
            "Content-Type": "application/x-www-form-urlencoded",
            "X-MMe-Client-Info": self.client_akd,
            "X-Mme-Device-Id": self._devid.upper(),
            # Provisioning uses the raw local UUID; account CPD uses its base64 encoding.
            "X-Apple-I-MD-LU": self._uid,
            "X-Apple-I-SRL-NO": self.serial,
            "X-Apple-I-Client-Time": self.timestamp,
            "X-Apple-Client-App-Name": "Setup",
        }
        if body is None:
            response = await self._http.get(url, headers=headers)
        else:
            response = await self._http.post(url, headers=headers, data=plistlib.dumps(body))
        if not response.ok:
            raise AppleError(f"macOS Anisette provisioning returned HTTP {response.status_code}.")
        return response.plist()

    async def _provision(self) -> None:
        lookup = await self._request("https://gsa.apple.com/grandslam/GsService2/lookup")
        urls = lookup["urls"]
        start = await self._request(urls["midStartProvisioning"], {"Header": {}, "Request": {}})
        spim = self._provisioning_data(start, "spim")
        cpim, session = await asyncio.to_thread(self._call, "start_provisioning", _DS_ID, spim)
        try:
            finish = await self._request(
                urls["midFinishProvisioning"],
                {"Header": {}, "Request": {"cpim": base64.b64encode(cpim).decode()}},
            )
            ptm = self._provisioning_data(finish, "ptm")
            tk = self._provisioning_data(finish, "tk")
            await asyncio.to_thread(self._call, "end_provisioning", session, ptm, tk)
        finally:
            try:
                await asyncio.to_thread(self._call, "destroy_provisioning_session", session)
            except Exception as e:
                logger.warning("Closing the ADI provisioning session failed (%s)", type(e).__name__)
        routing = finish["Response"].get("X-Apple-I-MD-RINFO")
        if routing is not None:
            self._routing = int(routing)
            await asyncio.to_thread(self._call, "set_idms_routing", _DS_ID, self._routing)

    @staticmethod
    def _provisioning_data(data: dict[str, Any], key: str) -> bytes:
        response = data.get("Response", {})
        code = response.get("Status", {}).get("ec", 0)
        if code != 0:
            # Never include arbitrary Apple response text or provisioning material.
            safe_code = code if isinstance(code, int) else "unknown"
            raise AppleError(f"Apple rejected macOS Anisette provisioning (code {safe_code}).")
        value = response.get(key)
        if not isinstance(value, str | bytes) or not value:
            raise AppleError(f"Apple's macOS Anisette provisioning response is missing {key}.")
        return base64.b64decode(value, validate=True)

    async def get_headers(
        self,
        user_id: str,
        device_id: str,
        serial: str | None = None,
        with_client_info: bool = False,
    ) -> dict[str, str]:
        async with self._async_lock:
            try:
                if not await asyncio.to_thread(self._call, "is_machine_provisioned", _DS_ID):
                    await self._provision()
                machine, otp = await asyncio.to_thread(self._call, "request_otp", _DS_ID)
                self._headers = {
                    "X-Apple-I-MD": base64.b64encode(otp).decode(),
                    "X-Apple-I-MD-M": base64.b64encode(machine).decode(),
                }
            except AppleError:
                raise
            except Exception as e:
                raise AppleError(f"macOS Anisette failed ({type(e).__name__}).") from e
            return await super().get_headers(user_id, device_id, serial, with_client_info)

    def to_json(self, dst: str | Path | io.TextIOBase | None = None, /) -> dict[str, Any]:
        with self._emulator_lock:
            files = self._files if self._adi is None else self._adi.stubs.files
            return util.files.save_and_return_json(
                {
                    "type": PROVIDER_TYPE,
                    "version": 1,
                    "uid": self._uid,
                    "devid": self._devid,
                    "serial": self.serial,
                    "host_uuid": self._host_uuid.hex(),
                    "routing": self._routing,
                    "files": {
                        name: base64.b64encode(bytes(value)).decode()
                        for name, value in files.items()
                    },
                },
                dst,
            )

    @classmethod
    def from_json(cls, val: Any, /, *, binary: Path | None = None) -> MacOSAnisetteProvider:
        if binary is None:
            raise ValueError("Restoring macOS Anisette requires the CoreADI binary path.")
        state = util.files.read_data_json(val)
        return cls(
            binary=binary,
            uid=state["uid"],
            devid=state["devid"],
            serial=state["serial"],
            state=state,
        )

    async def close(self) -> None:
        async with self._async_lock:
            await self._http.close()
            with self._emulator_lock:
                if self._adi is not None:
                    self._files = {
                        name: bytes(value) for name, value in self._adi.stubs.files.items()
                    }
                self._adi = None


class MacOSAppleAccount(AsyncAppleAccount):
    """PR #279's GSA identity and 409 challenge handling, confined to macOS sessions.

    Our pinned fork already avoids GSA connection reuse and composes the MobileMe
    headers from provider.identity. Keep its SRP verification and Keychain support.
    """

    async def _gsa_request(self, parameters: dict[str, Any]) -> dict[str, Any]:
        provider = cast("MacOSAnisetteProvider", self._anisette)
        response = await self._http.post(
            self._ENDPOINT_GSA,
            headers={
                "Content-Type": "text/x-xml-plist",
                "Accept": "*/*",
                "User-Agent": provider.akd_user_agent,
                "X-MMe-Client-Info": provider.client_akd,
            },
            data=plistlib.dumps(
                {
                    "Header": {"Version": "1.0.1"},
                    "Request": {
                        "cpd": await provider.get_cpd(self._uid, self._devid),
                        **parameters,
                    },
                }
            ),
        )
        if not response.ok:
            raise UnhandledProtocolError(f"Grand Slam returned HTTP {response.status_code}.")
        result = response.plist()["Response"]
        status = result["Status"]
        if parameters.get("o") == "complete" and status.get("hsc") == 409 and not status.get("au"):
            status["au"] = "trustedDeviceSecondaryAuth"
        return result
