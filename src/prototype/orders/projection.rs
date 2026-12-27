//! Derive independent delivery, payment, return and refund state from
//! visible sources. Re-reading on a later Berlin day changes reminders
//! without rewriting source evidence, task state or read flags.
use super::super::{Association, Ledger, Order, OrderItem, Unresolved};
use super::{DateField, DateField::*, Facts, storage::Source};
use chrono::{Days, NaiveDate};
use std::collections::{BTreeMap, BTreeSet};

pub(super) type Receipts = BTreeSet<(String, String, NaiveDate)>;

pub(super) fn reminder_due(item: &OrderItem, today: NaiveDate) -> Option<NaiveDate> {
    let deadline = parsed(&item.return_by)?;
    (item.status == "open" && (0..=3).contains(&(deadline - today).num_days())).then_some(deadline)
}

fn parsed(value: &Option<String>) -> Option<NaiveDate> {
    value.as_ref()?.parse().ok()
}

fn overlay(target: &mut String, value: &str) {
    if !value.is_empty() {
        value.clone_into(target);
    }
}

fn date(
    target: &mut Option<String>,
    field: DateField,
    facts: &Facts,
    uncertain: &mut BTreeSet<DateField>,
) {
    let value = match field {
        Expected => &facts.expected,
        Received => &facts.received,
        PayBy => &facts.pay_by,
        ReturnBy => &facts.return_by,
        Period => &facts.period,
        RefundBy => &facts.refund_by,
    };
    if facts.uncertain.contains(&field) {
        *target = None;
        uncertain.insert(field);
    } else if value.is_some() {
        uncertain.remove(&field);
        target.clone_from(value);
    }
}

fn for_item<'a>(facts: &'a [&Facts], name: &'a str) -> impl Iterator<Item = &'a Facts> {
    facts.iter().copied().filter(move |f| {
        f.items.is_empty()
            || f.items
                .iter()
                .any(|(item, _)| item.eq_ignore_ascii_case(name))
    })
}

fn item(name: &str, facts: &[&Facts], today: NaiveDate, attention: &mut Vec<String>) -> OrderItem {
    let mut item = OrderItem {
        name: name.into(),
        ..Default::default()
    };
    let mut period = None;
    let mut uncertain = BTreeSet::new();
    for f in for_item(facts, name) {
        if let Some((_, amount)) = f.items.iter().find(|(n, _)| n.eq_ignore_ascii_case(name)) {
            overlay(&mut item.amount, amount);
        }
        overlay(&mut item.delivery, &f.delivery);
        overlay(&mut item.street, &f.street);
        overlay(&mut item.status, &f.returns);
        date(&mut item.received, Received, f, &mut uncertain);
        date(&mut item.expected, Expected, f, &mut uncertain);
        date(&mut item.return_by, ReturnBy, f, &mut uncertain);
        date(&mut period, Period, f, &mut uncertain);
    }
    if item.delivery.is_empty()
        && (facts.iter().any(|f| !f.items.is_empty()) || item.expected.is_some())
    {
        item.delivery = "ordered".into();
    }
    if matches!(item.delivery.as_str(), "cancelled" | "delivered") {
        item.expected = None;
    } else if uncertain.contains(&Expected) {
        attention.push(format!("Check delivery date for {name}"));
    }
    if matches!(item.delivery.as_str(), "ordered" | "shipped")
        && parsed(&item.expected).is_some_and(|d| d < today)
    {
        attention.push(format!("Delivery overdue for {name}"));
    }
    // Preserve explicit deadlines, even when received_on or period is missing.
    // Malformed dates/negative periods must not turn into a plausible estimate.
    let check_return = uncertain
        .iter()
        .any(|d| matches!(d, Received | ReturnBy | Period));
    let deadline = if item.return_by.is_some() {
        parsed(&item.return_by)
    } else if check_return || item.status == "excluded" || item.delivery == "cancelled" {
        None
    } else {
        let days = period.as_deref().unwrap_or("14").parse::<u64>().ok();
        let inferred = parsed(&item.received)
            .zip(days)
            .and_then(|(received, days)| received.checked_add_days(Days::new(days)));
        item.estimated = inferred.is_some();
        inferred
    };
    if deadline.is_none()
        && item.status != "excluded"
        && item.delivery != "cancelled"
        && (item.received.is_some() || item.return_by.is_some() || check_return)
    {
        attention.push(format!("Check return dates for {name}"));
    }
    item.return_by = deadline.map(|d| d.to_string());
    if let Some(deadline) = deadline {
        if item.status.is_empty() && item.delivery != "cancelled" {
            item.status = "open".into();
        }
        if item.status == "open" && deadline < today {
            item.status = "expired".into();
        }
    }
    item
}

fn project(key: &str, rows: &[&Source], today: NaiveDate, receipts: &Receipts) -> Order {
    let mut uncertain = BTreeSet::new();
    let mut order = Order {
        key: key.into(),
        ..Default::default()
    };
    let mut facts = vec![];
    let mut names = Vec::new();
    let mut documents = BTreeSet::new();
    let imported = rows
        .iter()
        .any(|r| r.registered && !r.facts.items.is_empty());
    let mut prices = BTreeMap::new();
    for row in rows {
        let f = &row.facts;
        if !row.registered {
            order.messages.push(row.id.clone());
        }
        // A retransmission of the same PDF is still a browsable message.
        // Never deduplicate invoices by amount or sender.
        if f.invoice {
            let before = documents.len();
            documents.extend(row.documents.iter());
            if row.documents.is_empty() || documents.len() > before {
                order.invoices.push(row.id.clone());
            }
        }
        if !row.handled && !f.attention.is_empty() {
            order.attention.push(f.attention.clone());
        }
        if row.invoice_pending {
            order
                .attention
                .push("Invoice storage pending · retry scheduled".into());
        }
        // A combined invoice is a document for each order. Its total and
        // per-line delivery state cannot safely be attributed to each one.
        if f.references.len() > 1
            || (row.links.len() > 1 && (f.invoice || !f.references.contains(key)))
        {
            continue;
        }
        if (f.references.is_empty() && order.merchant.is_empty()) || f.references.contains(key) {
            overlay(&mut order.merchant, &f.merchant);
        }
        overlay(&mut order.amount, &f.total);
        overlay(&mut order.payment, &f.payment);
        overlay(&mut order.instructions, &f.instructions);
        overlay(&mut order.refund, &f.refund);
        date(&mut order.pay_by, PayBy, f, &mut uncertain);
        date(&mut order.refund_by, RefundBy, f, &mut uncertain);
        // The register already reflects these historical messages. Replaying
        // older delivery notices can reopen a delivered parcel, and differently
        // worded product names can manufacture extra items and return alerts.
        // Keep the correspondence and order-wide evidence above. Only supplement
        // the original lines with exact-name prices. Later mail is independent.
        if imported && row.historical {
            for (name, amount) in &f.items {
                if !amount.is_empty() {
                    prices.insert(name.to_ascii_lowercase(), amount.as_str());
                }
            }
            continue;
        }
        for (name, _) in &f.items {
            if !names.iter().any(|n: &&str| n.eq_ignore_ascii_case(name)) {
                names.push(name.as_str());
            }
        }
        facts.push(f);
    }
    if names.is_empty() {
        names.push(key);
    }
    order.items = names
        .iter()
        .map(|name| {
            let mut line = item(name, &facts, today, &mut order.attention);
            if line.amount.is_empty()
                && let Some(price) = prices.get(&name.to_ascii_lowercase())
            {
                line.amount = (*price).into();
            }
            line
        })
        .collect();
    order.delivery = order.items[0].delivery.clone();
    if order.items.iter().any(|i| i.delivery != order.delivery) {
        order.delivery = "partial".into();
    }
    order.expected = order
        .items
        .iter()
        .filter(|i| matches!(i.delivery.as_str(), "ordered" | "shipped"))
        .filter_map(|i| parsed(&i.expected))
        .min()
        .map(|d| d.to_string());
    let mut reminders = vec![];
    for item in &mut order.items {
        if let Some(d) = reminder_due(item, today)
            && !receipts.contains(&(order.key.clone(), item.name.clone(), d))
        {
            item.reminder = true;
            let suffix = if item.estimated { " (estimate)" } else { "" };
            reminders.push((d, format!("Return {} by {d}{suffix}", item.name)));
        }
        if matches!(item.delivery.as_str(), "ordered" | "shipped")
            || matches!(item.status.as_str(), "open" | "registered")
            || (item.status == "returned" && order.refund != "received")
        {
            order.active = true;
        }
    }
    reminders.sort();
    order
        .attention
        .extend(reminders.into_iter().map(|(_, text)| text));
    if uncertain.contains(&PayBy) && order.payment != "paid" {
        order.attention.push("Check payment date".into());
    }
    if uncertain.contains(&RefundBy) && order.refund != "received" {
        order.attention.push("Check refund date".into());
    }
    match order.payment.as_str() {
        "paid" => order.pay_by = None,
        "failed" => order.attention.push("Payment failed".into()),
        "due" => order.attention.push(match parsed(&order.pay_by) {
            Some(d) if d < today => format!("Payment overdue since {d}"),
            Some(d) => format!("Payment due {d}"),
            None => "Payment due".into(),
        }),
        "pending" => order.active = true,
        _ => (),
    }
    match order.refund.as_str() {
        "received" => order.refund_by = None,
        "disputed" => order.attention.push("Refund disputed".into()),
        "pending" | "partial" => {
            order.active = true;
            if let Some(d) = parsed(&order.refund_by)
                && d < today
            {
                order.attention.push(format!("Refund overdue since {d}"));
            }
        }
        _ => (),
    }
    let mut seen = BTreeSet::new();
    order.attention.retain(|a| seen.insert(a.clone()));
    order.active |= !order.attention.is_empty();
    order
}

pub(super) fn ledger(rows: &[Source], today: NaiveDate, receipts: &Receipts) -> Ledger {
    let mut ledger = Ledger::default();
    let mut groups = BTreeMap::new();
    for (i, row) in rows.iter().enumerate() {
        if row.links.is_empty() {
            ledger.unresolved.push(Unresolved {
                message_id: row.id.clone(),
                state: row.association,
                reason: match row.association {
                    Association::Pending => "Awaiting order analysis".into(),
                    Association::Archived => "Historical mail before the processing cutoff".into(),
                    Association::Handled => "Already reviewed or assigned to a task".into(),
                    Association::Unmatched => row
                        .problem
                        .clone()
                        .unwrap_or_else(|| "Awaiting processing".into()),
                },
            });
        }
        for key in &row.links {
            let (last, messages) = groups.entry(key).or_insert((0, vec![]));
            if !row.registered {
                *last = i;
            }
            messages.push(row);
        }
    }
    let mut latest: Vec<_> = groups.into_iter().collect();
    latest.sort_by_key(|(_, (i, _))| std::cmp::Reverse(*i));
    for (key, (_, messages)) in latest {
        ledger.orders.push(project(key, &messages, today, receipts));
    }
    ledger
}
