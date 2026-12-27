//! A row represents an invoice or receipt. Order references are optional.
use super::*;

pub(super) const FILTERS: &[&str] = &["all", "invoices", "receipts", "with-order", "standalone"];

pub(super) fn visible(doc: &FinanceDocument, filter: &str) -> bool {
    match filter {
        "invoices" => doc.kind == "invoice",
        "receipts" => doc.kind == "receipt",
        "with-order" => !doc.orders.is_empty(),
        "standalone" => doc.orders.is_empty(),
        _ => true,
    }
}

fn kind(doc: &FinanceDocument) -> &'static str {
    match doc.kind.as_str() {
        "invoice" => "Invoice",
        "receipt" => "Receipt",
        _ => "Document",
    }
}

// Older imports may identify a document only by its subject. Leave any
// unknown amount or payment status distinct from a zero balance or payment.
fn value(field: &str) -> &str {
    if field.is_empty() { "—" } else { field }
}

pub(super) fn table_line(doc: Option<&FinanceDocument>, width: usize) -> Line<'static> {
    let empty = FinanceDocument::default();
    let d = doc.unwrap_or(&empty);
    let mut issuer = d.issuer.clone();
    if width < 72 && !d.number.is_empty() {
        issuer.push_str("  ");
        issuer.push_str(&d.number);
    }
    columns(
        width,
        doc.is_some(),
        Line::default(),
        [
            ("Date", d.date.clone(), 42, 12),
            ("Issuer", issuer, 0, 0),
            ("Type", kind(d).into(), 24, 10),
            ("Reference", value(&d.number).into(), 72, 16),
            ("Amount", value(&d.total).into(), 54, 15),
            ("Payment", value(&d.payment).into(), 84, 11),
            ("Pay by", d.pay_by.clone().unwrap_or_default(), 122, 12),
            ("Order", d.orders.join(", "), 104, 18),
            ("Mail", d.messages.len().to_string(), 130, 5),
        ],
    )
}

pub(super) fn details(doc: &FinanceDocument) -> Vec<Line<'static>> {
    let mut lines = vec![
        Line::from(vec![
            kind(doc).fg(theme::KEY),
            format!("  {}", clean(&doc.number)).bold(),
        ]),
        header("Issuer", &doc.issuer),
        header("Date", &doc.date),
        header("Amount", value(&doc.total)),
        header("Payment", value(&doc.payment)),
    ];
    if let Some(date) = &doc.pay_by {
        lines.push(header("Pay by", date));
    }
    if doc.orders.is_empty() {
        lines.push(header("Order", "Standalone"));
    } else {
        lines.push(header("Order", &doc.orders.join(", ")));
    }
    lines
}
