# mrassistant

mrassistant brings email, tasks and an optional AI terminal together in a keyboard-driven reader. Each context has its own instructions, task list and correspondence. A cross-context Briefing groups tasks by deadline. The starter configuration includes `misc` for unmatched mail and separate order and invoice ledgers.

**0.2.0-rc.1 is a single-owner release candidate.** Start with a disposable installation and a test mailbox. The base system has no provider login, no model budget, no mailbox connection and no outgoing mail. You can try the reader before enabling any of them.

## Choose where to run it

| Placement | Server | Reader | Start here |
| --- | --- | --- | --- |
| Local Linux | Single-node K3s on the workstation | Linux on the same machine | [Local Linux](docs/local-linux.md) |
| Separate server | Dedicated Linux machine running K3s | Linux or macOS over a private network | [Client and server](docs/server.md) |
| Existing cluster | One selected Linux node in an operator-managed Kubernetes cluster | Linux or macOS over private HTTPS | [Existing Kubernetes](docs/existing.md) |

The desktop is a native command-line app. It opens your browser for login and uses HTTPS and WebSockets. The server stores mail, tasks and context workspaces. Only the operator needs Kubernetes access. A Mac can be a reader. Running the server locally on macOS is outside this release.

Read [how it works](docs/architecture.md) and [the rehearsal results and limitations](docs/tested.md) before choosing a placement. A Kubernetes administrator, the host and the person who controls the signing keys are trusted. A reader login grants full access to the owner's data and approvals.

## Connect to a configured installation

Get the server origin, issuer and verified public CA from your operator. Follow [desktop setup](docs/desktop.md) for dependencies and certificate trust. From a verified copy of this source, as your desktop user, run

```sh
cargo install --locked --path . --bin mrassistant
mrassistant login https://assistant.test
mrassistant app
```

Substitute your actual private origin. Use `?` for help in the reader. The [quick start](docs/reader.md) walks through a message, a task and a draft.

## Operator guide

1. [Build or verify the source and OCI images](docs/build.md). The base installation uses seven images including the private login service.
2. Follow the placement guide above and the [shared installation procedure](docs/install.md). Check the target cluster, run the disposable probe, review the plan and verify the HTTPS route.
3. Try the [six-message sample inbox](docs/sample-inbox.md) on a disposable installation or [connect the first mailbox](docs/accounts.md). Preview the import before committing. Enable flag updates and a sender separately.
4. Optionally add [model processing](docs/models.md), [isolated sessions and private Git repositories](docs/sessions.md), additional accounts or the [compatible external issuer](docs/identity.md).
5. [Back up and rehearse recovery](docs/operations.md). Keep a verified encrypted copy away from the node and store the decryption identity separately.

See [troubleshooting](docs/troubleshooting.md), the [security policy](SECURITY.md) and [contributor checks](CONTRIBUTING.md). The source is licensed under [Apache-2.0](LICENSE). See [NOTICE](NOTICE) and [third-party components](THIRD_PARTY.md) before redistributing binaries, provider CLIs or container images.
