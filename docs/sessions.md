# Context sessions

Sessions are optional. Start with a working manual reader and a [verified backup](operations.md). This guide uses the operator's `mra` shell function and the [review and apply procedure](install.md).

## Access and boundaries

Each eligible context gets an isolated namespace with three retained claims. Work uses 2 GiB and each provider history requests 1 GiB, even if a history remains unused. Budget additional capacity for the manager, logins, Git, files and temporary storage. The provisioner watches for newly enrolled contexts. The manager launches at most one terminal Pod per context and binds its lease to one provider. Disabling a provider preserves its history.

The Pod runs the provider CLI in a Linux user namespace with `hostUsers: false`. It has no cluster service account token, host directory, container socket or Kubernetes API access. Admission checks bind the image, namespace, mounts and other Pod settings. The coordinator limits the available tools to the selected context. A session can read its authorized messages and tasks and request actions such as drafting a reply. Only the owner can approve submission through the reader. A Git approval does not approve an export or a send.

**A session has public internet access.** It can run commands and transmit data from its work directory or tools. Provider access tokens used for the session are sensitive even when the long-lived renewal credentials live in the separate login service. Stop the session and follow the provider's revocation procedure after suspected disclosure. The host, cluster administrators and session control services are trusted. Rehearse isolation with disposable content before admitting personal data.

## Enroll one or both providers

1. Build or obtain the matching `control` and provider images, including the corresponding `owner-` images. Check the real account's subscription limits and extra spending settings. Use a dedicated test login first. The session subscription is independent of the [background API](models.md).
2. Run the node isolation probe again if its receipt is stale. Choose **one** configuration. Each call sets the entire provider list. Start small and keep launches on hold.

```sh
mra sessions configure --provider codex --capacity 2
# Alternative with Vibe only
mra sessions configure --provider vibe --capacity 2
# Alternative with both
mra sessions configure --provider codex --provider vibe --capacity 2
```

3. Review and apply. The hold allows provisioning and blocks new terminal launches. Run `mra sessions status` and check eligible and ready counts. The first run may need time to provision each namespace. Verify `mra provider status codex` or `mra provider status vibe`. For a strict context only Vibe is eligible. If no provider matches, that context has no session. Use `mra restrict NAME` to [restrict a context](models.md) before granting it access.
4. Sign in on a private interactive operator terminal. Do not copy URLs, device codes, identities or tokens into chat, screenshots or shell history. Use the provider's genuine login page. For each enabled provider, run `login` and then use **a fresh operator terminal** for `approve`. Inspect the printed identity and approve only the expected account. Substitute `vibe` for `codex` where appropriate.

```sh
mra provider login codex
# In a fresh private operator terminal with the same site
mra provider approve codex
mra provider status codex
```

5. Restart the login services before admitting new sessions. One supported path is to schedule a short interruption, save reader work and let pending external actions finish, then use `mra pause --drain` followed by `mra resume`. This restarts the entire installation. Check the provider status again. `mra provider allowance codex` contacts the provider for account information. `mra provider verify-renewal codex` exercises actual refresh while idle. Use them only when authorized.
6. Verify all configured owners and workspace receipts. Release launches and review and apply once more.

```sh
mra sessions status
mra sessions release
```

Do not release if an owner is unconfirmed or the cluster checks failed. For an account change, first stop affected sessions in the reader, set `mra sessions hold` and apply. Use `mra provider disable codex` to stop issuance or `mra provider logout codex` to remove the local login. Check revocation with the provider. Repeat login and approval for a new identity. A renewal with an unknown outcome needs explicit investigation. Never duplicate a provider's writable login volume or copy one user's refresh file into another installation.

## Use the session

Open `:config` → **Contexts** → **Add New Context**. Enter a short lowercase name, select its new entry and edit the description locally. With enrollment enabled the provisioner handles eligible contexts without a cluster edit. Check `mra sessions status` and the reader's context controls if it is still preparing.

| Keys | Action |
| --- | --- |
| `Alt-h` / `Alt-l` | Start or focus the session / return to the reader |
| `Ctrl-w z` | Toggle the split layout |
| `Ctrl-w U` | Choose a local file, confirm the destination context and upload it |
| `Ctrl-w S` | Open the trusted session controls. Inspect provider availability, slots and review requests. |
| `j`, `k`, `Enter`, `Esc` | Select, open details and return in the controls |
| `A` / `X` | Approve or reject a pending review after checking the exact request |
| `g` / `s` | Inspect occupied slots / stop the selected session after confirmation |

The control panel shows available provider, open, take-over and repair keys depending on state. A takeover replaces a terminal connection. A provider switch stops the old session and opens the other provider with the same work volume and its own history. Stopping loses unsent input, running commands and temporary files. Save first. Review requests tied to an expired lease must be requested again.

A detached terminal can continue working. At capacity, a request can reclaim a detached session after **30 continuous minutes of confirmed model inactivity**. Connected sessions and unknown model activity are protected. A background shell command by itself does not keep a detached, model-idle session alive. There is no fixed eight-hour limit. If no session is eligible, reconnect or explicitly stop one.

### Files and exports

Use the [desktop transfer guide](desktop.md) to check local paths and acknowledgements. Ask the session to import a selected original upload when a decoder needs its raw bytes. An export is a reviewable snapshot. Inspect the name, size, destination, preview and limits. Confirm the local receipt separately. A queued file can still be waiting for a connected desktop. The mirror is for published artifacts and requested transfers. It does not expose an entire laptop or automatically copy all of `/work`.

## Optional private Git repositories

A workspace works without a forge. To add Git, use a dedicated **private Gitea organization**, a non-admin setup identity and a verified SSH host key. Keep the token restricted to an account with no unrelated projects. The setup service provisions a private repository and write-enabled SSH deploy key per assigned workspace. Each retained writer slot has its own key and 2 GiB store. The session does not get the setup token or the writer's private key. The only SSH traffic in this workflow is from the operator's host-key check and Git sync to the forge.

1. As the Gitea operator, make the organization private. Permit the setup account to create repositories and manage their deploy keys. The rehearsal used `read:user`, `write:organization` and `write:repository` on a dedicated account. Review the [Gitea API](https://docs.gitea.com/development/api-usage/) for the version in use. Verify the exact account login, organization name and numeric ID.
2. Obtain the server's Ed25519 host public key from a trusted independent source. Save the **public** key in OpenSSH `ssh-ed25519 …` format. Put the setup token in one operator-owned mode 0600 file. Keep the HTTPS CA separate. Use the forge's actual private IPv4 address and SSH port. The HTTPS origin uses port 443.
3. Choose slots for existing and anticipated contexts. The operator checks the organization, account, TLS and presented host key. This example starts with reviewed pushes.

```sh
mra git configure --origin https://forge.test --address 192.168.10.40 \
  --account provision --organization workspaces --organization-id 23 \
  --ssh-port 22 --ssh-host-key-file /secure/forge-ed25519.pub \
  --token-file /secure/forge-token --ca /secure/forge-ca.pem --writers 4
```

4. Review and apply, then run `mra git status`. Check each repository's privacy and deploy key. If slots run out, contexts continue to work and wait for an assignment. Run `configure` with more slots and the same destination. Assigned slots and histories are retained. The operator refuses to shrink the inventory or change the organization in place.
5. Create one harmless text file and inspect the proposed Git diff in `Ctrl-w S`. Verify the resulting commit and private destination independently after approval. Keep the remote branch dedicated to this writer. On a changed remote tip, lost receipt or denied push, check both histories. Avoid force-pushing over remote work.

The [checkpoint filter](../context-services/mra_sessions/checkpoints.py) admits selected UTF-8 documents, source files, instructions and data files. Limits include 256 KiB per file and 4 MiB per snapshot. Hidden paths and locations such as `private`, `uploads`, `attachments` and `secrets` are excluded. Content checks cannot find every secret. Deletion in a later commit does not erase the earlier version. Keep sensitive input outside eligible files. Git is not a full application backup.

**Automatic pushes** apply to every assigned context, including future assignments and prior eligible work. Preview the actual inclusion rules, then explicitly enable only after reviewing the impact.

```sh
mra git automatic
read -r -p 'Reviewed automatic push confirmation > ' TOKEN
mra git automatic --accept "$TOKEN"
```

Review and apply. To return to per-push approvals, use `mra git review` and apply. To stop setup and synchronization, use `mra git pause` and apply. For a replacement account token, run `configure` again with a fresh token. For a writer key, follow [key rotation](operations.md). Old backups and the external forge need separate protection.
