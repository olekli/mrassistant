# Optional background processing

Start in manual mode. You can triage mail, edit contexts and create tasks without any provider account. A fresh installation makes no language model or embedding requests. Interactive [Codex and Vibe sessions](sessions.md) are configured separately.

The operator offers two metered routes. **The API account pays for background calls.** Enrolling a terminal subscription does not provide API credits. Check the provider's actual endpoint, account terms, model availability, pricing, retention and region before enabling a route. The bundled policy is an example. This release has no automatic fallback to another model account.

## Know what will be processed

| Activity | Potential input | Output |
| --- | --- | --- |
| `mail_classify` | New mail, eligible text, available contexts and descriptions | A context, or a proposed task title for an authenticated Email Me message |
| `mail_summary` and `thread_summary` | Message and thread excerpts | Reader summaries |
| `order_extract` | Relevant correspondence and ledger data | Order and invoice processing information |
| `task_update` | One task, instructions, original correspondence and project choices. Initial action matching can include other open task descriptions and attachment excerpts. | Revised description, requested priority or dates, project, explicitly requested steps and [related work](reader.md#review-related-work) |
| `project_assign` | Existing task, message summaries and project choices | An existing project or no assignment |
| `reply_draft` | Original message, explicit notes and available recipient guidance | An editable, unsent reply |
| `mail_embed` | Eligible subject and body excerpts from a selected example and matching sender | Vectors used for similarity suggestions |

The first seven activities use the [broker API](../inference-broker/api/openapi.yaml). The packaged operator supports reviewed Mistral EU routes through `api.eu.mistral.ai`. Embeddings use a separate adapter and credential at `api.mistral.ai`. Keep this distinction in mind when deciding whether to enable either service.

### Task instructions

The worker checks for new instructions every two seconds when idle. Each request starts with one open task. The model receives your instructions separately from up to eight original messages or Slack threads in the same context. The current message and annotated messages come first. The worker limits each excerpt to 9,000 characters and replaces links in the message text. For extra IMAP accounts it uses the stored text. For long Slack threads it keeps the original question and the latest replies.

Applying **Needs action** to an unlinked message triggers a comparison even without instructions. It includes up to 24 eligible open tasks from the same context, prioritizing shared reference numbers and words, then recency. The worker sends task keys, titles and descriptions. Only this initial comparison can include attachment excerpts from the selected primary email. Up to two relevant PDFs or simple text files contribute up to 6,000 characters each. Scans without readable text need separate inspection. Unavailable or incomplete attachment evidence prevents an automatic merge. The model never receives the raw file.

The first update omits any task description copied from a mail summary. Later updates can use the revised task description. The service rechecks the task, notes and correspondence before applying a result. An edit invalidates an older proposal. Only an explicit request in the reader can authorize the model to append subtasks or checklist items. [See example instructions](reader.md#give-instructions).

Staged Triage choices wait for Apply. A note on an unlinked message waits for an open task. Manual and daily context updates can still process older primary notes. The schema 31 migration leaves older Slack and extra IMAP notes local until edited. Primary reply drafting remains a separate activity.

## Choose a routing policy

Pre-assignment inference uses the strict flag. The broker checks provider, region and model against `gdpr_strict` before dispatch. A strict context retains its restriction in later work. Mixed membership retains the strict destinations and records excluded choices. Similarity is unavailable for strict mail. Strict contexts can use Vibe for interactive sessions only if enabled.

The strict flag is an operator policy label. It cannot certify compliance or stop an internet-capable session from disclosing content. Review each activity and all processors separately. To restrict an existing context, close its sessions first, run the following and [review and apply](install.md).

```sh
mra restrict invoices
```

This affects existing records too. There is no ordinary reverse operation for retained strict data. Review the [policy example](../inference-broker/deploy/policy.toml), [client capabilities](../examples/pilot/broker.py) and [operator checks](../deploy/render/models.py). Keep all activity names and packaged paths. Use a new revision after any policy edit and label changes in price assumptions with a new price revision. Check the regional factor and input, cached and output token prices. One nanodollar per token corresponds to USD 0.001 per million tokens.

## Stage a broker

The shell examples use the `mra` function from [install](install.md). Keep private files outside the source checkout. Use `--key-file` with an owned mode 0600 file containing one key, or omit it and use the hidden terminal prompt. The example limits are illustrative.

```sh
umask 077
cp inference-broker/deploy/policy.toml "$SITE/background.toml"
"$EDITOR" "$SITE/background.toml"
mra models broker --policy "$SITE/background.toml" --daily-calls 5 --daily-usd 2
mra models status
mra models enable broker
```

Configuration resolves network destinations and validates local settings. It cannot verify pricing, actual service access or a paid response. The last command prints the selected limits, work inventory and a confirmation. Recheck the volume of earlier messages and pending tasks. After approval, repeat with the current confirmation and **review and apply**, importing the inference role. Staging alone does not dispatch calls.

```sh
read -r -p 'Reviewed broker confirmation > ' TOKEN
mra models enable broker --accept "$TOKEN"
```

Check `mra models status`, `mra status` and `mrassistant app --cli usage`. An enabled route needs a matching policy revision and healthy model service. Failed automatic classification leaves pending messages to investigate. Pausing an active broker holds automatic filing and disables the Email Me trigger on the next apply.

## Stage similarity separately

Review the adapter's model, endpoint and actual token rate. Set `NANOS` to a positive integer price per token in nanodollars and `PRICE_ID` to a short version label. Use a separate provider key.

```sh
mra models embeddings --daily-calls 10 --daily-usd 1 \
  --nanos-per-token "$NANOS" --price-revision "$PRICE_ID"
mra models enable embeddings
read -r -p 'Reviewed embedding confirmation > ' TOKEN
mra models enable embeddings --accept "$TOKEN"
```

Review and apply with the embeddings image. Use `:ignore-similar` on a disposable example first. Suggestions remain reviewable. The worker limits comparisons to eligible messages from the same exact sender. The adapter uses an internal HTTP link restricted by NetworkPolicy. Choose a trusted cluster network.

## Optional Email Me task capture

This exception allows a qualifying new transcription to bypass Triage and create a task. It requires the committed primary inbox, a configured sending identity for the recipient and active classification. In **Settings → Mail Accounts**, use an address-only primary entry and set `email_me_authserv_id` to your receiver's exact trusted authentication server ID. Verify independently how the receiver prepends and sanitizes `Authentication-Results`. Leave this feature off if untrusted senders can supply those headers.

Eligible mail must come from `info@emailmeapp.net`, have a subject beginning with the exact `[emailme]` marker, an unambiguous single intended recipient, a Message-ID and a short text body. The intake checks DKIM and DMARC evidence for the service domain above the first Received trace. Replies, copies and forwarded or ambiguous evidence do not qualify. Only enable this if the sender service and account are trusted. Domain authentication alone does not identify the human dictating a note.

```sh
mra models enable email-me
read -r -p 'Reviewed transcription confirmation > ' TOKEN
mra models enable email-me --accept "$TOKEN"
```

Review and apply. Test with one new authorized message and check the resulting task, due date and context. This feature never authorizes a reply or other external action.

## Stop, change or reconcile

Each route has a separate UTC-day request count and estimated cost threshold. The worker reserves headroom for a large request before dispatch. A threshold too low to cover even one maximum request is rejected. Counts and cost estimates use stored receipts, including earlier requests on the route that day. These checks cannot enforce an upstream invoice limit. Set provider-side limits as well. Subscription activity and other applications can incur independent charges.

```sh
mra models status
mra models pause email-me
mra models pause embeddings
mra models pause broker
```

Choose the relevant pause commands and review and apply. Wait for in-flight work to finish. To change a key, destination addresses, links or rates, pause and apply first, then stage and enable the replacement. Treat previous backups and protected operator files as containing the old credentials. Revoke obsolete keys at the provider.

An unknown outcome, missing price or missing receipt can block more requests. Review the provider ledger and compare timestamps, activities and IDs. `mra models reconcile broker` or `mra models reconcile embeddings` previews the unresolved set. Only after reconciling **all** listed calls repeat with `--accept` and the printed confirmation, then review and apply. This acknowledges uncertainty without changing the historical receipt. Queued work can become eligible for a new paid request. Keep the route paused if the outcome cannot be established.
