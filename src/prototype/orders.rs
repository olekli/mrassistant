//! Orders pilot. Only bounded, labelled facts and explicit references cross
//! the worker boundary. Original correspondence stays in the Maildir.
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeSet;

#[cfg(feature = "prototype-server")]
mod projection;
#[cfg(feature = "prototype-server")]
mod storage;
#[cfg(feature = "prototype-server")]
pub(super) use storage::{analyzed, assign, cleanup, list, reconcile, record, today};

#[cfg(feature = "prototype-server")]
pub(super) fn reference(raw: &str) -> Option<String> {
    key(raw)
}

// Omitted fields leave previous evidence intact. Unusable dates instead
// require review, and must never turn into a plausible default deadline.
#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum DateField {
    Expected,
    Received,
    PayBy,
    ReturnBy,
    Period,
    RefundBy,
}

#[derive(Default, Debug, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Facts {
    references: BTreeSet<String>,
    invalid_reference: bool,
    merchant: String,
    items: Vec<(String, String)>,
    total: String,
    delivery: String,
    // The existing register supplies the street for this line item.
    // Never ask the model to infer addresses or store them in mail facts.
    #[serde(skip)]
    street: String,
    expected: Option<String>,
    received: Option<String>,
    payment: String,
    pay_by: Option<String>,
    returns: String,
    return_by: Option<String>,
    period: Option<String>,
    instructions: String,
    refund: String,
    refund_by: Option<String>,
    #[serde(skip_serializing_if = "BTreeSet::is_empty")]
    uncertain: BTreeSet<DateField>,
    invoice: bool,
    attention: String,
}

fn key(raw: &str) -> Option<String> {
    let raw = raw.trim().trim_start_matches('#');
    (!raw.is_empty()
        && raw.len() <= 64
        && !matches!(
            raw.to_ascii_lowercase().as_str(),
            "n/a" | "none" | "unknown" | "tbd"
        )
        && raw.as_bytes()[0].is_ascii_alphanumeric()
        && raw
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"-_/.".contains(&c)))
    .then(|| raw.to_ascii_uppercase())
}

fn state(value: &str, allowed: &[&str]) -> String {
    let lower = value.to_ascii_lowercase();
    if allowed.contains(&lower.as_str()) {
        lower
    } else {
        String::new()
    }
}

impl Facts {
    fn reference(&mut self, value: &str) {
        if let Some(id) = key(value)
            && self.references.len() < 32
        {
            self.references.insert(id);
        } else {
            self.invalid_reference = true;
        }
    }

    fn scan(&mut self, text: &str) {
        // "Order confirmation" and the merchant's address carry no identity.
        let mut words = text.split_whitespace().peekable();
        while let Some(word) = words.next() {
            if !matches!(
                word.trim_end_matches(':').to_ascii_lowercase().as_str(),
                "order" | "orders" | "bestellung" | "bestellungen" | "bestellnummer"
            ) {
                continue;
            }
            let Some(mut raw) = words.next() else { break };
            if matches!(
                raw.to_ascii_lowercase().as_str(),
                "no." | "number" | "nr." | "#"
            ) {
                raw = words.next().unwrap_or_default();
            }
            let code = raw.trim_end_matches(['.', ',', ':', ';', '!', '?', ')']);
            if code.starts_with('#') || code.bytes().any(|b| b.is_ascii_digit()) {
                self.reference(code);
                // A second reference in prose must not be silently lost.
                // Only an invoice can automatically span several orders.
                loop {
                    if words
                        .peek()
                        .is_some_and(|s| matches!(*s, "and" | "und" | "&"))
                    {
                        words.next();
                    }
                    let Some(extra) = words.next_if(|s| s.starts_with('#')) else {
                        break;
                    };
                    self.reference(extra.trim_end_matches(['.', ',', ':', ';', '!', '?', ')']));
                }
            }
        }
        if text.ends_with('?') && self.attention.is_empty() {
            self.attention = "Question from seller".into();
        }
    }

    fn field(&mut self, name: &str, value: &str) {
        let value = value.trim();
        if value.is_empty() {
            return;
        }
        let value: String = value
            .chars()
            .filter(|c| !c.is_control())
            .take(350)
            .collect();
        match name.trim().to_ascii_lowercase().as_str() {
            "order" | "order number" | "order id" | "order no." | "bestellung"
            | "bestellnummer" => self.reference(&value),
            "orders" | "bestellungen" => {
                for part in value.split([',', ';']) {
                    self.reference(part);
                }
            }
            "merchant" => self.merchant = value,
            "item" if self.items.len() < 64 => {
                let (name, amount) = value.split_once('|').unwrap_or((&value, ""));
                if !name.trim().is_empty() {
                    self.items.push((name.trim().into(), amount.trim().into()));
                }
            }
            "total" => self.total = value,
            "delivery" => {
                self.delivery = state(&value, &["ordered", "shipped", "delivered", "cancelled"])
            }
            "expected" => self.expected = Some(value),
            "received" => self.received = Some(value),
            "payment" => self.payment = state(&value, &["paid", "pending", "due", "failed"]),
            "pay by" => self.pay_by = Some(value),
            "return" => {
                self.returns = state(
                    &value,
                    &["open", "registered", "returned", "keep", "excluded"],
                )
            }
            "return by" => self.return_by = Some(value),
            "return period" => self.period = Some(value),
            "return instructions" => self.instructions = value,
            "refund" => {
                self.refund = state(&value, &["pending", "received", "disputed", "partial"])
            }
            "refund by" => self.refund_by = Some(value),
            "invoice" | "rechnung" => self.invoice = true,
            "attention" => self.attention = value,
            _ => (),
        }
    }
}

pub(super) fn extract(subject: &str, body: &str) -> Value {
    // A reference to an invoice in ordinary conversation is not a document.
    // An actual attachment is recognized independently when reading evidence.
    let mut facts = Facts {
        invoice: !subject.trim_end().ends_with('?')
            && matches!(
                subject
                    .trim_start()
                    .to_lowercase()
                    .split(|c: char| !c.is_alphabetic())
                    .next(),
                Some("invoice" | "rechnung")
            ),
        ..Default::default()
    };
    facts.scan(subject);
    let subject_refs = std::mem::take(&mut facts.references);
    for line in body.lines().take(500).map(str::trim) {
        if line.starts_with('>') {
            continue;
        }
        if line == "--" || line.starts_with("-----Original Message") {
            break;
        }
        if let Some((name, value)) = line.split_once(':') {
            facts.field(name, value);
        } else {
            facts.scan(line);
        }
    }
    // A multi-order invoice must provide consistent evidence. A contradictory
    // subject and body are not enough to turn two purchases into one group.
    if !subject_refs.is_empty()
        && !facts.references.is_empty()
        && subject_refs.is_disjoint(&facts.references)
    {
        facts.invalid_reference = true;
    }
    facts.references.extend(subject_refs);
    // A shipment date is evidence of a plan. Only explicit confirmation of
    // receipt starts an inferred return window.
    if facts.delivery.is_empty() && facts.received.is_some() {
        facts.delivery = "delivered".into();
    }
    if facts.payment.is_empty() && facts.pay_by.is_some() {
        facts.payment = "due".into();
    }
    if facts.refund.is_empty() && facts.refund_by.is_some() {
        facts.refund = "pending".into();
    }
    let mut result = json!(facts);
    result
        .as_object_mut()
        .unwrap()
        .retain(|_, value| match value {
            Value::Array(values) => !values.is_empty(),
            Value::String(s) => !s.is_empty(),
            Value::Bool(v) => *v,
            _ => !value.is_null(),
        });
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_structured_facts_and_references_survive() {
        let facts = extract(
            "Invoice for order #bs-12",
            "Some private words.\nOrder: BS-12\nItem: Jacket | 99 EUR\nReceived: 2026-12-01\n> Order: old\n-- \nOrder: forgotten",
        );
        assert_eq!(
            facts,
            json!({
                "invoice":true, "references":["BS-12"], "items":[["Jacket","99 EUR"]],
                "received":"2026-12-01","delivery":"delivered"
            })
        );
        assert_eq!(extract("Order confirmation", "No reference"), json!({}));
    }

    #[test]
    fn quoted_orders_and_invoice_requests_do_not_supply_evidence() {
        let facts = extract(
            "Invoice requested for orders #A-11 and #B-12?",
            "Can you find the invoice?\n> Order: 007\n> Invoice: INV-2",
        );
        assert_eq!(facts["references"], json!(["A-11", "B-12"]));
        assert_eq!(facts["attention"], "Question from seller");
        assert!(facts.get("invoice").is_none());
        assert_eq!(
            extract("Re: order #a-11", "Order: a-11")["references"],
            json!(["A-11"])
        );
        assert_eq!(
            extract("Confirmation", "Order: invalid order key")["invalid_reference"],
            true
        );
        assert_eq!(
            extract("Invoice for order #A1", "Order: B2")["invalid_reference"],
            true
        );
        assert_eq!(
            extract("Invoice for order #A1", "Orders: A1, B2")["references"],
            json!(["A1", "B2"])
        );
        assert_eq!(
            extract("Question", "Order: unknown")["invalid_reference"],
            true
        );
    }
}
