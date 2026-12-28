# How mrassistant works

A single owner uses the terminal reader from one or more personal computers. The reader connects to one installation on a Linux node. The same services run in [all three deployments](../README.md#deployment). Local Linux binds the frontend to loopback. A remote installation uses a private network. The desktop user needs neither a shell on the node nor cluster permissions.

```text
Desktop                                  Selected Kubernetes node

Browser  ─── HTTPS ─────┬── either ────► Bundled login and consent + Hydra + PostgreSQL
                        └── or ────────► Independently managed compatible issuer

Reader   ─── HTTPS/WSS ─► private frontend ── mTLS ─► gateway
tmux                                                   ├─ reader ──► state + PostgreSQL
local editor                                           ├─ files  ──► file service
file transfers                                         └─ terminal ► session manager
                                                                         │
                                                          per-context session Pods
```

The frontend serves the two private hostnames for a bundled installation. Only the gateway origin is served there with an external issuer. The gateway checks the signed access token, installation owner and channel. Internal connections from the gateway authenticate both ends. The session manager routes a short-lived terminal ticket to its bound workspace. See [identity](identity.md) and [sessions](sessions.md).

## Where data lives

| Component | Persistent data and access |
| --- | --- |
| [Desktop](desktop.md) | Profile binding, OS credentials, local settings, temporary reader/editor files and mirrored files. The browser handles interactive login. The reader runs on this computer. |
| State | PostgreSQL holds messages, assignments, locally reviewed state, approvals, tasks, draft versions, ledgers, processing records, receipts and workspace identities. The state home has the paired installation marker. |
| Mail | The primary account has a Maildir, sync metadata and an index. State and dedicated workers coordinate retrieval, processing, flag verification and sending. Additional subscriptions have separate credentials. |
| Installer | A protected directory on the operator's machine holds the cluster binding, install journal, release trust, configuration and secrets. Keep its backup and decryption key separately. |
| Login | The bundled issuer has its own persistent database, signing material and a password verifier. An external issuer remains under its administrator's control. |
| Optional sessions | Each context gets its own namespace, persistent work and separate provider history claims. A login service per provider owns its renewal credentials. Session Pods get the selected context's capabilities. |
| Optional Git | A private repository and one deploy key per context. The setup token belongs to repository provisioning. Synchronization has a separate store. Git commits cover only eligible files. |

Storage is single-node. A running Kubernetes controller cannot reconstruct a lost disk. Protect the host, cluster database, operator directory, desktops, local backups and any external repositories. Follow [backup and recovery](operations.md) before adding real data.

## Follow one message

1. Configure an [inbox](accounts.md). Inspect the first complete, indexed pull. Confirm the account, UID boundary and classification cutoff. A sync failure blocks the preview.
2. Deterministic rules handle ignored senders, previously assigned threads and matched outgoing deliveries. In manual mode, otherwise eligible unassigned messages enter `misc`. A configured automatic classifier can assign a different context. A classifier outage holds work for investigation.
3. Review the message in [Triage](reader.md). Staging an action changes the display. Apply commits it. A local decision persists even if IMAP write-back is disabled. Assignments linked to tasks stay in their correspondence. Orders and invoices have ledger views.
4. A task may have an unsent reply. Before submission the owner reviews the current sender, recipients, blind copy if configured, subject and body. A mailbox change, a model request and a submission are different operations with independent receipts.
5. The reader can disconnect. The server continues while the host runs. On a sleeping workstation, polling and sessions pause. Check the last successful scan and pending operations after waking.

## External effects

| Opt-in | What can leave the installation | Control |
| --- | --- | --- |
| [Accounts](accounts.md) | Credentials to the selected host, IMAP requests, optional Seen writes, calendar operations, Slack reads and approved mail | Separate inbox activation, write setting, account selection and per-message send approval |
| [Background processing](models.md) | Selected message data, task details, user instructions or embedding excerpts to configured inference endpoints | Separate setup, activation, policy, usage limits and pause |
| [Sessions](sessions.md) | Prompts, context tool results, work files and terminal output to the chosen provider. Processes can access the public internet. | Optional per-provider enrollment, context checks, launch hold and explicit stop |
| [Private Git](sessions.md) | Eligible files and commit history to the selected forge | Disabled initially, then reviewed pushes unless separately enabled |

An internet-capable session can transmit what it reads, including through arbitrary commands. Context isolation limits direct access to other workspaces. It cannot stop disclosure of data deliberately supplied to that session. Treat uploaded files, mail, generated instructions and external tool results as untrusted. Keep unrelated credentials out of the workspace. Review a proposed export or reply independently of the conversation.

## Source map

- `src/transport` implements desktop authentication, the gateway and channel framing. `src/prototype` contains state, SQL migrations and the reader. These internal names remain stable for schema and protocol compatibility.
- `examples/pilot` and `examples/prototype` include runtime helpers packaged into the client or selected server images. `context-services` contains session control, provider login, provisioning and Git services.
- `inference-broker` and `adapters` provide optional background routes. `deploy` contains the operator, renderer, login service, image recipes and recovery tools.
- `tests` contains disposable fixtures. `release` provides local inventory, build verification and offline signing tools. The normal images use explicit input lists that exclude test harnesses.
