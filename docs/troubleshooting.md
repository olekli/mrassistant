# Troubleshooting

Start with the exact installed versions and the selected profile. The desktop user runs these commands locally.

```sh
type -a mrassistant
mrassistant --version
mrassistant auth status
mrassistant app --help
```

The operator starts in the verified matching checkout and uses [the site function](install.md).

```sh
mra status
mra doctor
mra check
mra verify
```

Save the first failed step and a redacted description. Never post raw Pod logs, tokens, browser URLs, decision receipts, private paths or message contents. Review [security reporting](../SECURITY.md) before sharing.

## Installation and access

| Symptom | Next check |
| --- | --- |
| Missing `app` command | Locate all installed binaries. Reinstall the matching client with the normal [Cargo command](desktop.md) and check which path the shell or launcher uses. |
| Wrong release, template or signature | Verify the independently supplied public key, source revision, target architecture and complete unmodified bundle. Check whether a release has been mixed with a previous operator. Use one clean source directory per version. |
| Probe cannot map users, mount storage or isolate traffic | Inspect kernel, runtime, native filesystem, CNI and storage class. Test the API and node listener and inspect IPv6 link-local traffic. Leave the installer blocked until a disposable probe succeeds. |
| Namespace or ownership conflict | Compare cluster UID, installation marker and live object UIDs privately. Check the original operator journal. Never adopt an unknown workload, remove its labels or delete its namespace. |
| `ErrImageNeverPull`, `imagePullPolicy: Never` or missing digest | Check free disk, the selected cluster and the local containerd socket. The node can discard unused images while paused. Run `mra images verify` and `mra images import` with the same bundle. Retry the original operation, such as `mra resume`, then run `mra verify`. |
| Node IP changed | Compare the node's InternalIP, host route, name resolution, configured peers, API endpoint and operator settings. Restore the reserved IP when possible. For replacement use the [fenced recovery procedure](operations.md). |
| Disk pressure | Preserve the current journal and backups. Stop starting new work. Expand storage or free unrelated temporary build data on the correct filesystem. Verify free space for the actual Maildir and restore helpers. Never delete retained volumes or transaction files to make room. |
| TLS error or certificate near expiry | Check time, hostname, full chain and selected CA. Verify independently with the operator. [Rotate the affected trust](operations.md) and reconnect. Do not disable verification. |
| A browser opens but login stalls | Confirm that the browser is on the reader's machine. Check both HTTPS names, the local loopback redirect, PKCE, origin, exact issuer and consent. Close stale tabs and start a fresh login. |
| Issuer is down or returns the wrong account | Check the pinned issuer and owner UUID and [the registration](identity.md). Check keys, audience and scopes. Resolve the outage before retrying. Do not change the expected owner to match a token. |
| Keyring unavailable | Use an unlocked desktop login with Keychain or Secret Service. For a temporary test use `mrassistant app --memory-only https://assistant.test` with your verified origin. |
| Reader works, terminal disconnects | Test WebSocket passthrough and timeouts on the private route, then check `mra sessions status` and `Ctrl-w S`. Do not open a direct route to a session Pod. |
| No launch or expired provider | Check hold, pending enrollment, enabled providers and strict-context policy. Stop stale work deliberately, inspect `mra provider status PROVIDER` and follow the [login steps](sessions.md). |
| Optional kitty launcher closes immediately | Verify that unmodified kitty can open a window in this environment. On macOS try `mrassistant app --install-terminal-launcher` or the CLI directly. |
| A local workstation was asleep | Verify time, free space and K3s readiness. Check the [private firewall](k3s.md), frontend socket, `mra verify` and the next successful inbox check. Reconnect from the reader. A frozen VM may need a console wake or restart. |

## Host names disappear after reboot

On Linux check `getent ahostsv4 assistant.test` and `getent ahostsv4 login.test` on the server and each Linux desktop, substituting your actual names. Expect loopback on a local installation and the private server address on a separate server installation.

Read the header of `/etc/hosts`. Some systems regenerate it on every boot. For example, [cloud-init](https://cloudinit.readthedocs.io/en/latest/reference/modules.html#update-etc-hosts) can manage this file with `manage_etc_hosts`. Use private DNS or back up and update the template named by that system, preserving the existing entries and placeholders. On Ubuntu this may be `/etc/cloud/templates/hosts.debian.tmpl`. Confirm both names again after reboot. The installer leaves host name management to the operator.

## Mail, tasks and effects

| Symptom | Next check |
| --- | --- |
| Triage is empty while Mail has unread rows | Triage excludes messages linked to a task, handled by a specialized ledger or outside the active review set. Check the context, history cutoff, sender rules, account and task correspondence. |
| The scan timestamp is recent but no new messages arrive | Check `:sync` for the latest **successful pull**, skipped or held messages and any upstream Fetchmail status. A local scan can succeed against an old archive. Check TLS, DNS and pinned endpoint addresses. |
| Initial import preview is unavailable | Check successful completion of both pull and indexing, the bound account and UIDVALIDITY. A failed or partial pull is different from an empty INBOX. Wait for a complete run. |
| Skipped messages | A local source could not be mapped or processed reliably. Check the deferred count and inbox identity. Correct the source mapping before `mra mail reindex`. Do not reset the import boundary. |
| IMAP flags await verification | A pending write lacks a unique verified remote match or the server has not confirmed the value. Review `:sync` and `mra mail seen status`. Check duplicate and missing Message-IDs, the exact UID and account. Use only a reviewed single-UID replay when the evidence is unambiguous. |
| Automatic filing stalls | Check `mra models status` for an unavailable route, changed policy revision, budget hold, missing prices or uncertain receipts. Resolve the underlying problem before [reconciling usage](models.md). |
| A task is missing a generated reply | Confirm that a reply instruction was supplied, the drafting route is enabled and there is no blocked receipt. Inspect linked messages and Outbox before requesting another draft. |
| An upload or export is still queued | Keep the interactive reader connected. Inspect the selected context, local binding and file receipt. Check `Ctrl-w S` for pending export approval and the local [transfer paths](desktop.md). A remote request alone cannot establish that the expected computer saved a copy. |
| Git setup is waiting | Check the private organization, TLS and SSH pins, account rights and spare slots with `mra git status`. Confirm the remote tip and receipt independently before repeating any uncertain push. |

## Delivery recovery

1. **Confirmed submission** means the SMTP host accepted the transaction. It does not guarantee delivery to the final inbox. Look at correspondence and the provider's submission history.
2. **Definite refusal** returns the draft for review. Check every envelope recipient, sender entitlement, TLS and provider settings. Correct the draft or account, then review and confirm the exact revised submission.
3. **Delivery uncertain** means a lost connection, interrupted sender or lost receipt might have hidden a successful submission. Preserve the draft. Check the sending account's Sent folder, the provider's submission logs, exact Message-ID, time, recipients and any expected blind copy. The absence of one copy is insufficient proof of failure. Keep the outcome unresolved until there is independent evidence. Do not automatically retry, duplicate the draft or clear the database row.

For interrupted upgrades, key rotation, lost devices and failed restore steps, preserve the original installation directory and use [operations and recovery](operations.md).
