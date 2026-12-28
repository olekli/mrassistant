# Rehearsal results and limits

We tested 0.2.0-rc.1 with synthetic data. Use these results to estimate resource needs and identify what still needs testing on your hardware. Performance depends on the node, storage, network and configuration. Run the [rehearsal](rehearsal.md) in your own environment before relying on an installation.

## Where it ran

| Placement | Tested | Limits |
| --- | --- | --- |
| [Local Linux](local-linux.md) | Ubuntu Desktop 24.04 ARM64 with the reader, Secret Service, Firefox, bundled issuer and single-node K3s. Tested mail, tasks, upgrade and recovery. | A process-freeze test returned. The virtual machine became unreachable during a separate kernel device suspend test. Successful whole-workstation sleep and wake remains unverified. |
| [Separate server](server.md) | Ubuntu Server 24.04 ARM64 with K3s. Native clients ran on Ubuntu and macOS 15.5 Apple Silicon. | Guest networking required a temporary TCP relay for some remote tests. TLS terminated at the private frontend. Check real routing, firewall rules and name resolution on your network. |
| [Existing Kubernetes](existing.md) | Operator-selected node on a previously configured K3s cluster with a retained storage class, private TCP passthrough and unrelated workloads. Exercised install, recovery, upgrade and removal. | This covered a single selected node. Other distributions, ingress controllers, storage and network plugins need their own rehearsal. |

Both nodes used Linux 6.8, ext4 and K3s v1.36.8+k3s1 with containerd. The test installations used generated credentials, encrypted Kubernetes Secrets, IPv4, network policy and Pod user namespaces. The optional sessions used a guard blocking public internet routes in the test lab. **Real session Pods have internet access.** The [isolation probe](install.md) is required on each target.

The normal source install included `mrassistant app`. Both desktops exercised credential renewal, reader requests, local editing, terminal reconnect, uploads and reviewed downloads. Terminal.app worked in the macOS guest. The optional kitty launcher built, but kitty itself could not initialize its graphics context in that VM. Use [the standard terminal](desktop.md) there.

All 15 OCI roles built for Linux ARM64 and amd64. The amd64 build used cross-compilation on ARM with emulation for foreign execution. Both amd64 session images passed the offline provider checks under emulation with extra startup time for Vibe. **Native amd64 installation is unverified.** Local macOS server deployment, public internet ingress, multi-owner installations, dual-stack networking, automated cluster failover and replication are outside the scope of this preview.

## Measurements

The server VM had four virtual CPUs, about 2.8 GiB usable RAM and a 28 GiB root filesystem. That was a constrained functional test. Use the larger [resource budget](k3s.md) for normal use. K3s and images were already installed for the timing below.

| Operation | Measured result |
| --- | --- |
| Seven bundled core OCI archives | 356 MiB ARM64 and 362 MiB amd64, compressed. All 15 archives were about 1.5 GiB per architecture. |
| First server apply | 57 seconds to complete, then verification succeeded. The base plan requested 9 GiB across four claims. |
| Primary pull and preview | 10.7 seconds including the configuration rollout for a local TLS inbox with 12 messages totaling 3,826 bytes. One historical, one already read and ten unread. |
| Activation | 10.4 seconds including the second rollout. All 12 rows reached the database, with zero tasks and zero remote flag writes. |
| Quiet sample after import | 22 millicores and 186 MiB summed over ten application containers in one metrics sample. The guest reported 1,386 MiB of RAM in use including other services. These are neither peaks nor minimums. |
| Small encrypted backup | 271,390 bytes in 15.5 seconds, then 11.2 seconds to verify two databases and two file archives. A full destination rejected the interrupted backup and allowed retry. |
| Five-context recovery drill | 494,061 encrypted bytes in 33.3 seconds. Separate verification took 12.3 seconds. Offline recovery to the other node took 86.4 seconds, then 62.6 seconds to resume. These exclude operator review, transfer, service reconnection and provisioning time. |
| Example upgrade | 50.8 seconds for a changed image set on the preconfigured node. Back up, verify and allow time for review and recovery in addition to the apply window. |

## Other exercises

- **Mail and tasks.** Interrupted and empty initial pulls, changed UIDVALIDITY, cutoff, delivery during setup, duplicate IDs, ambiguous reply, self-mail, manual filing, Triage, persistent reviews and deadlines. Verified explicit IMAP Seen updates and simulated SMTP accept, refusal and lost receipt. The blind copy was present only in the SMTP envelope.
- **Local restart.** On the second Linux guest, ran the reader and K3s together. Verified a saved login and edited context through reboot. The [six-message sample](sample-inbox.md) produced four Triage entries. Cancelling Apply left the task list empty. Confirmation created one task with a three-day deadline. A second reboot preserved the task and three remaining entries. The mail monitor reported a failed pull before the fixture restarted and then recovered. No remote flags changed. Freezing just the reader while restarting services also preserved it. These tests do not establish device suspend support.
- **Host configuration.** A generated hosts file lost its test entries on reboot. Updating the managed template persisted them. A paused installation lost cached images under disk pressure. Verifying and reimporting the matching release restored it. See [troubleshooting](troubleshooting.md).
- **Identity.** Bundled and separate issuers, denial, wrong password, replay, independent clients and native credential stores. Loss of the issuer route was detected.
- **Optional processing.** Tested disabled and enabled configurations, synthetic model limits and failures, fake Slack and calendar responses, sender accounts and a separate Fetchmail log. No personal accounts, subscription sign-ins, external mail delivery or billable model calls. Repeat any external service check with an authorized test account before adopting it.
- **Sessions and Git.** Real provider CLIs used isolated synthetic login and model services. Tested each provider individually, together and disabled. Checked separate histories, restricted contexts, capacity and idle reclamation. Tested per-repository SSH keys, rotation, reviewed and automatic pushes with a disposable Gitea instance.
- **Recovery.** Exercised schema 28 and 29 upgrades to 30, interrupted migration, lost receipts, denial on corrupted backups, a second node, changed object identities, reconciliation and retention. A restored instance required explicit review before re-enabling external effects.

A final release needs an independent reproduction from the exact artifacts and a decision on all unresolved platform checks. See [the reviewer checklist](rehearsal.md).
