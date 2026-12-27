# Try mail without a personal account

Use a **fresh, disposable, single-node Ubuntu K3s lab** with the [base installation](install.md) already verified. Leave models, IMAP write-back, sessions, extra accounts and sending off. Use the private example origins `assistant.test` and `login.test` and the UTC time zone. Before adding mail, sign in, check the starter contexts and leave the task list empty.

The [fixture](../tests/install/mail_fixture.py) generates six messages, a temporary password and a two-day TLS certificate. It binds only the selected private IP on TCP 1993. The sample mode refuses flag changes and starts no SMTP or calendar service. **This becomes the installation's primary mailbox.** Use a separate clean installation for personal mail.

## Start the isolated inbox

In the root Bash shell used for installation, keep `SITE` and the `mra` function from [install](install.md). Substitute the actual private node IPv4 address. Confirm `cni0` is the dedicated Pod bridge. Keep the port inaccessible to other hosts. The following temporary table drops external traffic to the sample port. Use only on a test node where the names and port are unused. Stop and investigate any error before continuing.

```sh
umask 077
NODE_IP=192.168.10.20
LAB=/var/lib/mra-sample-inbox/data
ip link show cni0
ss -lnt 'sport = :1993'
test ! -e /var/lib/mra-sample-inbox
test ! -e /run/mra-sample-inbox.py
nft -f - <<'RULES'
create table inet mra_sample_inbox
add chain inet mra_sample_inbox restricted { type filter hook input priority -100; policy accept; }
add rule inet mra_sample_inbox restricted tcp dport 1993 iifname != "lo" iifname != "cni0" drop
RULES
nft list table inet mra_sample_inbox
install -m644 tests/install/mail_fixture.py /run/mra-sample-inbox.py
systemd-run --collect --unit=mra-sample-inbox \
  -p DynamicUser=yes -p StateDirectory=mra-sample-inbox -p StateDirectoryMode=0700 \
  -p NoNewPrivileges=yes -p ProtectSystem=strict -p PrivateTmp=yes \
  /usr/bin/python3 -IB /run/mra-sample-inbox.py "$LAB" --sample --bind "$NODE_IP"
```

Wait for the service and its files before continuing. Use the root-owned copies only for initial account setup. Leave the private TLS key with the sample server.

```sh
systemctl is-active mra-sample-inbox
ss -lnt 'sport = :1993'
install -m600 "$LAB/password" "$SITE/sample-password"
install -m600 "$LAB/ca.pem" "$SITE/sample-ca.pem"
mra mail configure --address owner@inbox.test --alias lab@inbox.test \
  --host "$NODE_IP" --port 1993 --login lab --allow-private \
  --password-file "$SITE/sample-password" --ca "$SITE/sample-ca.pem" \
  --history-from 2026-01-01
mra plan
```

## Inspect and apply

1. Confirm the plan enables the **preview** only. Run `mra apply --plan` with the printed identifier. Check `mra mail status` and `mra mail preview` after the first successful pull.
2. Expect one historical message, one already read and four unread at the source. Check UIDVALIDITY 7301 and highest UID 6. The mailbox address is `owner@inbox.test`. Confirm sending, remote flag writes and models are disabled.
3. Use `mra mail commit --accept` with the preview identifier. Run `mra plan` again and review and apply the **activation**. Wait for `mra verify` to succeed. Import runs in the background. The services can be ready before the first messages appear. Wait for the next scan and reader refresh. If the inbox stays empty, check `mra mail status`, `mra doctor` and `:sync`.
4. In `misc` open **Mail**. Expect all six messages. **Triage** contains four, numbered 3 through 6. The historical message (#1) and the already read message (#2) stay in Mail. The note from your alias (#4) has no matching confirmed submission, so it remains in Triage. The two messages with the same Message-ID (#3 and #5) remain distinct. The reply to that ambiguous ID (#6) must not inherit a task.
5. On `Synthetic #3` enter `:needs-action Record the seminar`. Verify the staged note, review with `:apply` and confirm. In **Task** look for one task with a deadline of 29 December 2026, three days after the sample message date. Restart the reader and check that the task is still there and that #4, #5 and #6 still need review.
6. On the node check command counts. The sample should have recorded fetches with no attempts to change read flags.

```sh
jq -e '(.["UID FETCH"] > 0) and ((.["UID STORE"] // 0) == 0) and ((.["implicit-seen"] // 0) == 0)' "$LAB/counts.json"
mra status
```

## Restart and cleanup

The lab service and its special firewall table are temporary. After a reboot, wait for `cni0` to return, restore the input rule first, reinstall the test script in `/run` and run the same `systemd-run` command. Reuse the same node address and sample directory while its certificate is valid. The fixture retains its UID and counters. A pull can fail while the sample service is offline. Use `mra mail sync` to request a pull. Wait for `mra mail status` to show a new successful check, then verify the task and command counts again.

After completing [backup and removal](operations.md) on this disposable installation, stop only this lab service and remove its temporary firewall rule. Confirm the listener is gone before removing the table.

```sh
systemctl stop mra-sample-inbox
ss -lnt 'sport = :1993'
nft delete table inet mra_sample_inbox
```

The sample state and operator copies stay on the test machine. Include them in the secure retirement of that machine. Never transfer its accounts or trust keys into a personal installation.
