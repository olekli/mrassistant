//! Financial evidence is independent of order identity. A receipt can accompany
//! a purchase, stand alone, or share a message with a separate invoice.
use super::super::{FINANCE, FinanceDocument, Message, Order, mail};
use super::*;
use regex::Regex;
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::LazyLock;

pub(in super::super) fn enabled(policies: &[Policy]) -> bool {
    policies
        .iter()
        .any(|p| p.name == FINANCE && p.ledger.as_deref() == Some("invoices"))
}

#[derive(Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Evidence {
    kind: String,
    issuer: String,
    number: String,
    date: String,
    total: String,
    payment: String,
    pay_by: Option<String>,
    references: Vec<String>,
}

impl Evidence {
    fn validate(&self) -> Result<()> {
        ensure!(
            matches!(self.kind.as_str(), "invoice" | "receipt")
                && matches!(
                    self.payment.as_str(),
                    "" | "paid" | "due" | "pending" | "failed"
                )
                && self.references.len() <= 32
                && self
                    .references
                    .iter()
                    .all(|r| orders::reference(r).as_ref() == Some(r)),
            "Invalid financial document"
        );
        for field in [&self.issuer, &self.number, &self.total] {
            ensure!(
                field.chars().count() <= 512 && !field.chars().any(char::is_control),
                "Invalid document field"
            );
        }
        for date in self
            .pay_by
            .iter()
            .chain((!self.date.is_empty()).then_some(&self.date))
        {
            ensure!(tasks::date(date)?.is_some(), "Invalid document date");
        }
        Ok(())
    }
}

// Conservative fallback for messages that have no structured analysis, such
// as old imports and read-only additional accounts. Never use a quoted reply,
// a payment request or the mere presence of an attachment as proof of payment.
pub(super) fn subject_kind(subject: &str) -> Option<&'static str> {
    static SUBJECT: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"(?ix)^\s*
            (?:(?:your|their|ihre?|deine?)\s+)?
            (?:[\p{L}0-9._-]+\s+){0,3}
            (?:
                (invoice|rechnung|monatsrechnung|jahresrechnung|rechnungs(?:nummer|-?nr)|bill)\b
                |
                (receipt|zahlungsbeleg|kaufbeleg|quittung|zahlungsbestätigung|kassenbon|
                 beleg\s+für|payment\s+confirmation)\b
            )",
        )
        .unwrap()
    });
    static EXCLUDE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"(?ix)
            \b(re|aw|fwd|wg|fw):|\?|
            \b(reminder|remind|regarding|about|question|request|settings|preferences|
               missing|cancelled|overdue|mahnung|erinnerung|frage|anfrage|fehlende|
               storno|angebot|quote|preview|estimate|entwurf|example\s+(invoice|receipt)|
               of\s+receipt|receipt\s+of|bestätigung\s+des\s+eingangs)\b",
        )
        .unwrap()
    });
    if EXCLUDE.is_match(subject) {
        return None;
    }
    let captures = SUBJECT.captures(subject)?;
    Some(if captures.get(1).is_some() {
        "invoice"
    } else {
        "receipt"
    })
}

fn fallback(kind: &str, subject: &str) -> Evidence {
    // Only labelled document identifiers can combine separate deliveries.
    static NUMBER: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"(?i)\b(?:invoice|receipt|rechnung|quittung)",
            r"(?:s?nummer|s?-?nr\.?|\s+no\.?|\s+number|\s*[:#])\s*[:#]?\s*",
            r"([a-z0-9][a-z0-9._/-]{2,63})\b",
        ))
        .unwrap()
    });
    let number = NUMBER
        .captures(subject)
        .map(|c| c[1].to_owned())
        .filter(|s| s.bytes().any(|c| c.is_ascii_digit()))
        .unwrap_or_default();
    Evidence {
        kind: kind.into(),
        number,
        ..Default::default()
    }
}

pub(super) fn analyzed(
    mail: &Incoming,
    documents: Option<Vec<Evidence>>,
    facts: Option<&Value>,
) -> Vec<Evidence> {
    let order_invoice = facts.is_some_and(|v| v["invoice"] == true);
    if let Some(docs) = documents
        && (!docs.is_empty() || !order_invoice)
    {
        return docs;
    }
    subject_kind(&mail.subject)
        .or(order_invoice.then_some("invoice"))
        .map(|kind| fallback(kind, &mail.subject))
        .into_iter()
        .collect()
}

// A ledger entry points to its source. It grants no context membership,
// task access or session access, even when backfilling the original archive.
pub(super) fn record(
    tx: &mut Transaction,
    id: &str,
    evidence: &[Evidence],
    replace_misc: bool,
) -> Result<()> {
    if evidence.is_empty() {
        return Ok(());
    }
    ensure!(evidence.len() <= 16, "Too many documents");
    for d in evidence {
        d.validate()?;
    }
    // A follow-up order pass can infer an unnumbered invoice from a
    // boolean flag. Preserve the more specific first result and corrections.
    let recorded = tx.execute(
        "UPDATE pilot.messages m SET finance_documents=$2
         WHERE m.id=$1 AND m.finance_documents IS DISTINCT FROM '[]'::jsonb
            AND NOT $3=ANY(m.excluded_contexts)
            AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
            AND EXISTS (SELECT FROM pilot.contexts c WHERE c.name=$3 AND NOT c.archived
                AND c.gdpr_strict=pilot.strict_contexts(m.contexts))
            AND EXISTS (SELECT FROM pilot.sources s WHERE s.message_id=m.id AND NOT s.suppressed
                AND (m.finance_documents IS NULL OR NOT s.summarized))",
        &[&id, &serde_json::to_value(evidence)?, &FINANCE],
    )?;
    // Only the first analysis of a new reply can refine its inherited
    // fallback. In particular, backfills must never write the contexts column.
    if replace_misc && recorded > 0 {
        tx.execute(
            "UPDATE pilot.messages m SET contexts=ARRAY[$2::text],revision=revision+1
             FROM pilot.sources s WHERE m.id=$1 AND s.message_id=m.id
               AND NOT s.historical AND NOT s.summarized AND m.route='thread'
               AND m.contexts=ARRAY['misc'] AND m.revision=1 AND m.issue_id IS NULL
               AND m.disposition IS NULL AND cardinality(m.reviewed_contexts)=0",
            &[&id, &FINANCE],
        )?;
    }
    Ok(())
}

pub(super) fn from_subject(tx: &mut Transaction, mail: &Incoming) -> Result<()> {
    if let Some(kind) = subject_kind(&mail.subject) {
        record(tx, &mail.id, &[fallback(kind, &mail.subject)], false)?;
    }
    Ok(())
}

// The register can arrive after the initial mail import. Replaying this
// operation is safe and never submits old correspondence to a model.
pub(super) fn backfill(tx: &mut Transaction) -> Result<()> {
    let rows = tx.query(
        "SELECT m.id,m.headers->>'subject',e.facts,
           ARRAY(SELECT DISTINCT lower(r.evidence->>'document_type') FROM pilot.register r
              WHERE r.kind='document' AND r.evidence->>'source'=s.external_id
                AND r.evidence->>'document_type' IS NOT NULL
                AND 1=(SELECT count(*) FROM pilot.sources x WHERE x.external_id=s.external_id))
         FROM pilot.readable_messages m JOIN pilot.messages original ON original.id=m.id
         JOIN pilot.sources s ON s.message_id=m.id
         LEFT JOIN pilot.order_evidence e ON e.message_id=m.id
         WHERE original.finance_documents IS NULL AND NOT s.suppressed
           AND m.disposition IS DISTINCT FROM 'ignore'
           AND (s.historical OR s.summarized)
           AND (m.headers->>'subject' ~* '(invoice|receipt|rechnung|quittung|beleg|zahlungsbestätigung|kassenbon|payment confirmation|bill)'
                OR e.facts->>'invoice'='true' OR EXISTS (
                  SELECT FROM pilot.register r WHERE r.kind='document' AND r.evidence->>'source'=s.external_id))",
        &[],
    )?;
    for row in rows {
        let subject: &str = row.get(1);
        let facts: Value = row.get::<_, Option<Value>>(2).unwrap_or_default();
        let mut kinds = BTreeSet::new();
        for kind in row.get::<_, Vec<String>>(3) {
            match kind.as_str() {
                "invoice" | "rechnung" => {
                    kinds.insert("invoice");
                }
                "receipt" | "quittung" | "beleg" => {
                    kinds.insert("receipt");
                }
                _ => {}
            }
        }
        if kinds.is_empty() {
            if let Some(kind) = subject_kind(subject) {
                kinds.insert(kind);
            } else if facts["invoice"] == true {
                kinds.insert("invoice");
            }
        }
        let docs = kinds
            .into_iter()
            .map(|kind| {
                let mut d = fallback(kind, subject);
                for (field, dest) in [
                    ("merchant", &mut d.issuer),
                    ("payment", &mut d.payment),
                    ("total", &mut d.total),
                ] {
                    if let Some(v) = facts[field].as_str().filter(|v| v.len() <= 512) {
                        *dest = v.into();
                    }
                }
                d.pay_by = facts["pay_by"].as_str().map(str::to_owned);
                d
            })
            .collect::<Vec<_>>();
        record(tx, row.get(0), &docs, false)?;
    }
    Ok(())
}

// A user correction outranks every later extraction and import.
pub(super) fn correct(tx: &mut Transaction, id: &str, add: bool) -> Result<()> {
    if add {
        let row = tx.query_one(
            "SELECT headers->>'subject',finance_documents FROM pilot.messages WHERE id=$1",
            &[&id],
        )?;
        if row
            .get::<_, Option<Value>>(1)
            .and_then(|v| v.as_array().map(Vec::len))
            .unwrap_or(0)
            == 0
        {
            let subject: &str = row.get(0);
            let d = fallback(subject_kind(subject).unwrap_or("invoice"), subject);
            tx.execute(
                "UPDATE pilot.messages SET finance_documents=$2 WHERE id=$1 AND $3=ANY(contexts)",
                &[&id, &json!([d]), &FINANCE],
            )?;
        }
    } else {
        tx.execute(
            "UPDATE pilot.messages SET finance_documents='[]' WHERE id=$1 AND NOT $2=ANY(contexts) AND finance_documents IS NOT NULL",
            &[&id, &FINANCE],
        )?;
    }
    Ok(())
}

fn issuer_name(from: &str) -> String {
    from.split_once('<')
        .map(|(name, _)| name.trim().trim_matches('"'))
        .filter(|name| !name.is_empty())
        .unwrap_or(from)
        .to_owned()
}

// Share the visibility check between paged snapshots and the ledger.
// A later correction or change in privacy policy can invalidate a link.
pub(in super::super) const DOCUMENT_SOURCES: &str =
    "SELECT m.id,m.sent_at,m.finance_documents FROM pilot.messages m
     JOIN pilot.contexts c ON c.name='invoices' AND NOT c.archived
     WHERE jsonb_array_length(m.finance_documents)>0
       AND NOT c.name=ANY(m.excluded_contexts)
       AND c.gdpr_strict=pilot.strict_contexts(m.contexts)
       AND coalesce(m.disposition,'') NOT IN ('ignore','ignore-sender')
       AND NOT EXISTS (SELECT FROM pilot.sources s WHERE s.message_id=m.id AND s.suppressed)";

pub(in super::super) fn list(
    tx: &mut Transaction,
    messages: &[Message],
    orders: &[Order],
) -> Result<Vec<FinanceDocument>> {
    let visible: HashMap<_, _> = messages
        .iter()
        .filter(|m| {
            !m.ignored
                && m.reply.is_none()
                && m.slack.is_none()
                && !m.excluded_contexts.iter().any(|c| c == FINANCE)
        })
        .map(|m| (m.mail.id.as_str(), &m.mail))
        .collect();
    if visible.is_empty() {
        return Ok(Vec::new());
    }
    let known: BTreeSet<_> = orders.iter().map(|o| o.key.as_str()).collect();
    let mut docs = BTreeMap::<String, FinanceDocument>::new();
    let rows = tx.query(
        &format!(
            "SELECT m.id,m.finance_documents,
                ARRAY(SELECT l.order_key FROM pilot.order_links l WHERE l.message_id=m.id ORDER BY order_key),
                e.manual_keys IS NOT NULL
             FROM ({DOCUMENT_SOURCES}) m LEFT JOIN pilot.order_evidence e ON e.message_id=m.id
             ORDER BY m.sent_at,m.id"
        ),
        &[],
    )?;
    for row in rows {
        let Some(&m) = visible.get(row.get::<_, &str>(0)) else {
            continue;
        };
        let evidence: Vec<Evidence> = serde_json::from_value(row.get(1))?;
        let links: Vec<String> = row.get(2);
        let manual: bool = row.get(3);
        for (index, d) in evidence.into_iter().enumerate() {
            let issuer = if d.issuer.is_empty() {
                issuer_name(&m.from)
            } else {
                d.issuer
            };
            // Without a strong document identity, equal amounts or order
            // numbers alone must never collapse two invoices into one.
            let key = if !d.number.is_empty() && !issuer.is_empty() {
                digest(&(
                    &d.kind,
                    issuer.to_lowercase(),
                    &d.number,
                    mail::mailbox(&m.from),
                ))?
            } else {
                digest(&(&m.id, index))?
            };
            let doc = docs.entry(key.clone()).or_insert_with(|| FinanceDocument {
                key,
                kind: d.kind,
                issuer,
                number: d.number,
                date: chrono::DateTime::from_timestamp(m.timestamp, 0)
                    .map(|t| t.date_naive().to_string())
                    .unwrap_or_default(),
                ..Default::default()
            });
            if !doc.messages.contains(&m.id) {
                doc.messages.push(m.id.clone());
            }
            if !d.date.is_empty() {
                doc.date = d.date;
            }
            if !d.total.is_empty() {
                doc.total = d.total;
            }
            if !d.payment.is_empty() {
                doc.payment = d.payment;
            }
            if d.pay_by.is_some() {
                doc.pay_by = d.pay_by;
            }
            if doc.payment == "paid" {
                doc.pay_by = None;
            }
            let keys = if manual || d.references.is_empty() {
                &links
            } else {
                &d.references
            };
            for k in keys {
                if known.contains(k.as_str()) && !doc.orders.contains(k) {
                    doc.orders.push(k.clone());
                }
            }
        }
    }
    let mut documents: Vec<_> = docs.into_values().collect();
    documents.sort_by(|a, b| b.date.cmp(&a.date).then_with(|| a.key.cmp(&b.key)));
    Ok(documents)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn recognize_documents_without_treating_every_mention_as_evidence() {
        for s in [
            "Your ChatGPT invoice for expensing",
            "Ihre Rechnung 2026",
            "Rechnungsnummer 245-372",
            "Rechnung #ACME-100",
        ] {
            assert_eq!(subject_kind(s), Some("invoice"), "{s}");
        }
        for s in [
            "Your receipt from Example",
            "Beleg für Ihre Zahlung an Demo",
            "Ihre Quittung",
        ] {
            assert_eq!(subject_kind(s), Some("receipt"), "{s}");
        }
        for s in [
            "AW: Ihre Rechnung",
            "Please send an invoice?",
            "Your order shipped",
            "Payment reminder",
            "Rechnungskorrektur",
            "Receipt of your message",
            "Example invoice",
            "Invoice settings changed",
        ] {
            assert_eq!(subject_kind(s), None, "{s}");
        }
        assert_eq!(fallback("invoice", "Invoice #ACME-100").number, "ACME-100");
    }
}
