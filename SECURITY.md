# Reporting a security issue

Report suspected vulnerabilities privately. This experimental project has no published security address yet. If you already have a verified private channel to the maintainer, use it. Otherwise, ask the maintainer for a private reporting channel without describing the issue. Keep technical details out of public issues, commit messages and chat logs.

Include a version, placement, enabled components, the observed behavior and the smallest reproduction you can make with synthetic data. Report whether a credential, personal information or a message may have crossed a boundary. Omit real messages, identifying addresses, attachment names, browser links, tokens, cookies, device codes, private keys, manifests, diagnostic archives and database dumps. Establish a secure transfer method before sharing sensitive evidence.

## What this build assumes

- One owner controls an installation. The person with a desktop login can read the owner's mail, review files, administer accounts and authorize sends. This includes every desktop still signed in.
- Trust the node, cluster, operator, desktop, build environment, issuer and release key. Keep the frontend on a private network. Require valid TLS and enforce both host and cluster packet filters. Review the [architecture](docs/architecture.md) and [identity flow](docs/identity.md).
- Treat untrusted messages, attachments, model output and files in each workspace as potential sources of harmful instructions. Confirm a draft's sender, recipients and exact text before approving it. Verify the destination and provenance of a file before opening it.
- A [session](docs/sessions.md) can run programs, use granted tools and access the internet. A process in the session can use credentials available there. Only enable providers that may receive data from that context. A strict model policy depends on the operator's classification of the provider.
- Release tests use disposable credentials and simulated services. Never deploy a test issuer, test signing key, synthetic provider image, private test CA or auto-approval fixture on a real installation. Use a separate machine for untrusted changes.
- Protect retained volumes, site files, workstation profiles, mirrored files, backups and decryption keys. Uninstall leaves retained data and upstream accounts behind.

## If you suspect exposure

1. Stop access through the private route. Pause affected integrations and workload writers. Secure the affected desktop separately.
2. Revoke affected credentials at their issuer, mail server, provider or Git host. Check the [recovery guide](docs/operations.md) for revoking desktop grants, rotating keys, restoring state and reconciling effects.
3. Preserve a minimal protected record of the sequence and times. Check independent mail and service receipts. Never resend a message solely because a receipt is missing.
4. Resume only after the cause and scope are understood and the affected permissions have been tested. Use a fresh release for any correction to signed artifacts.
