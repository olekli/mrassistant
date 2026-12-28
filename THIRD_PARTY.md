# Components and redistribution

Copyright 2026 Ole Kliemann. This source release uses the [Apache License 2.0](LICENSE) for original project files. Retain the [notice](NOTICE). A project's license here does not replace the terms of a third-party component or service.

## Source and assets

The desktop and operator, image recipes, adapter, broker, sample configurations and synthetic fixtures ship as source. The launcher artwork in [mrassistant.icns](examples/pilot/mrassistant.icns) comes from [this geometric icon generator](release/icon.py). It has no embedded photograph or imported artwork. The optional macOS launcher uses a locally installed copy of kitty. The reader can generate its own private configuration for a locally installed NeoMutt. Neither application nor a personal mail configuration ships here.

This repository distributes **source only**. It contains no prebuilt third-party binaries, provider installers, cached packages, OCI archives, Linux packages or model weights. The build instructions produce images and desktop executables for local testing. Review the inputs and redistribution terms below before sharing a build.

## Where to review inputs

| Component | Inputs and review point |
| --- | --- |
| Reader, state, gateway and broker | [Application lock](Cargo.lock), [broker lock](inference-broker/Cargo.lock) and the crate metadata including declared licenses in the release inventory |
| Python | [Embedding adapter](adapters/mistral-embeddings-adapter/requirements.txt), [Vibe](deploy/images/vibe.txt) and [test environment](tests/requirements.txt) with hashes. Other packages are supplied by the operating system or image base. |
| Session tools and attachment decoding | [Codex packages](deploy/images/codex.py), [Vibe pins](deploy/images/vibe.txt), [Python WebAssembly runtime and wheels](examples/pilot/install_upload_python.py) |
| Container software | [Build contexts](deploy/images/inputs.json), [pinned upstream images](deploy/images/upstream.json), digest-pinned bases in the recipes and the resulting all-layer inventories |
| External services | IMAP, SMTP, calendars, Slack, the selected issuer, model services and optional Git host operate under their respective accounts and service terms. |
| Operator and test dependencies | Install through the [node guide](docs/k3s.md), [build instructions](docs/build.md) and [test tool fetcher](tests/tools.sh). Local tools retain the license and notices supplied by each distributor. |

The [release procedure](docs/rehearsal.md) records exact inputs, hashes and SPDX inventories. A lockfile records package inputs. The build can additionally resolve operating system packages. Check the actual binary or image being reviewed, including every layer, and review missing license fields directly upstream. The generated inventory alone does not grant permission to redistribute an executable or a container.

Build optional provider images from the documented upstreams only when the operator has the necessary rights and a suitable account. Check the [Codex project](https://github.com/openai/codex) and [Mistral Vibe project](https://github.com/mistralai/mistral-vibe) for current upstream materials. Before any binary distribution, separately review the relevant versions, bundled dependencies, source and notice obligations, service terms and any rights to use branding. Keep artifacts with unresolved terms out of that distribution.
