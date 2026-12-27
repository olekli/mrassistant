//! References belong to the message, not to the mailbox thread. A thread
//! can provide a missing reference only if all visible evidence agrees.
use super::super::{Association, Ledger};
use super::{DateField, Facts, extract, key, projection};
use anyhow::{Context, Result, ensure};
use chrono::NaiveDate;
use postgres::Transaction;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use uuid::Uuid;

pub(in super::super) fn record(tx: &mut Transaction, id: &str, facts: &Value) -> Result<()> {
    if facts.is_null() {
        return Ok(());
    }
    let _: Facts = serde_json::from_value(facts.clone()).context("Invalid order evidence")?;
    tx.execute(
        "INSERT INTO pilot.order_evidence(message_id, facts) VALUES ($1,$2)
         ON CONFLICT (message_id) DO NOTHING",
        &[&id, &facts],
    )?;
    Ok(())
}

fn valid_date(raw: &str) -> bool {
    matches!(super::super::tasks::date(raw), Ok(Some(_)))
}

fn delivery_end(raw: &str) -> Option<&str> {
    let (start, rest) = raw.split_at_checked(10)?;
    let (separator, end) = rest.split_at_checked(rest.len().checked_sub(10)?)?;
    let range = matches!(
        separator.trim().to_ascii_lowercase().as_str(),
        "-" | "–" | "—" | "/" | ".." | "to" | "bis"
    );
    (range && valid_date(start) && valid_date(end) && start <= end).then_some(end)
}

// Keep usable order facts even if the model returned a range, an
// incomplete date or an invalid period. Never store the untrusted text
// as a calendar day. A later explicit correction clears its warning.
fn normalize_dates(facts: &mut Facts) {
    use DateField::*;
    facts.uncertain.clear();
    for (field, value) in [
        (Expected, &mut facts.expected),
        (Received, &mut facts.received),
        (PayBy, &mut facts.pay_by),
        (ReturnBy, &mut facts.return_by),
        (Period, &mut facts.period),
        (RefundBy, &mut facts.refund_by),
    ] {
        let Some(raw) = value.take() else { continue };
        let raw = raw.trim();
        if raw.is_empty() {
            continue;
        }
        let valid = match field {
            Period => {
                raw.len() <= 4
                    && raw.bytes().all(|b| b.is_ascii_digit())
                    && raw.parse::<u16>().is_ok_and(|n| n <= 3650)
            }
            _ => valid_date(raw),
        };
        if valid {
            *value = Some(raw.to_owned());
        } else if field == Expected
            && let Some(day) = delivery_end(raw)
        {
            *value = Some(day.to_owned());
        } else {
            facts.uncertain.insert(field);
        }
    }
}

pub(in super::super) fn analyzed(tx: &mut Transaction, id: &str, value: Value) -> Result<()> {
    let mut facts: Facts = serde_json::from_value(value)?;
    let references = std::mem::take(&mut facts.references);
    for raw in references {
        facts.reference(&raw);
    }
    ensure!(
        facts.items.len() <= 64
            && facts
                .items
                .iter()
                .all(|(item, amount)| !item.trim().is_empty()
                    && item.len() <= 700
                    && amount.len() <= 100
                    && !item.chars().chain(amount.chars()).any(char::is_control)),
        "Invalid order items"
    );
    for text in [
        &facts.merchant,
        &facts.instructions,
        &facts.attention,
        &facts.total,
    ] {
        ensure!(
            text.len() <= 3000 && !text.chars().any(char::is_control),
            "Invalid order text"
        );
    }
    ensure!(
        matches!(
            facts.delivery.as_str(),
            "" | "ordered" | "shipped" | "delivered" | "cancelled"
        ) && matches!(
            facts.payment.as_str(),
            "" | "pending" | "due" | "paid" | "failed"
        ) && matches!(
            facts.returns.as_str(),
            "" | "open" | "registered" | "returned" | "excluded" | "keep"
        ) && matches!(
            facts.refund.as_str(),
            "" | "pending" | "received" | "disputed" | "partial"
        ),
        "Invalid order state"
    );
    normalize_dates(&mut facts);
    if facts.received.is_some() && facts.delivery.is_empty() {
        facts.delivery = "delivered".into();
    }
    if facts.pay_by.is_some() && facts.payment.is_empty() {
        facts.payment = "due".into();
    }
    if facts.refund_by.is_some() && facts.refund.is_empty() {
        facts.refund = "pending".into();
    }
    // A prior manual link survives extraction, including an explicit unlink.
    tx.execute(
        "INSERT INTO pilot.order_evidence(message_id,facts) VALUES($1,$2)
         ON CONFLICT(message_id) DO UPDATE SET facts=excluded.facts",
        &[&id, &serde_json::to_value(facts)?],
    )?;
    Ok(())
}

pub(in super::super) fn assign(
    tx: &mut Transaction,
    id: &str,
    action: &str,
    arg: Option<&str>,
) -> Result<()> {
    let mut keys: Vec<String> = tx
        .query_opt(
            "SELECT ARRAY(SELECT order_key FROM pilot.order_links WHERE message_id=m.id ORDER BY order_key)
             FROM pilot.messages m WHERE id=$1 AND (SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(contexts)
                AND coalesce(disposition,'') NOT IN ('ignore','ignore-sender')",
            &[&id],
        )?
        .context("Choose a visible message in Orders")?
        .get(0);
    if action == "ack-reminder" {
        let target = match arg {
            Some(raw) => key(raw).context("Choose an order key")?,
            None if keys.len() == 1 => keys[0].clone(),
            _ => anyhow::bail!("Choose a linked order for this reminder"),
        };
        ensure!(
            keys.contains(&target),
            "Message is not linked to that order"
        );
        return acknowledge(tx, &target);
    }
    if action == "unlink-order" {
        ensure!(!keys.is_empty(), "Message has no linked orders");
        if let Some(arg) = arg {
            let k = key(arg).context("Choose an order key")?;
            ensure!(keys.contains(&k), "Message is not linked to that order");
            keys.retain(|v| *v != k);
        } else {
            keys.clear();
        }
    } else {
        let k = arg.and_then(key).context("Choose an order key")?;
        ensure!(
            tx.query_opt(
                "SELECT 1 FROM pilot.order_links l JOIN pilot.messages m ON l.message_id=m.id
                 WHERE l.order_key=$1 AND (SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.contexts)
                   AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender') UNION ALL SELECT 1 FROM pilot.register WHERE order_key=$1 LIMIT 1",
                &[&k]
            )?
            .is_some(),
            "Unknown order"
        );
        match action {
            "link-order" => ensure!(!keys.contains(&k), "Already linked to that order"),
            "reassign-order" => {
                ensure!(
                    !keys.is_empty(),
                    "Choose link-order for an unlinked message"
                );
                keys.clear();
            }
            _ => anyhow::bail!("Unknown order command"),
        }
        keys.push(k);
    }
    let problem = keys.is_empty().then_some("Unlinked manually");
    tx.execute(
        "INSERT INTO pilot.order_evidence(message_id,facts,manual_keys,problem)
         VALUES ($1,'{}',$2,$3)
         ON CONFLICT (message_id) DO UPDATE
         SET manual_keys=excluded.manual_keys,problem=excluded.problem",
        &[&id, &keys, &problem],
    )?;
    // User corrections also work with the automatic processor disabled.
    set_links(tx, id, &keys)
}

fn set_links(tx: &mut Transaction, id: &str, keys: &[String]) -> Result<()> {
    tx.execute(
        "DELETE FROM pilot.order_links WHERE message_id=$1 AND NOT (order_key=ANY($2::text[]))",
        &[&id, &keys],
    )?;
    tx.execute(
        "INSERT INTO pilot.order_links(message_id,order_key)
         SELECT $1,unnest($2::text[]) ON CONFLICT DO NOTHING",
        &[&id, &keys],
    )?;
    Ok(())
}

#[derive(Default)]
pub(super) struct Source {
    pub id: String,
    pub registered: bool,
    pub from_register: bool,
    pub association: Association,
    pub historical: bool,
    thread: Uuid,
    pub facts: Facts,
    pub documents: Vec<String>,
    pub handled: bool,
    pub invoice_pending: bool,
    manual: Option<Vec<String>>,
    pub links: Vec<String>,
    pub problem: Option<String>,
}

fn sources(tx: &mut Transaction) -> Result<Vec<Source>> {
    let rows = tx.query(
        "SELECT m.id,m.thread_id,e.facts,e.manual_keys,e.problem,
                ARRAY(SELECT order_key FROM pilot.order_links WHERE message_id=m.id ORDER BY order_key),
                m.headers->>'subject',
                ARRAY(SELECT d->>'id' FROM jsonb_array_elements(m.headers->'invoice_files') d),
                (SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.reviewed_contexts) OR m.issue_id IS NOT NULL,
                coalesce((m.headers->>'invoice_pending')::boolean,false),coalesce(s.historical,false),
                ARRAY(SELECT DISTINCT r.order_key FROM pilot.register r WHERE r.evidence->>'source'=s.external_id
                  AND 1=(SELECT count(*) FROM pilot.sources x WHERE x.external_id=s.external_id)),
                EXISTS(SELECT 1 FROM pilot.register r WHERE r.kind='document' AND r.evidence->>'source'=s.external_id),
                s.message_id IS NOT NULL, coalesce(s.archive_only,false),
                coalesce(s.extracted,false), s.failure IS NOT NULL
         FROM pilot.messages m LEFT JOIN pilot.order_evidence e ON e.message_id=m.id
         LEFT JOIN pilot.sources s ON s.message_id=m.id
         WHERE (SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.contexts) AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
         ORDER BY coalesce(s.historical,false) DESC,m.sent_at, m.id",
         &[]
    )?;
    rows.into_iter()
        .map(|row| {
            // Only old synthetic fixtures infer a reference from the subject.
            // Live associations wait for the register or verified extraction.
            let evidence = row.get::<_, Option<Value>>(2).unwrap_or_else(|| {
                if row.get(13) {
                    serde_json::json!({})
                } else {
                    extract(row.get(6), "")
                }
            });
            let mut facts: Facts = serde_json::from_value(evidence)?;
            let documents: Vec<String> = row.get(7);
            let invoice_pending = row.get(9);
            facts.invoice |= invoice_pending || !documents.is_empty() || row.get::<_, bool>(12);
            let baseline: Vec<String> = row.get(11);
            let from_register = !baseline.is_empty();
            if from_register {
                facts.references = baseline.into_iter().collect();
                facts.invalid_reference = false;
            }
            let association = if !row.get::<_, bool>(13) {
                Association::Unmatched
            } else if row.get(8) {
                Association::Handled
            } else if row.get::<_, Option<Vec<String>>>(3).is_some() || row.get(15) || row.get(16) {
                Association::Unmatched
            } else if row.get(14) {
                Association::Archived
            } else {
                Association::Pending
            };
            Ok(Source {
                id: row.get(0),
                registered: false,
                from_register,
                association,
                historical: row.get(10),
                thread: row.get(1),
                facts,
                documents,
                handled: row.get(8),
                invoice_pending,
                manual: row.get(3),
                problem: row.get(4),
                links: row.get(5),
            })
        })
        .collect()
}

// Resolve explicit references across threads first. A late confirmation can
// then identify a previously unmatched reply on the next reconciliation.
fn resolve(rows: &[Source]) -> Vec<Result<Vec<String>, &'static str>> {
    let mut merchants: BTreeMap<&str, &str> = BTreeMap::new();
    let mut threads: BTreeMap<Uuid, BTreeSet<String>> = BTreeMap::new();
    let mut conflicts = BTreeSet::new();
    let mut results = Vec::with_capacity(rows.len());
    for row in rows {
        let facts = &row.facts;
        let refs = &facts.references;
        let keys = if let Some(keys) = &row.manual {
            if keys.is_empty() {
                Err("Unlinked manually")
            } else {
                Ok(keys.clone())
            }
        } else if row.from_register {
            Ok(refs.iter().cloned().collect())
        } else if facts.invalid_reference || refs.len() > 1 && !facts.invoice {
            Err("Conflicting order references")
        } else if !facts.merchant.is_empty()
            && refs.iter().any(|k| {
                merchants
                    .get(k.as_str())
                    .is_some_and(|m| !m.eq_ignore_ascii_case(&facts.merchant))
            })
        {
            Err("Conflicting merchant for order reference")
        } else {
            if !facts.merchant.is_empty() {
                for k in refs {
                    merchants.insert(k, &facts.merchant);
                }
            }
            Ok(refs.iter().cloned().collect())
        };
        if let Ok(keys) = &keys {
            threads
                .entry(row.thread)
                .or_default()
                .extend(keys.iter().cloned());
        } else if row.manual.is_none() {
            conflicts.insert(row.thread);
        }
        results.push(keys);
    }
    for (row, result) in rows.iter().zip(&mut results) {
        if result.as_ref().is_ok_and(|keys| keys.is_empty()) {
            let keys = &threads[&row.thread];
            *result = match keys.len() {
                _ if conflicts.contains(&row.thread) => Err("Conflicting order evidence in thread"),
                0 => Err("Missing order reference"),
                1 if !row.facts.merchant.is_empty()
                    && keys.iter().any(|k| {
                        merchants
                            .get(k.as_str())
                            .is_some_and(|m| !m.eq_ignore_ascii_case(&row.facts.merchant))
                    }) =>
                {
                    Err("Conflicting merchant in thread")
                }
                1 => Ok(keys.iter().cloned().collect()),
                _ => Err("Multiple orders in thread"),
            };
        }
    }
    results
}

/// Run on suppression and context changes even when auto-matching is off.
pub(in super::super) fn cleanup(tx: &mut Transaction) -> Result<()> {
    tx.query_one("SELECT pg_advisory_xact_lock(18720002)", &[])?;
    tx.execute(
        "DELETE FROM pilot.order_evidence e USING pilot.messages m WHERE m.id=e.message_id
         AND m.disposition IN ('ignore','ignore-sender')",
        &[],
    )?;
    tx.execute(
        "DELETE FROM pilot.order_links l USING pilot.messages m WHERE m.id=l.message_id
         AND NOT ((SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.contexts))",
        &[],
    )?;
    Ok(())
}

pub(in super::super) fn reconcile(tx: &mut Transaction) -> Result<()> {
    cleanup(tx)?;
    let rows = sources(tx)?;
    for (row, result) in rows.iter().zip(resolve(&rows)) {
        let (mut keys, problem) = match result {
            Ok(keys) => (keys, None),
            Err(problem) => (Vec::new(), Some(problem)),
        };
        keys.sort();
        if keys == row.links && problem == row.problem.as_deref() {
            continue;
        }
        tx.execute(
            "INSERT INTO pilot.order_evidence(message_id,facts,problem) VALUES ($1,$2,$3)
             ON CONFLICT (message_id) DO UPDATE SET problem=excluded.problem",
            &[&row.id, &serde_json::to_value(&row.facts)?, &problem],
        )?;
        set_links(tx, &row.id, &keys)?;
    }
    Ok(())
}

pub(in super::super) fn today(tx: &mut Transaction) -> Result<NaiveDate> {
    let day = tx
        .query_one(
            "SELECT (now() AT TIME ZONE $1::text)::date::text",
            &[&super::super::agenda::timezone()],
        )?
        .get::<_, String>(0);
    Ok(day.parse()?)
}

fn acknowledge(tx: &mut Transaction, key: &str) -> Result<()> {
    let order = list(tx)?
        .orders
        .into_iter()
        .find(|o| o.key == key)
        .context("Unknown order")?;
    let day = today(tx)?;
    let mut count = 0;
    for item in &order.items {
        if let Some(deadline) = projection::reminder_due(item, day) {
            count += tx.execute(
                "INSERT INTO pilot.order_reminder_receipts(order_key,item_name,return_by)
                 VALUES ($1,$2,$3::text::date) ON CONFLICT DO NOTHING",
                &[&key, &item.name, &deadline.to_string()],
            )?;
        }
    }
    ensure!(count > 0, "No outstanding return reminder for this order");
    Ok(())
}

pub(in super::super) fn list(tx: &mut Transaction) -> Result<Ledger> {
    let day = today(tx)?;
    let mut receipts = projection::Receipts::new();
    for row in tx.query(
        "SELECT order_key,item_name,return_by::text FROM pilot.order_reminder_receipts
         WHERE return_by BETWEEN $1::text::date AND $1::text::date + 3",
        &[&day.to_string()],
    )? {
        receipts.insert((row.get(0), row.get(1), row.get::<_, String>(2).parse()?));
    }
    let mut rows = sources(tx)?;
    let split = rows.partition_point(|r| r.historical);
    let mut baseline = Vec::new();
    for row in tx.query("SELECT r.kind,r.order_key,r.evidence FROM pilot.register r WHERE r.kind<>'document'
        AND NOT EXISTS (SELECT 1 FROM pilot.sources s LEFT JOIN pilot.messages m ON m.id=s.message_id
            LEFT JOIN pilot.order_evidence e ON e.message_id=s.message_id
            WHERE s.external_id=r.evidence->>'source' AND (s.suppressed OR NOT (SELECT name FROM pilot.contexts WHERE ledger='orders' AND NOT archived)=ANY(m.contexts)
                OR (e.manual_keys IS NOT NULL AND NOT r.order_key=ANY(e.manual_keys))))
        ORDER BY r.kind,r.source_key",&[])?{
        let kind:&str=row.get(0);
        let key:String=row.get(1);
        let evidence:Value=row.get(2);
        let field=|k:&str|evidence[k].as_str().filter(|s|!s.is_empty()).map(str::to_owned);
        let mut facts=Facts::default();
        if let Some(name)=field("item"){facts.items.push((name,String::new()));}
        if kind=="order"{
            facts.delivery=field("status").unwrap_or_default();
            facts.expected=field("expected_date");
            facts.street=field("street").unwrap_or_default();
        }else{
            facts.returns=field("status").unwrap_or_default();
            facts.received=field("received_on");
            facts.return_by=field("return_by");
            facts.period=field("period_days");
        }
        let merchant=field("key").unwrap_or_default();
        facts.merchant=merchant.split(':').next().unwrap_or("").to_string();
        baseline.push(Source{registered:true,links:vec![key],facts,..Default::default()});
    }
    rows.splice(split..split, baseline);
    Ok(projection::ledger(&rows, day, &receipts))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn source(id: &str, thread: u128, text: &str) -> Source {
        Source {
            id: id.into(),
            thread: Uuid::from_u128(thread),
            facts: serde_json::from_value(extract("", text)).unwrap(),
            ..Default::default()
        }
    }

    fn snapshot(rows: &mut [Source], day: &str) -> Ledger {
        let matches = resolve(rows);
        for (row, result) in rows.iter_mut().zip(matches) {
            row.problem = result.as_ref().err().map(|message| message.to_string());
            row.links = result.unwrap_or_default();
        }
        projection::ledger(rows, day.parse::<NaiveDate>().unwrap(), &Default::default())
    }

    #[test]
    fn register_owns_historical_items_and_new_mail_advances_them() {
        let mut old = source(
            "before",
            1,
            "Order: BA-1\nItem: Travel bag\nDelivery: delivered\nReceived: 2026-12-01\nPayment: paid",
        );
        old.historical = true;
        let mut invoice = source(
            "invoice",
            1,
            "Order: BA-1\nItem: Cabin bag\nDelivery: delivered\nReceived: 2026-12-01",
        );
        invoice.historical = true;
        invoice.facts.items[0].1 = "EUR 50".into();
        let mut row = source(
            "register",
            1,
            "Order: BA-1\nItem: Cabin bag\nDelivery: shipped\nExpected: 2026-12-14",
        );
        row.registered = true;
        row.facts.street = "Park Avenue".into();
        let mut rows = vec![old, invoice, row];
        let first = snapshot(&mut rows, "2026-12-14");
        let order = &first.orders[0];
        assert_eq!(order.messages, ["before", "invoice"]);
        assert_eq!(order.items.len(), 1);
        assert_eq!(order.payment, "paid");
        let item = &order.items[0];
        assert_eq!(item.name, "Cabin bag");
        assert_eq!(item.amount, "EUR 50");
        assert_eq!(item.destination(), "Park Avenue");
        assert!(item.arrives_on("2026-12-14"));
        assert!(item.received.is_none() && item.return_by.is_none());

        rows.push(source(
            "after",
            1,
            "Delivery: delivered\nReceived: 2026-12-14",
        ));
        let after = snapshot(&mut rows, "2026-12-14");
        let order = &after.orders[0];
        assert_eq!(order.items.len(), 1);
        assert_eq!(order.delivery, "delivered");
        assert_eq!(order.items[0].return_by.as_deref(), Some("2026-12-28"));
        assert!(!order.items[0].arrives_on("2026-12-14"));
    }

    #[test]
    fn delivery_windows_use_the_last_unambiguous_day() {
        let mut row = source(
            "one",
            1,
            "Order: BS-1\nItem: Book\nDelivery: shipped\nPayment: paid",
        );
        for separator in ["/", " – ", " bis ", "..", " to "] {
            row.facts.expected = Some(format!("2026-12-10{separator}2026-12-14"));
            normalize_dates(&mut row.facts);
            let order = &snapshot(std::slice::from_mut(&mut row), "2026-12-12").orders[0];
            assert_eq!(order.expected.as_deref(), Some("2026-12-14"));
            assert!(order.attention.is_empty());
        }
        let after = snapshot(std::slice::from_mut(&mut row), "2026-12-15");
        assert_eq!(after.orders[0].attention, ["Delivery overdue for Book"]);
        for bad in [
            "2026-12-14/2026-12-10",
            "2026-02-31",
            "2026-12",
            "next week",
            "☃",
        ] {
            row.facts.expected = Some(bad.into());
            normalize_dates(&mut row.facts);
            let order = &snapshot(std::slice::from_mut(&mut row), "2026-12-15").orders[0];
            assert_eq!(order.payment, "paid");
            assert!(order.expected.is_none());
            assert_eq!(order.attention, ["Check delivery date for Book"]);
        }
        let fixed = source("later", 1, "Expected: 2026-12-18");
        let corrected = snapshot(&mut [row, fixed], "2026-12-15");
        assert_eq!(corrected.orders[0].expected.as_deref(), Some("2026-12-18"));
        assert!(corrected.orders[0].attention.is_empty());
    }

    #[test]
    fn unclear_returns_never_fall_back_to_a_guessed_deadline() {
        for (field, bad) in [
            (DateField::Period, "several"),
            (DateField::ReturnBy, "2026-12-32"),
        ] {
            let mut row = source("one", 1, "Order: AB-1\nItem: Book\nReceived: 2026-12-01");
            if field == DateField::Period {
                row.facts.period = Some(bad.into());
            } else {
                row.facts.return_by = Some(bad.into());
            }
            row.facts.refund_by = Some("unknown".into());
            row.facts.pay_by = Some("2026-13-04".into());
            normalize_dates(&mut row.facts);
            let wire = serde_json::to_value(&row.facts).unwrap();
            row.facts = serde_json::from_value(wire).unwrap();
            let order = &snapshot(std::slice::from_mut(&mut row), "2026-12-14").orders[0];
            assert!(!order.items[0].reminder);
            assert!(order.items[0].return_by.is_none());
            assert_eq!(
                order.attention,
                [
                    "Check return dates for Book",
                    "Check payment date",
                    "Check refund date"
                ]
            );
            let fix = source(
                "two",
                1,
                "Return by: 2026-12-28\nPayment: paid\nRefund: received",
            );
            let fixed = snapshot(&mut [row, fix], "2026-12-14");
            assert!(fixed.orders[0].attention.is_empty());
            assert_eq!(
                fixed.orders[0].items[0].return_by.as_deref(),
                Some("2026-12-28")
            );
        }
    }

    #[test]
    fn combine_unambiguous_threads_and_many_order_invoices() {
        let mut rows = [
            source(
                "one",
                1,
                "Order: BS-1\nMerchant: Atlas\nItem: Book | 20 EUR\nTotal: 20 EUR",
            ),
            source(
                "two",
                2,
                "Order: BS-2\nMerchant: Atlas\nItem: Cup | 8 EUR\nTotal: 8 EUR",
            ),
            source("late", 1, "Payment: paid"),
            source(
                "invoice",
                3,
                "Invoice: INV-3\nOrders: BS-1, BS-2\nTotal: 28 EUR",
            ),
            source("ambiguous", 3, "Which was delivered?"),
            source("unmatched", 4, "Merchant: Atlas"),
            source("conflict", 5, "Merchant: Other shop\nOrder: BS-1"),
        ];
        let day = "2026-12-01";
        let snapshot1 = snapshot(&mut rows, day);
        assert_eq!(snapshot1.orders.len(), 2);
        let book = &snapshot1.orders[0];
        assert_eq!(book.amount, "20 EUR");
        assert_eq!(book.payment, "paid");
        assert_eq!(book.messages, ["one", "late", "invoice"]);
        assert_eq!(snapshot1.orders[1].invoices, ["invoice"]);
        assert_eq!(snapshot1.unresolved.len(), 3);
        rows[0].manual = Some(vec![]);
        rows[4].manual = Some(vec!["BS-2".into()]);
        let snapshot2 = snapshot(&mut rows, day);
        assert!(rows[0].links.is_empty());
        assert!(rows[2].links.is_empty());
        assert_eq!(rows[4].links, ["BS-2"]);
        let replay = snapshot(&mut rows, day);
        assert_eq!(
            serde_json::to_value(snapshot2).unwrap(),
            serde_json::to_value(replay).unwrap()
        );
    }

    #[test]
    fn a_shared_invoice_can_be_unlinked_from_just_one_order() {
        let mut rows = [
            source("book", 1, "Order: A1\nItem: Book\nTotal: 7 EUR"),
            source("chair", 2, "Order: A2\nItem: Chair\nTotal: 30 EUR"),
            source("pdf", 3, "Invoice: INV-3\nOrders: A1, A2\nTotal: 37 EUR"),
        ];
        let first = snapshot(&mut rows, "2026-12-01");
        assert!(first.orders.iter().all(|o| o.invoices == ["pdf"]));
        rows[2].manual = Some(vec!["A2".into()]);
        for _ in 0..2 {
            let after = snapshot(&mut rows, "2026-12-01");
            let book = after.orders.iter().find(|o| o.key == "A1").unwrap();
            let chair = after.orders.iter().find(|o| o.key == "A2").unwrap();
            assert!(book.invoices.is_empty());
            assert_eq!(book.messages, ["book"]);
            assert_eq!(chair.invoices, ["pdf"]);
            assert_eq!(chair.amount, "30 EUR");
        }
        rows[2].manual = Some(vec![]);
        let unlinked = snapshot(&mut rows, "2026-12-01");
        assert_eq!(unlinked.unresolved[0].message_id, "pdf");
        assert!(unlinked.orders.iter().all(|o| o.invoices.is_empty()));
    }

    #[test]
    fn moved_or_suppressed_evidence_stops_contributing_derived_state() {
        let mut rows = [
            source("book", 1, "Order: A1\nItem: Book\nDelivery: ordered"),
            source("chair", 2, "Order: A2\nItem: Chair\nDelivery: ordered"),
            source("parcel", 3, "Order: A1\nReceived: 2026-12-01"),
        ];
        let day = "2026-12-15";
        assert_eq!(
            snapshot(&mut rows, day).orders[0].attention,
            ["Return Book by 2026-12-15 (estimate)"]
        );
        rows[2].manual = Some(vec!["A2".into()]);
        let moved = snapshot(&mut rows, day);
        assert_eq!(
            moved.orders[0].attention,
            ["Return Chair by 2026-12-15 (estimate)"]
        );
        assert_eq!(moved.orders[1].delivery, "ordered");
        assert!(moved.orders[1].items[0].received.is_none());
        let masked = snapshot(&mut rows[..2], day);
        assert!(
            masked
                .orders
                .iter()
                .all(|o| o.attention.is_empty() && o.delivery == "ordered")
        );
    }

    #[test]
    fn ambiguous_mail_does_not_inherit_or_supply_an_order() {
        let mut rows = [
            source("first", 1, "Order: A1\nMerchant: Shop"),
            source("second", 1, "Order: A1\nOrder: A2\nCan I see the invoice?"),
            source("other", 1, "Has this shipped?"),
        ];
        let ledger = snapshot(&mut rows, "2026-12-01");
        assert_eq!(ledger.unresolved.len(), 2);
        assert_eq!(ledger.orders.len(), 1);
        assert_eq!(ledger.orders[0].messages, ["first"]);
        assert!(ledger.orders[0].invoices.is_empty());
    }

    #[test]
    fn retransmission_keeps_both_messages_but_lists_one_document() {
        let mut rows = [
            source("one", 1, "Order: A1\nInvoice: INV-1\nTotal: 12 EUR"),
            source("two", 2, "Order: A1\nInvoice: INV-1\nTotal: 12 EUR"),
            source("three", 3, "Order: A1\nInvoice: INV-2\nTotal: 12 EUR"),
        ];
        rows[0].documents = vec!["digest-1".into()];
        rows[1].documents = vec!["digest-1".into()];
        rows[2].documents = vec!["digest-2".into()];
        let ledger = snapshot(&mut rows, "2026-12-01");
        assert_eq!(ledger.orders[0].invoices, ["one", "three"]);
        assert_eq!(ledger.orders[0].messages, ["one", "two", "three"]);
        rows[1].documents.push("digest-2".into());
        let bundled = snapshot(&mut rows, "2026-12-01");
        assert_eq!(bundled.orders[0].invoices, ["one", "two"]);
        assert_eq!(bundled.orders[0].messages, ["one", "two", "three"]);
    }

    #[test]
    fn handling_a_message_clears_only_its_generic_attention() {
        let mut rows = [
            source("one", 1, "Order: A1\nCan we help?\nInvoice: INV-1"),
            source(
                "two",
                2,
                "Order: A1\nAttention: Check address\nPayment: failed",
            ),
        ];
        let day = "2026-12-01";
        rows[0].invoice_pending = true;
        rows[0].handled = true;
        assert_eq!(
            snapshot(&mut rows, day).orders[0].attention,
            [
                "Invoice storage pending · retry scheduled",
                "Check address",
                "Payment failed"
            ]
        );
        rows[0].invoice_pending = false;
        rows[1].handled = true;
        assert_eq!(
            snapshot(&mut rows, day).orders[0].attention,
            ["Payment failed"]
        );
        rows[0].handled = false;
        assert_eq!(
            snapshot(&mut rows, day).orders[0].attention,
            ["Question from seller", "Payment failed"]
        );
    }

    #[test]
    fn return_reminders_track_individual_receipts_and_expire() {
        let mut rows = [
            source(
                "one",
                1,
                "Order: A1\nItem: Bag\nItem: Book\nDelivery: shipped\nReturn period: 14",
            ),
            source("two", 2, "Order: A1\nItem: Bag\nReceived: 2026-12-01"),
            source("three", 3, "Order: A1\nItem: Book\nExpected: 2026-12-18"),
        ];
        let early = snapshot(&mut rows, "2026-12-11");
        assert!(early.orders[0].attention.is_empty());
        let today = snapshot(&mut rows, "2026-12-12");
        let order = &today.orders[0];
        assert_eq!(order.delivery, "partial");
        assert_eq!(order.expected.as_deref(), Some("2026-12-18"));
        assert!(order.items[0].estimated);
        assert!(order.items[1].return_by.is_none());
        assert_eq!(order.attention, ["Return Bag by 2026-12-15 (estimate)"]);
        let past = snapshot(&mut rows, "2026-12-16");
        assert_eq!(past.orders[0].items[0].status, "expired");
        assert!(past.orders[0].attention.is_empty());
        rows[1].facts.period = Some("-1".into());
        let invalid = snapshot(&mut rows, "2026-12-15");
        assert!(invalid.orders[0].items[0].return_by.is_none());
        rows[1].facts.return_by = Some("2026-12-16".into());
        let explicit = snapshot(&mut rows, "2026-12-16");
        assert_eq!(explicit.orders[0].attention, ["Return Bag by 2026-12-16"]);
        assert!(!explicit.orders[0].items[0].estimated);
    }

    #[test]
    fn receipts_follow_one_item_and_deadline_across_days() {
        let mut row = source(
            "received",
            1,
            "Order: B2\nItem: Hat\nItem: Scarf\nReturn by: 2026-12-05\nPayment: failed",
        );
        row.links.push("B2".into());
        let receipts = projection::Receipts::from([(
            "B2".into(),
            "Hat".into(),
            "2026-12-05".parse().unwrap(),
        )]);
        let read = |row: &Source, day: &str| {
            projection::ledger(std::slice::from_ref(row), day.parse().unwrap(), &receipts)
        };
        for day in ["2026-12-02", "2026-12-03"] {
            let ledger = read(&row, day);
            assert_eq!(
                ledger.orders[0].attention,
                ["Return Scarf by 2026-12-05", "Payment failed"]
            );
            assert_eq!(ledger.orders[0].items[0].status, "open");
        }
        row.facts.return_by = Some("2026-12-06".into());
        assert_eq!(read(&row, "2026-12-03").orders[0].attention.len(), 3);
    }

    #[test]
    fn payment_and_refund_evidence_are_independent() {
        let mut rows = [
            source(
                "purchase",
                1,
                "Order: A1\nItem: Lamp\nDelivery: delivered\nPay by: 2026-11-30",
            ),
            source(
                "returned",
                2,
                "Order: A1\nReturn: returned\nRefund by: 2026-12-01",
            ),
            source("paid", 3, "Order: A1\nPayment: paid"),
            source("refund", 4, "Order: A1\nRefund: received"),
        ];
        let day = "2026-12-06";
        assert_eq!(snapshot(&mut rows[..2], day).orders[0].attention.len(), 2);
        assert_eq!(
            snapshot(&mut rows[..3], day).orders[0].attention,
            ["Refund overdue since 2026-12-01"]
        );
        let paid = snapshot(&mut rows, day);
        assert!(paid.orders[0].attention.is_empty());
        assert!(!paid.orders[0].active);
    }
}
