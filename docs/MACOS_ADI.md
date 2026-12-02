# Experimental macOS Anisette backend

`KeyError: 'ptm'` during sign-in can mean that Apple refused the Android
Anisette provider's provisioning request. It occurs before the Apple account
password is authenticated. The optional `macos` backend emulates Apple's macOS
CoreADI daemon instead. It is experimental; Apple can still refuse a request.

The Android provider remains the default. The macOS emulator is installed only
when the `macos-adi` extra is selected. This adapter retains the project's pinned
FindMy fork, including iCloud Keychain item export. It does not replace it with a
PR branch or patch FindMy globally.

## Windows and Docker Desktop

Use Docker Desktop in Linux container mode. From the root of your local clone:

1. Obtain the supported **x86_64 executable** and save it as
   `data/anisette/CoreADI.x86_64`. This is a Mach-O executable to be emulated,
   not a Windows program or the Android `ani_libs.bin` bundle. The adapter does
   not download it automatically or include it in the image.

   The [Anisette PR discussion](https://github.com/malmeloo/Anisette.py/pull/6)
   links [this third-party download](https://sharebin.eu/files/CoreADI.x86_64).
   The same discussion identifies Apple's macOS 26.7.1 (25G241) installer as a
   source for extracting the supported executable. Verify the file rather than
   relying on its name: a download page saved as `CoreADI.x86_64` will be rejected.

2. Verify its SHA-256 in PowerShell:

   ```powershell
   Get-FileHash .\data\anisette\CoreADI.x86_64 -Algorithm SHA256
   ```

   It must match:

   ```text
   4b6b320f08edcf5d65ed1141399b76a8d9323fee2045c577c5d2f30f35a5dae1
   ```

3. Keep your existing `SECRET_KEY` and `ADMIN_PASSWORD` in `.env`, and set:

   ```dotenv
   INSTALL_MACOS_ADI=true
   ANISETTE_BACKEND=macos
   ANISETTE_URL=
   ```

   The local-build `compose.yaml` passes `INSTALL_MACOS_ADI` as a build argument,
   and passes `ANISETTE_BACKEND` to the running app. The existing `./data:/data`
   mount exposes the binary at `/data/anisette/CoreADI.x86_64`. `.env` variables
   alone do not enable a backend unless Compose passes them through.

4. Rebuild and recreate the container:

   ```powershell
   docker compose up -d --build
   docker compose logs -f
   ```

5. Start Apple sign-in again in the dashboard. Existing account sessions from
   another backend require reauthentication. You do not need to delete the
   database, lose location history, reset `SECRET_KEY`, or remove `data/`.

To switch back, set `ANISETTE_BACKEND=android` and `INSTALL_MACOS_ADI=false`,
rebuild, and sign in again. Remote Anisette remains available with the default
backend and `ANISETTE_URL`; a remote URL and `macos` cannot be enabled together.

## Other source deployments

Install with `uv sync --extra macos-adi`. Set `ANISETTE_BACKEND=macos` and,
optionally, `MACOS_ADI_BINARY` to the executable's path **inside the container**.
The default path is `$DATA_DIR/anisette/CoreADI.x86_64`.

When using another Compose file, add the following to the existing app service:

```yaml
build:
  context: .
  args:
    INSTALL_MACOS_ADI: "true"
environment:
  # Retain your existing SECRET_KEY / ADMIN_PASSWORD entries here too.
  ANISETTE_BACKEND: macos
  MACOS_ADI_BINARY: /data/anisette/CoreADI.x86_64
```

## Stored state and compatibility

The macOS provider has its own versioned `aniMacOS` state. Its host UUID, emulated
filesystem, routing information, device UUID, local user UUID and serial survive
restart in the existing encrypted installation and session records. Android and
remote provisioning blobs are never interpreted as macOS data. An explicit
backend switch creates fresh provisioning while retaining the installation's
UUIDs and serial. Apple may still show a new device because the OS identity changes.

The adapter checks provisioning status and missing fields before using `ptm` or
`tk`. Errors contain numeric status codes, not response bodies or account secrets.
Emulator operations run off the event loop and are serialized per provider.
Binary hash verification happens before emulator initialization or network calls.

## Sources and licenses

- [FindMy.py PR #279](https://github.com/malmeloo/FindMy.py/pull/279), reviewed at
  `f2d24c86c3357f93cc19dd605fa9dc34d6d1b1c6`: consistent macOS headers and
  interpreting an SRP-complete `hsc=409` without `au` as a trusted-device challenge.
  The existing FindMy pin already disables GSA connection reuse and composes
  MobileMe headers from the provider's device identity.
- [Anisette.py PR #6](https://github.com/malmeloo/Anisette.py/pull/6), reviewed at
  `627c9c663062bd872182b653113759c9d66b7e13`: CoreADI provisioning, signed DS ID
  `-2`, routing information, persistent host identity and emulated filesystem.
- The optional [macOS ADI emulator](https://github.com/sacca97/os-findmy-e/tree/d4d2a832baf47d1cf43d989879950ac2aec45f47/macOS-ADI-emulator)
  is pinned to `d4d2a832baf47d1cf43d989879950ac2aec45f47`. Its package declares
  GPL-2.0-only; account for this license when redistributing images with the
  optional emulator installed. Apple's executable is separately supplied.

Tests simulate Apple's provisioning and GSA responses. They do not log in to
Apple, export a real Keychain, or establish that a specific account will work.

If sign-in succeeds but the device PIN step yields no usable Keychain keys,
see [Keychain recovery troubleshooting](KEYCHAIN_RECOVERY.md). That is a separate
recovery issue; changing the Anisette provider again does not address it.
