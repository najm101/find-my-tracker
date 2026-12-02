# PIN accepted, but no Find My Keychain keys recovered

Apple sign-in and device recovery are separate from recovering the keys that decrypt
Find My items. The pinned FindMy dependency can unlock a device's recovery record
successfully and still return an empty list of usable Keychain keys. Previously the
app continued to item decryption, producing the misleading error:

```text
No keychain keys are held, so nothing can be decrypted. Call unlock() ...
```

The app now checks the recovery result before moving to the items step. An empty
result keeps you at device selection and does not count as an incorrect PIN attempt.

## The missing signing-key issue

If the log also says `Peer ... carries no signing key` and both `Manatee` and
`ProtectedCloudStorage` have no recovered keys, it resembles
[OpenTagViewer issue #245](https://github.com/wanderdev0/OpenTagViewer/issues/245).
The pinned dependency omits a peer when it cannot read that peer's signing key.
It then refuses shares from that sender when the directory contains other peers.
This can prevent decryption even after a correct device PIN.

The warning alone does not prove that this is the only cause. Shares addressed to
another device, invalid ciphertexts or an account with no usable shares can also
leave recovery empty. Trying another device already listed in the wizard may help.

## Optional compatibility workaround

To enable the workaround in your existing Windows/local Docker setup, add to `.env`:

```dotenv
KEYCHAIN_ALLOW_UNVERIFIED_SENDERS=true
```

Keep the macOS Anisette settings that already let you sign in, then run:

```powershell
docker compose up -d --build
```

Start Apple sign-in again and repeat device selection and the PIN step. Do not
delete the database or change `SECRET_KEY`. You do not need to reset the Apple
account, disable Advanced Data Protection, change a device PIN, or join a new
Keychain trust circle to use this workaround.

**Trust tradeoff:** this is off by default because it accepts shares whose sender
identity cannot be verified. Recipient matching and ciphertext authentication with
the recovered private key still run, but those checks do **not** establish who sent
the share. This is a temporary compatibility option, not a fully verified parser
for the newer peer format. Set the option back to `false` to disable it for future
recoveries; keys already imported remain stored by the app as before.

Only the two Find My-related views are considered. If a sender is known but its
signature is invalid, the compatibility path rejects that share. Unknown senders
remain marked unverified by the dependency; their identities are not fabricated
or inserted into the trust directory. Signature-verification functions are not
patched globally. Other sessions continue using their configured policy.

The workaround remains read-only against Keychain: it does not enroll peers,
create escrow records, or change account trust. It uses the PIN only for the
existing recovery exchange. The warning in application logs reports counts only,
never the PIN, private keys or raw Keychain responses.
