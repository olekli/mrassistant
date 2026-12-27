//! Repeatable Maildir fixtures. All examples go through the normal route,
//! extraction, reconciliation and invoice storage path.
use super::mail::install_message;
use crate::contexts::Layout;
use anyhow::Result;
use base64::{Engine, engine::general_purpose::STANDARD};
use chrono::{Days, NaiveDate};
use std::fmt::Write;
use std::path::Path;

// A small, valid, one-page PDF. The content is fixed synthetic text.
fn invoice() -> String {
    let stream = "BT /F1 18 Tf 50 770 Td (Bergsport - Invoice INV-2481) Tj 0 -35 Td (BS-2481    229.80 EUR    Paid) Tj ET\n";
    let mut pdf = String::from("%PDF-1.4\n");
    let mut offsets = String::new();
    for (i,obj) in [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        &format!("<< /Length {} >>\nstream\n{stream}endstream",stream.len()),
    ].iter().enumerate() {
        writeln!(offsets,"{:010} 00000 n ",pdf.len()).unwrap();
        writeln!(pdf,"{} 0 obj\n{obj}\nendobj",i+1).unwrap();
    }
    let start = pdf.len();
    writeln!(pdf,"xref\n0 6\n0000000000 65535 f \n{offsets}trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF").unwrap();
    STANDARD
        .encode(pdf)
        .as_bytes()
        .chunks(76)
        .map(|s| std::str::from_utf8(s).unwrap())
        .collect::<Vec<_>>()
        .join("\n")
}

pub(super) fn install(dir: &Path, layout: &Layout) -> Result<Vec<String>> {
    // Derive dates once, so the trial opens with a real reminder and a
    // delivery today, while a later import cannot restart a return window.
    let anchor = dir.join("order-samples.day");
    if !anchor.try_exists()? {
        let day = std::process::Command::new("date")
            .env("TZ", "Europe/Berlin")
            .arg("+%F")
            .output()?;
        anyhow::ensure!(
            day.status.success(),
            "Cannot determine Berlin date for order samples"
        );
        let day: NaiveDate = std::str::from_utf8(&day.stdout)?.trim().parse()?;
        std::fs::write(&anchor, day.to_string())?;
    }
    let today: NaiveDate = std::fs::read_to_string(anchor)?.trim().parse()?;
    let date = |days: i32| {
        if days < 0 {
            today - Days::new(days.unsigned_abs().into())
        } else {
            today + Days::new(days as u64)
        }
    };
    let items = [
        (
            "boots",
            -15,
            "Bergsport",
            "Two items confirmed",
            String::from(
                "We received your order for the hiking trip.\nOrder: BS-2481\nMerchant: Bergsport\nItem: Hiking boots | 149.90 EUR\nItem: Rain jacket | 79.90 EUR\nTotal: 229.80 EUR\nDelivery: ordered\nPayment: paid",
            ),
        ),
        (
            "parcel",
            -14,
            "Alpine Parcel",
            "Your parcel is on its way",
            format!(
                "We have collected both items.\nOrder: BS-2481\nDelivery: shipped\nExpected: {}",
                date(-12)
            ),
        ),
        (
            "receipt",
            -13,
            "Bergsport",
            "Invoice INV-2481",
            String::from(
                "Your paid invoice is attached.\nOrder: BS-2481\nInvoice: INV-2481\nPayment: paid",
            ),
        ),
        (
            "arrival",
            -12,
            "Alpine Parcel",
            "Parcel delivered",
            format!(
                "The courier handed over the package at reception.\nOrder: BS-2481\nDelivery: delivered\nReceived: {}\nReturn period: 14",
                date(-12)
            ),
        ),
        (
            "support",
            -2,
            "Bergsport",
            "Hiking boots fitting",
            String::from(
                "Would you like an exchange for a different size?\nOrder: BS-2481\nItem: Hiking boots\nReturn instructions: Register online, print the prepaid DHL label and keep the drop-off receipt.",
            ),
        ),
        (
            "books",
            -4,
            "Atlas Books",
            "Your books have shipped",
            format!(
                "The package is due today.\nMerchant: Atlas Books\nOrder: AT-507\nItem: Coastal paths | 24.00 EUR\nTotal: 24.00 EUR\nDelivery: shipped\nExpected: {today}\nPayment: paid"
            ),
        ),
        (
            "lamp",
            -6,
            "Klarlicht",
            "Payment required",
            format!(
                "Please pay using the reference below.\nMerchant: Klarlicht\nOrder: KL-909\nItem: Desk lamp | 58.00 EUR\nTotal: 58.00 EUR\nDelivery: delivered\nReceived: {}\nPayment: due\nPay by: {}\nReturn by: {}",
                date(-4),
                date(4),
                date(25)
            ),
        ),
        (
            "cable",
            -20,
            "Edison",
            "Cable order confirmed",
            String::from(
                "Thank you for your purchase.\nMerchant: Edison\nOrder: ED-218\nItem: USB-C cable | 18.00 EUR\nTotal: 18.00 EUR\nDelivery: delivered\nPayment: paid",
            ),
        ),
        (
            "return",
            -8,
            "Edison",
            "Parcel received at warehouse",
            format!(
                "We have received the cable and will refund your card.\nOrder: ED-218\nReturn: returned\nRefund: pending\nRefund by: {}",
                date(-1)
            ),
        ),
        (
            "paper",
            -40,
            "Juniper Paper",
            "Stationery delivered",
            format!(
                "Your stationery arrived at the office.\nMerchant: Juniper Paper\nOrder: JP-422\nItem: Sketchbook | 15.00 EUR\nTotal: 15.00 EUR\nDelivery: delivered\nReceived: {}\nPayment: paid\nReturn: keep",
                date(-40)
            ),
        ),
        (
            "unmatched",
            -1,
            "Atlas Books",
            "Collection point changed",
            String::from(
                "The parcel can be collected at the corner shop. We cannot confirm which order this concerns.",
            ),
        ),
    ];
    let mut ids = Vec::new();
    for (slug, days, sender, subject, body) in items {
        let id = format!("orders-{slug}@pilot.example");
        let timestamp = date(days)
            .and_hms_opt(9, 0, 0)
            .unwrap()
            .and_utc()
            .to_rfc2822();
        let mut raw = format!(
            "From: {sender} <{}@merchant.example>\nTo: Orders <bestellungen@example.test>\nSubject: {subject}\nDate: {timestamp}\nMessage-ID: <{id}>\nMIME-Version: 1.0\n",
            sender.replace(' ', "").to_lowercase()
        );
        if slug == "receipt" {
            raw.push_str(
                "Content-Type: multipart/mixed; boundary=pilot-invoice\n\n--pilot-invoice\n",
            );
        }
        writeln!(
            raw,
            "Content-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n{body}"
        )
        .unwrap();
        if slug == "receipt" {
            writeln!(raw,"--pilot-invoice\nContent-Type: application/pdf; name=\"INV-2481.pdf\"\nContent-Disposition: attachment; filename=\"INV-2481.pdf\"\nContent-Transfer-Encoding: base64\n\n{}\n--pilot-invoice--",invoice()).unwrap();
        }
        let name = if matches!(slug, "boots" | "paper" | "cable") {
            format!("cur/{id}:2,S")
        } else {
            format!("new/{id}")
        };
        install_message(layout, &name, raw.as_bytes())?;
        ids.push(id);
    }
    Ok(ids)
}
