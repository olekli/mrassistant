# Operate and recover a private installation

Use a private Bash shell as the installation operator. Start in the verified source checkout matching the active release. Keep its images accessible on the selected node. The following examples use the [installation function](install.md).

```sh
umask 077
SITE=/var/lib/mrassistant-operator
mra() { ./deploy/mractl --dir "$SITE" "$@"; }
mra status
mra doctor
mra verify
```

`status` summarizes the installation. `doctor` adds diagnostic checks. Even when redacted, a report can identify an installation or reveal activity. Review it locally. `verify` checks readiness, the expected schema, routing and the HTTPS contract. Use `:sync` in the reader to inspect details of mail failures. Check host disk usage, clock synchronization, node reachability and login health regularly. Review mail and usage receipts before changing integrations.

Keep a verified copy of the active image bundle outside containerd. Under disk pressure [Kubernetes can collect unused images](https://kubernetes.io/docs/concepts/architecture/garbage-collection/#container-image-lifecycle), including those needed after a pause. These workloads use local images only. For `ErrImageNeverPull`, free space without disturbing retained volumes, then run `mra images verify` and `mra images import` with the same release. Retry the interrupted operation and run `mra verify`. See [troubleshooting](troubleshooting.md).

For [Todoist](todoist.md#pause-and-recover), pause synchronization before recovery and reconcile the restored bindings and operations against any newer receipts. The restore fence disables the mirror. Resume with a new preview only after checking for other writers.

## Pause safely

1. Save editor buffers. Finish active file transfers. Inspect outstanding exports and Git decisions in `Ctrl-w S`. Stop running and detached sessions deliberately. Losing terminal input, temporary files and in-flight work is possible. Wait for sender, Git and inference operations to finish.
2. Run `mra pause` to inspect current activity. A nonzero exit asking for `--drain` is the safe preview. A message about active work needs attention first. Avoid starting new work during maintenance.
3. Run `mra pause --drain`. `stop` has the same behavior. The operator stops writers in dependency order, records a maintenance marker and verifies the stopped state. On interruption inspect status, then resume the same drain. Resolve ambiguous external effects independently.
4. To end ordinary maintenance, run `mra resume` and `mra verify`. Upgrade, removal and offline restore have their own completion steps. Do not start a second copy.

## Make and verify a backup

Generate a native age identity on a separate trusted machine. Keep recovery keys offline and verify access before onboarding. Use this once for a **new** key location.

```sh
umask 077
age-keygen -o /secure/recovery.age
age-keygen -y /secure/recovery.age
```

Supply only the `age1…` public recipient for backup. For verification and recovery provide the corresponding identity in a protected file on the operator host for the duration of the procedure. Protect it separately from every encrypted copy. Also preserve the independently verified application release public key.

Before staging configuration changes, stop the active release as described above. Choose an unused directory outside the site and checkout, with a private parent and space for the data. Use the actual mounted paths and recipient.

```sh
install -d -m700 /secure/snapshots
BACKUP=/secure/snapshots/$(date -u +%Y%m%dT%H%M%SZ)
IDENTITY=/secure/recovery.age
read -r -p 'Verified public age recipient > ' RECIPIENT
mra backup --out "$BACKUP" --recipient "$RECIPIENT"
sha256sum "$SITE/backup.pub"
mra verify-backup --backup "$BACKUP" --identity "$IDENTITY"
```

Save `backup.pub` and the printed fingerprint through a separate trusted channel. This key verifies the backup index. The **release** public key verifies the software and the **age** identity decrypts the backup. These three roles are independent.

Keep the whole completed backup directory, including `index.json`, `index.json.sig` and every encrypted member. Verification authenticates the inventory, checks each encrypted member and tests database restoration with table counts and content fingerprints in isolation. Retry failed backups to a new directory. A partial directory or an unverified export is insufficient. Verify the copy at the recovery destination too.

- Covered data includes the application dump, installation home, Maildir, sync metadata, files, relevant integration settings, identity database when bundled, retained workspace data and histories, Git stores and protected application credentials. Treat the entire archive as sensitive.
- Back up desktop-only files, unsubmitted uploads, local settings, host configuration, kubeconfig, independent identity service, original fetch logs, external repositories and mail provider data separately. Preserve the matching source, image bundle, trust keys, firewall and route instructions. The installer does not back up the cluster itself.
- Maintain several verified generations on separate storage, including an encrypted off-host copy. Define a retention period appropriate for the data. Run a restore drill on isolated storage and compare the receipts. Test the ability to recover without the original disk. A successful backup on the only node is still vulnerable to loss of that node.

For an ordinary backup, resume now. For an upgrade, rotation requiring a stopped service, or removal, leave the writers stopped. The operation must use a verified snapshot made during the current stop.

## Upgrade and rollback

1. Read the new [release notes](../CHANGELOG.md). Keep the previous checkout, verified images and configuration. Verify the new source, checksums and signed manifest independently before running the new operator. Confirm architecture, schema and storage compatibility, free disk and required optional roles.
2. With the old operator, check the old deployment and finish a fresh stopped backup and verification. Do not mix unrelated settings changes into this upgrade.
3. In the **new** checkout, keep `SITE` and `BACKUP` pointing to the existing installation and just-verified snapshot. Select the new image directory explicitly.

```sh
NEXT=/opt/mrassistant-images/next
mra --release "$NEXT" check
mra --release "$NEXT" images verify
mra --release "$NEXT" images import
mra --release "$NEXT" plan
read -r -p 'Reviewed upgrade plan > ' PLAN
mra --release "$NEXT" upgrade --backup "$BACKUP" --plan "$PLAN"
mra verify
mra plan
```

Use the appropriate containerd socket for an existing cluster. The upgrade starts the services and records the new release. Check owner login, mail sync boundaries, workspaces, queued actions, credentials and independent effect receipts. Keep the old snapshot until the new backup and recovery path are proven.

On a failed operation, check `mra status` and `mra doctor`. Preserve the journal and plan. Correct the specific failure and retry **the same command with the same plan and backup**. The state migration runs inside one PostgreSQL transaction. Do not run reverse SQL, erase a receipt or manually scale partially upgraded services.

**Image rollback** requires the previously verified release, unchanged settings, matching platform, schema, migration history, protocol and storage, and matching provider and database image identities. Save any subsequent work separately. Stop and verify a fresh backup of the current deployment. Use the previous checkout and image directory for the steps above, substituting `rollback` for `upgrade`. If incompatible, restore a matched snapshot into empty storage and reconcile later changes before resuming.

## Recover after losing a node

A restore is offline until separately accepted. Fence the original deployment, including all external writers, even if it is unreachable. Prevent it restarting when the original node returns. For a rehearsal use only isolated data, immutable copies of the artifacts and independent test accounts.

1. Prepare an empty target with new storage and the original **version, platform, schema and issuer type**. Use the new node IP, storage class and private routing. For an external issuer keep the exact owner UUID and issuer and revoke old grants separately. For bundled login choose a new password. Allocate at least the previous claim sizes. Use the same signed release, including optional roles.
2. Run `init`, `check`, image import and the live disposable `probe`. **Stop before the first normal apply.** Keep all mail, model, session and Git settings at their initial disabled values. A populated destination is refused.
3. Keep the restored backup directory at mode 0700 with files owned by the operator. Supply the original trusted backup public key and decryption identity. Preview the source identity.

```sh
ARGS=(--backup "$BACKUP" --identity "$IDENTITY" --verification-key /secure/original-backup.pub)
mra restore "${ARGS[@]}"
```

4. Compare the printed UUID and snapshot with the fenced installation. The following command records the logical installation identity and prepares a held recovery plan. Confirm the selected release and reimport the additional image roles before proceeding.

```sh
read -r -p 'Fenced source UUID > ' FENCED
mra restore "${ARGS[@]}" --fenced "$FENCED"
mra images verify
mra images import
read -r -p 'Reviewed offline restore plan > ' PLAN
mra restore "${ARGS[@]}" --fenced "$FENCED" --plan "$PLAN"
mra recover
```

If the operator loses a connection, keep the same target, snapshot and recovery plan. Inspect the status and repeat the interrupted operation. The file restore accepts matching completed files and the journaled temporary file. A changed target file or changed identity needs investigation. The database records the authority changes and reconciliation proof in the same transaction.

5. Privately check `$SITE/reconciliation.json`. Compare old and new storage identities, logical context IDs, counts, file receipts and the external effects report. Database and file checks must pass. Old terminal tickets are invalidated. Pending reviews expire or become uncertain. Interrupted Git operations fail closed. Queued or interrupted sends become uncertain. Flag writes are held for explicit review. Check actual independent receipts before any retry.
6. Only after reconciling the records, accept the recovery confirmation. Configure the [private route](install.md) for the new node, update trusted DNS and certificate distribution, then resume.

```sh
read -r -p 'Reviewed recovery confirmation > ' ACCEPT
mra recover --accept "$ACCEPT"
mra route
# Install or update the reviewed private route for this placement
mra resume
mra verify
mra connection
```

7. Sign in from a desktop with the new verified trust. Check the existing local file binding before reenabling uploads. Prior issuer grants and provider login stores are excluded from activation. Mail, model and Git connections remain disabled or paused and launches held. Reconnect [the same primary mailbox](accounts.md) using fresh credentials and check its identity and UID boundary. Reauthorize optional accounts individually. Review held IMAP writes by UID and compare uncertain submissions against the sent folder and remote delivery logs. Never resend automatically.
8. Reconcile [model usage](models.md) and any outstanding charges. Reauthorize provider identities and rotate Git credentials, checking the repository and remote tip before allowing writes. Resume [sessions](sessions.md) only after isolation checks and enrollment. Verify each integration independently and take a new backup.

## Rotate credentials

| Command | Procedure |
| --- | --- |
| `mra rotate password` | Stage a new bundled owner password and review and apply. Existing grants remain valid until revoked. |
| `mra rotate links` | Stage new internal gateway links, retaining desktop trust. Review and apply together. |
| `mra rotate tls` | Use the original trust mode. Supply `--tls-dir` for existing certificates. Verify the new CA independently, distribute trust and review and apply. Check both HTTPS names. |
| `mra rotate issuer` | For bundled identity, stop and verify a new backup. Preview, then repeat with `--accept` and the exact code. This replaces both signing keys and revokes desktop consent. Resume, verify and sign in again. |
| `mra rotate sessions` | With providers configured, stop and verify a new backup. Stage the new internal identities, run `plan` and use the printed stopped `upgrade` procedure with that backup. Check provider and enrollment health before opening a session. |
| `mra git rotate --writer writer-01` | Use an existing ready slot. Stop, back up and verify, preview and confirm with `--accept`. Check the replacement and old key removal. This rotation performs no push. Resume and take a new backup. |
| Connected services | Use [mail and account rotation](accounts.md), [model pause and setup](models.md) or [provider sign-in](sessions.md). Revoke old credentials at the upstream service. |

Do not interrupt a key rotation deliberately. If interrupted, inspect the operator record and continue with the same verified inputs. A leaked key requires independent revocation and assessment of any backups or derived grants. If a node or operator directory was compromised, rebuild on trusted infrastructure and authorize integrations again.

## Remove an installation

Use `mra stop --drain` for a reversible shutdown. For removal, confirm you have the right cluster and a fresh, verified stopped backup. Disable the private route so the address cannot start serving a different application.

```sh
mra uninstall --backup "$BACKUP" --identity "$IDENTITY"
```

Inspect `$SITE/retained.json` and the listed resources. The default retains claims, protective namespaces, storage class and workspace admission protections. To also unbind claims and remove empty managed namespaces, **preview with `--release-claims` instead**. This option still retains the actual backing data. Choose the intended scope before confirmation. Repeat exactly that preview command with `--confirm` and its full installation-specific token only if the scope and inventory match. Interrupted removal uses the same arguments. Confirm the unrelated storage class, workloads and private ingress remain healthy.

The operator never wipes retained storage. Keep the record of exact PV names, UIDs, storage locations and backups. Any later erasure is a separate storage-administrator action after explicit authorization and retention review. Match every identifier independently and stop at any unknown or shared path. Remove only the intended host units, credentials, DNS, operator files, external repositories, account grants, desktop copies and backups under their own retention policies. Never uninstall a shared cluster as a shortcut.
