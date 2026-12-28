# Mail, Slack and calendars

There are two configuration steps. The operator sets up verified endpoints and protected credentials on the server. The owner chooses accounts, senders, subscriptions and context descriptions in the reader with `:config`. The YAML editor runs on the desktop with `EDITOR`. Never put passwords, API keys or tokens in these files.

Examples assume the `mra` helper from [installation](install.md). Enter credentials at the hidden prompts. For automated provisioning use a private regular file owned by the operator with mode 0600 and `--password-file` or the indicated token option. Use a provider's app password where appropriate. Username/password authentication over verified TLS is required for the mail commands. There is no interactive IMAP OAuth flow.

## Connect one primary inbox

Start with a test address. List all owned aliases up front. Replace the illustrative DNS names and account details. Use `--allow-private` only for a trusted private destination. For a private CA, supply `--ca /protected/public-ca.pem` with the authentic chain. An invalid certificate or wrong host name must be fixed before continuing.

```sh
mra mail configure --address me@example.test --alias inbox@example.test \
  --host imap.example.test --port 993 --login me@example.test --new-only
```

Choose **one** import policy.

- `--new-only` keeps the first successful inventory as history. Only later UIDs become new work.
- `--history-from 2026-01-01` starts eligibility at 00:00 UTC on that date, inclusive.

Both policies download the **entire INBOX**, including read messages. Other folders and a separate Sent folder are outside this first pull. Compare the estimate, if the IMAP server advertises size, with free volume and node space. Leave room for attachments, indexes, the database, backups and growth. Automatic expiry is off.

1. The setup command checks the login and uses a read-only selection. Check the identity, count and planned start. No application import has started.
2. [Review and apply](install.md). The mail sync container uses a generated mbsync account, a local Maildir and a matching notmuch configuration. It pulls new messages. It does not propagate local removals or expunge the remote mailbox.
3. Check `mra mail status`. Wait for a complete pull, successful index and account check. Use `mra mail sync` to request the next attempt. An interrupted or empty scan does not automatically approve a mailbox.
4. Run `mra mail preview`. Compare the mailbox, UIDVALIDITY, highest pulled UID, date and counts for history, unread, already seen and deferred sources. Resolve discrepancies before accepting. A later successful preview can have a different identifier.
5. Keep models and Seen writes off. Type the identifier from the reviewed preview.

```sh
read -r -p 'Mailbox preview identifier > ' PREVIEW
mra mail commit --accept "$PREVIEW"
mra plan
```

Review and apply the new plan. Check `mra verify`, `mra mail status` and `:sync` in the reader. The committed identity and boundary survive restarts. Messages arriving beyond the boundary join normal intake. The periodic pull loop waits about 90 seconds between checks. Large mailboxes, server limits and a failed poll can extend this.

Manual filing puts eligible unassigned messages in `misc`. A deterministic sender rule or known thread can take precedence. Existing task replies go to correspondence. An [automatic model route](models.md) requires its own setup. Verify [one decision](reader.md) before enabling further effects.

The primary address and aliases identify your account to the local mail index. They do not automatically hide messages from those addresses. A copy skips Triage as sent only when its Message-ID and From address match a confirmed mrassistant submission. It stays searchable and the remote read flag is unchanged. This keeps notes sent to yourself from other apps visible.

### Read flags

By default decisions are local and survive another pull of the same unread source. This is separate from changing the sender rule or task association. To opt in to remote updates for **future** reviews, first inspect the counts and scope.

```sh
mra mail seen status
mra mail seen future
read -r -p 'Future Seen updates identifier > ' FUTURE
mra mail seen future --accept "$FUTURE"
```

Review and apply. `mra mail seen local` stages a return to local decisions. Resolve pending changes before switching policy again. For a previous decision use `mra mail seen replay --uid 123` with its exact mailbox UID. Only if the proposed revision and value are correct, repeat with `--accept` and the printed identifier. **Replay queues a single write immediately.** It requires an unambiguous original, the applied future policy and no outstanding plan changes. Never mark all copies of a duplicate Message-ID to resolve a warning.

### Reconnect and repair

- For credential or endpoint IP changes, `mra mail reconnect` verifies the original account and UIDVALIDITY again. Supply any required `--allow-private` or updated trusted CA. Review and apply. The credentials remain on the server.
- `mra mail reindex` requests a scan of the existing local archive without replacing the committed boundary. The primary importer can defer unsupported, malformed or unmapped sources. Check `:sync` and [diagnostics](troubleshooting.md).
- On a UIDVALIDITY change, stop writes and preserve the operator directory, database, hidden mbsync metadata and Maildir as a unit. Check for server migration or accidental account changes with the provider. Restore connectivity to the original mailbox if possible. UIDs from a different validity epoch cannot identify earlier messages. A permanently replaced mailbox requires a separate installation and explicit reconciliation of original messages, review records and pending effects. This release has no automatic UID remapping. Never delete sync metadata and reimport into the same active database.

## Optional outbound mail

Configure each sending address explicitly. Verification establishes TLS and tests login without submitting mail. Choose implicit TLS on 465 or add `--starttls --port 587` for a server requiring STARTTLS.

```sh
mra smtp configure --address me@example.test --login me@example.test \
  --host smtp.example.test --port 465
mra smtp list
```

Review and apply. Only the sender mounts SMTP credentials. In **Mail Accounts** an address-only entry can supply `always_bcc`. No sender is initially the default. For replies a single exact owned address in To or Cc takes priority. A configured context default can be used next. Otherwise the owner chooses the account in Outbox. New drafts require a choice unless a default has been set.

```yaml
accounts:
  primary:
    address: me@example.test
    always_bcc: archive@example.test
default_senders: {}
```

Remove `always_bcc` to turn it off. A context default would be `default_senders: {work: me@example.test}`. Review **each** draft after edits. The approved blind copy is included in the SMTP envelope and omitted from the delivered headers. A definite refusal, an unknown final receipt and a confirmed delivery require different handling. See [delivery recovery](troubleshooting.md).

Use `mra smtp remove me@example.test` for one sender or `mra smtp disable` for all, then review and apply. Revoke compromised credentials at the provider too.

## Optional additional sources

If [background task updates](models.md#task-instructions) are enabled, saving task instructions can share excerpts of linked mail from additional inboxes and Slack threads with the model. The connectors remain read-only.

Use separate protected credentials. The credential reference is an opaque local name. Match the configured endpoint exactly. Entries under `contexts` refer to the short name in the corresponding YAML editor. Create `work` in Contexts first or substitute an existing context.

```sh
mra account imap mail-office --address alex@example.test --login alex@example.test \
  --host imap.example.test --port 993
mra account caldav calendar-team --login alex \
  --collection https://calendar.example.test/alex/team/
mra account list
```

Review and apply. Merge this example into **Mail Accounts**, preserving any existing address-only entries. Only additional inboxes belong in its context lists.

```yaml
accounts:
  office:
    address: alex@example.test
    imap_host: imap.example.test
    imap_port: 993
    credential_ref: mail-office
contexts:
  work: [office]
```

For **Calendars**, provide the full CalDAV collection URL. Check read permission with an account scoped to the intended calendar. Confirm a known appointment after refresh.

```yaml
calendars:
  team:
    username: alex
    collection_url: https://calendar.example.test/alex/team/
    credential_ref: calendar-team
contexts:
  work: [team]
```

Additional inboxes and calendars are read-only sources. The primary mailbox write policy does not enable writes to these accounts. To stop using a source remove its subscriptions in the reader, stage `mra account remove mail-office` or the appropriate reference, then review and apply. A removal stops future access. Previously imported records and backups remain.

## Optional Slack

Use a Slack app approved for the workspace with read-only **user** authorization. The current connector expects a user token beginning `xoxp-`. It does not use a bot or app-level token. Limit access to the intended conversation types. For a full directory use `users:read` and the applicable `channels:read`, `groups:read`, `im:read` and `mpim:read` scopes. Add the corresponding `:history` scopes for message and thread access. See Slack's [directory](https://docs.slack.dev/reference/methods/users.list/), [conversation list](https://docs.slack.dev/reference/methods/conversations.list/), [history](https://docs.slack.dev/reference/methods/conversations.history/) and [replies](https://docs.slack.dev/reference/methods/conversations.replies/) references.

1. Install the Slack app in the intended workspace and authorize the user. Protect the resulting token on the operator host.
2. Run `mra account slack` and use the hidden prompt or `--token-file`. The installer checks `auth.test`. Review and apply.
3. In **Slack Channels** select the conversation IDs. The directory can include display names. Grant access only to the intended contexts.

```yaml
contexts:
  work: [C01234567, D01234567]
```

The connector polls selected channels and DMs, including ordinary messages and thread replies. It can read directory metadata to display choices. Rate limits can delay history. It sends no Slack posts. To disconnect, clear subscriptions, remove `slack-token` with `mra account remove slack-token`, review and apply, then revoke the token. A channel selection limits intake, while the granted OAuth scopes determine what the credential itself can read.

## Optional upstream Fetchmail observer

The core path uses IMAPS directly. Enable this only when a separate Fetchmail service delivers to that inbox. Provide its own bound log-only PVC in `mrassistant-state` with label `mrassistant.io/log-source=fetchmail`. Ensure the named non-root UID and GID can read the file. The observer mounts that volume read-only and records its UID. A different PVC requires new verification. Keep provider credentials and mail bodies out of the log.

```sh
mra fetchmail configure --claim fetchmail-log --file fetchmail.log \
  --host imap.example.test --interval 300 --uid 1000
```

Repeat `--host` for each expected server. Review and apply with the optional fetchmail image. Confirm the footer and `:sync` show successful polls and an alert on a late or failed poll. Use `mra fetchmail disable` and apply to detach the observer. Manage the original log and its retention separately.
