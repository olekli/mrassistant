//! Orders and financial documents share table navigation and correspondence.
//! Each ledger remembers its own selection and filter across context changes.
use super::super::{Association, FinanceDocument, Order, OrderItem, Unresolved};
use super::*;
use std::collections::HashSet;

mod finance;

const ORDER_FILTERS: &[&str] = &[
    "orders",
    "all",
    "active",
    "attention",
    "delivery",
    "today",
    "returnable",
    "returns",
    "refunds",
    "payments",
    "invoices",
    "unmatched",
    "pending",
    "archived",
];

#[derive(Default)]
struct Cursor {
    key: String,
    item: Option<usize>,
    filter: &'static str,
}

pub(super) struct State {
    orders: Cursor,
    documents: Cursor,
    expanded: HashSet<String>,
}

impl Default for State {
    fn default() -> Self {
        Self {
            orders: Cursor {
                filter: "orders",
                ..Default::default()
            },
            documents: Cursor {
                filter: "all",
                ..Default::default()
            },
            expanded: HashSet::new(),
        }
    }
}

fn visible(order: &Order, filter: &str, today: &str) -> bool {
    match filter {
        "active" => order.active,
        "attention" => !order.attention.is_empty(),
        "delivery" => matches!(order.delivery.as_str(), "ordered" | "shipped" | "partial"),
        "today" => order.items.iter().any(|i| i.arrives_on(today)),
        "returnable" => order
            .items
            .iter()
            .any(|i| i.status == "open" && i.return_by.is_some()),
        "returns" => order
            .items
            .iter()
            .any(|i| matches!(i.status.as_str(), "registered" | "returned")),
        "refunds" => matches!(order.refund.as_str(), "pending" | "partial" | "disputed"),
        "payments" => matches!(order.payment.as_str(), "pending" | "due" | "failed"),
        "invoices" => !order.invoices.is_empty(),
        "unmatched" | "pending" | "archived" => false,
        _ => true,
    }
}

impl Association {
    fn label(self) -> &'static str {
        match self {
            Self::Pending => "Pending",
            Self::Archived => "Archived",
            Self::Unmatched => "Unmatched",
            Self::Handled => "Reviewed",
        }
    }
}

#[derive(Clone, Copy)]
enum Row<'a> {
    Order(&'a Order, Option<usize>),
    Unmatched(&'a Unresolved),
    Document(&'a FinanceDocument),
}

impl Row<'_> {
    fn selected(self, state: &Cursor) -> bool {
        match self {
            Self::Document(d) => state.key.strip_prefix("document/") == Some(d.key.as_str()),
            Self::Order(o, i) => {
                state.key.strip_prefix("order/") == Some(o.key.as_str()) && state.item == i
            }
            Self::Unmatched(u) => {
                state.key.strip_prefix("unmatched/") == Some(u.message_id.as_str())
            }
        }
    }

    fn cursor(self) -> (String, Option<usize>) {
        match self {
            Self::Document(d) => (format!("document/{}", d.key), None),
            Self::Order(o, i) => (format!("order/{}", o.key), i),
            Self::Unmatched(u) => (format!("unmatched/{}", u.message_id), None),
        }
    }

    fn matches(self, app: &App, query: &str) -> bool {
        let contains = |s: &String| s.to_lowercase().contains(query);
        match self {
            Self::Document(d) => [&d.kind, &d.issuer, &d.number, &d.date, &d.total, &d.payment]
                .into_iter()
                .chain(&d.pay_by)
                .chain(&d.orders)
                .any(contains),
            Self::Order(o, None) => [
                &o.key,
                &o.merchant,
                &o.amount,
                &o.delivery,
                &o.payment,
                &o.refund,
                &o.instructions,
            ]
            .into_iter()
            .chain(&o.attention)
            .chain(&o.expected)
            .chain(&o.pay_by)
            .chain(&o.refund_by)
            .any(contains),
            Self::Order(o, Some(i)) => {
                let item = &o.items[i];
                [
                    &item.name,
                    &item.amount,
                    &item.delivery,
                    &item.street,
                    &item.status,
                ]
                .into_iter()
                .chain(&item.expected)
                .chain(&item.received)
                .chain(&item.return_by)
                .any(contains)
            }
            Self::Unmatched(u) => {
                contains(&u.reason)
                    || app.state.messages.iter().any(|m| {
                        m.mail.id == u.message_id
                            && [&m.mail.from, &m.mail.subject, &m.mail.summary]
                                .into_iter()
                                .any(contains)
                    })
            }
        }
    }
}

impl App {
    pub(super) fn finance_context(&self) -> bool {
        self.policy().ledger.as_deref() == Some("invoices")
    }

    pub(super) fn ledger_count(&self) -> usize {
        if self.finance_context() {
            self.state.ledger.documents.len()
        } else {
            self.state.ledger.attention_count()
        }
    }

    pub(super) fn ledger_filters(&self) -> &'static [&'static str] {
        if self.finance_context() {
            finance::FILTERS
        } else {
            ORDER_FILTERS
        }
    }

    fn ledger_cursor(&self) -> &Cursor {
        if self.finance_context() {
            &self.ledger.documents
        } else {
            &self.ledger.orders
        }
    }

    fn ledger_cursor_mut(&mut self) -> &mut Cursor {
        if self.finance_context() {
            &mut self.ledger.documents
        } else {
            &mut self.ledger.orders
        }
    }

    pub(super) fn ledger_filter(&self) -> &'static str {
        self.ledger_cursor().filter
    }

    pub(super) fn ledger_key(&self) -> &str {
        &self.ledger_cursor().key
    }

    fn selected_document(&self) -> Option<&FinanceDocument> {
        let key = self.ledger_key().strip_prefix("document/")?;
        self.state
            .ledger
            .documents
            .iter()
            .find(|doc| doc.key == key)
    }

    pub(super) fn selected_order(&self) -> Option<&Order> {
        let key = self.ledger_key().strip_prefix("order/")?;
        self.state.ledger.orders.iter().find(|o| o.key == key)
    }

    pub(super) fn ledger_mail_filter(&self) -> impl Fn(&Message) -> bool + '_ {
        let unmatched = self.ledger_key().strip_prefix("unmatched/");
        let order = self.selected_order();
        let document = self.selected_document();
        move |m| {
            if m.reply.is_some() || m.ignored {
                return false;
            }
            if self.finance_context() {
                // A selected invoice may reference a message filed under
                // another context. This exception is local to its ledger.
                return !m.excluded_contexts.iter().any(|c| c == self.context())
                    && document.is_some_and(|d| d.messages.contains(&m.mail.id));
            }
            m.in_context(self.context())
                && (unmatched == Some(m.mail.id.as_str())
                    || order.is_some_and(|o| o.messages.contains(&m.mail.id)))
        }
    }

    pub(super) fn ledger_messages(&self) -> Vec<&Message> {
        let belongs = self.ledger_mail_filter();
        let mut messages: Vec<_> = self.state.messages.iter().filter(|m| belongs(m)).collect();
        messages.sort_by_key(|m| m.mail.timestamp);
        messages
    }

    fn ledger_rows(&self, unfold: bool) -> Vec<Row<'_>> {
        let filter = self.ledger_filter();
        if self.finance_context() {
            return self
                .state
                .ledger
                .documents
                .iter()
                .filter(|doc| finance::visible(doc, filter))
                .map(Row::Document)
                .collect();
        }
        let mut rows = Vec::new();
        // Keep individual messages out of the default purchase list. The
        // combined view retains the old order for browsing correspondence.
        for attention in [true, false] {
            for o in &self.state.ledger.orders {
                if o.attention.is_empty() == attention
                    || !visible(o, filter, &self.state.planning.today)
                {
                    continue;
                }
                rows.push(Row::Order(o, None));
                if unfold || self.ledger.expanded.contains(&o.key) {
                    rows.extend((0..o.items.len()).map(|i| Row::Order(o, Some(i))));
                }
            }
            rows.extend(
                self.state
                    .ledger
                    .unresolved
                    .iter()
                    .filter(|entry| {
                        let needs_review = entry.state == Association::Unmatched;
                        needs_review == attention
                            && (filter == "all" || entry.state.label().eq_ignore_ascii_case(filter))
                    })
                    .map(Row::Unmatched),
            );
        }
        rows
    }

    pub(super) fn step_ledger(&mut self, delta: isize) {
        let rows = self.ledger_rows(false);
        let current = rows
            .iter()
            .position(|row| row.selected(self.ledger_cursor()))
            .unwrap_or_default();
        let delta = if self.focus_mail { 0 } else { delta };
        let pos = current
            .saturating_add_signed(delta)
            .min(rows.len().saturating_sub(1));
        let target = rows.get(pos).map(|row| row.cursor()).unwrap_or_default();
        let cursor = self.ledger_cursor_mut();
        (cursor.key, cursor.item) = target;
    }

    pub(super) fn open_order(&mut self, key: &str) {
        self.ledger.orders.key = format!("order/{key}");
        self.ledger.orders.item = None;
        if self
            .selected_order()
            .is_some_and(|o| !visible(o, self.ledger.orders.filter, &self.state.planning.today))
        {
            self.ledger.orders.filter = "orders";
        }
        self.scroll = 0;
    }

    pub(super) fn open_ledger_message(&mut self, id: &str) {
        let ledger = &self.state.ledger;
        let linked = |ids: &[String]| ids.iter().any(|source| source == id);
        // A combined invoice belongs to several orders. Preserve the active
        // row when coming back from the archive or linked task.
        if self.finance_context() {
            if !self
                .selected_document()
                .is_some_and(|doc| linked(&doc.messages))
            {
                let Some(doc) = ledger.documents.iter().find(|doc| linked(&doc.messages)) else {
                    return;
                };
                self.ledger.documents.key = format!("document/{}", doc.key);
                if !finance::visible(doc, self.ledger.documents.filter) {
                    self.ledger.documents.filter = "all";
                }
            }
        } else if !self.selected_order().is_some_and(|o| linked(&o.messages)) {
            if let Some(o) = ledger.orders.iter().find(|o| linked(&o.messages)) {
                self.open_order(&o.key.clone());
            } else if let Some(u) = ledger.unresolved.iter().find(|u| u.message_id == id) {
                self.ledger.orders.key = format!("unmatched/{id}");
                self.ledger.orders.item = None;
                if self.ledger.orders.filter != "all" {
                    self.ledger.orders.filter = match u.state {
                        Association::Unmatched => "unmatched",
                        Association::Pending => "pending",
                        Association::Archived => "archived",
                        Association::Handled => "all",
                    };
                }
            } else {
                return;
            }
        }
        self.mail_by_parent
            .insert(self.ledger_key().to_owned(), id.to_owned());
    }

    pub(super) fn fold_orders(&mut self, ch: char) {
        match ch {
            'M' => self.ledger.expanded.clear(),
            'R' => self
                .ledger
                .expanded
                .extend(self.state.ledger.orders.iter().map(|o| o.key.clone())),
            _ => {
                let Some(key) = self.ledger.orders.key.strip_prefix("order/") else {
                    return;
                };
                if ch == 'c' || (ch == 'a' && self.ledger.expanded.contains(key)) {
                    self.ledger.expanded.remove(key);
                } else {
                    self.ledger.expanded.insert(key.into());
                }
            }
        }
        if !self
            .ledger
            .orders
            .key
            .strip_prefix("order/")
            .is_some_and(|key| self.ledger.expanded.contains(key))
        {
            self.ledger.orders.item = None;
        }
        self.scroll = 0;
    }

    pub(super) fn set_ledger_filter(&mut self, filter: &str) -> Result<()> {
        let filters = self.ledger_filters();
        self.ledger_cursor_mut().filter = filters
            .iter()
            .copied()
            .find(|name| name.eq_ignore_ascii_case(filter.trim()))
            .ok_or_else(|| anyhow::anyhow!("Choose a filter · {}", filters.join("  ")))?;
        self.focus_mail = false;
        self.detail = false;
        self.scroll = 0;
        self.step_ledger(0);
        Ok(())
    }

    // Search all purchases and documents independently of the visible filter.
    // As in the list search, a matching parent stands for all its items.
    pub(super) fn ledger_matches(
        &self,
        ledger: Option<&str>,
        query: &str,
    ) -> Vec<(String, Option<usize>, String, String)> {
        let mut hits = Vec::new();
        match ledger {
            Some("invoices") => {
                for d in &self.state.ledger.documents {
                    let row = Row::Document(d);
                    if row.matches(self, query) {
                        hits.push((
                            row.cursor().0,
                            None,
                            format!("{} · {}", d.issuer, d.kind),
                            d.number.clone(),
                        ));
                    }
                }
            }
            Some("orders") => {
                for order in &self.state.ledger.orders {
                    let row = Row::Order(order, None);
                    if row.matches(self, query) {
                        hits.push((
                            row.cursor().0,
                            None,
                            order.merchant.clone(),
                            order.key.clone(),
                        ));
                    } else {
                        for (i, item) in order.items.iter().enumerate() {
                            if Row::Order(order, Some(i)).matches(self, query) {
                                hits.push((
                                    row.cursor().0,
                                    Some(i),
                                    item.name.clone(),
                                    order.key.clone(),
                                ));
                            }
                        }
                    }
                }
            }
            _ => (),
        }
        hits
    }

    pub(super) fn reveal_ledger_row(&mut self, key: String, item: Option<usize>) {
        if let Some(parent) = key.strip_prefix("order/")
            && item.is_some()
        {
            self.ledger.expanded.insert(parent.into());
        }
        let cursor = self.ledger_cursor_mut();
        (cursor.key, cursor.item) = (key, item);
        if !self
            .ledger_rows(false)
            .iter()
            .any(|row| row.selected(self.ledger_cursor()))
        {
            self.ledger_cursor_mut().filter = if self.finance_context() {
                "all"
            } else {
                "orders"
            };
        }
    }

    pub(super) fn search_ledger(
        &mut self,
        query: &str,
        reverse: bool,
        count: usize,
        first: bool,
    ) -> Result<()> {
        ensure!(!query.is_empty(), "Use / to search the ledger");
        let query = query.to_lowercase();
        let rows = self.ledger_rows(true);
        // A merchant often appears on every line of an order. Prefer the
        // order itself and keep n/N moving through the list in display order.
        let mut hits = Vec::new();
        let mut parent_matches = false;
        let mut first_merchant = None;
        let mut exact_key = None;
        for (i, &row) in rows.iter().enumerate() {
            if matches!(row, Row::Order(_, Some(_))) && parent_matches {
                continue;
            }
            let matched = row.matches(self, &query);
            if let Row::Document(d) = row
                && d.number.to_lowercase() == query
            {
                exact_key.get_or_insert(hits.len());
            }
            if let Row::Order(order, None) = row {
                parent_matches = matched;
                if order.key.eq_ignore_ascii_case(&query) {
                    exact_key = Some(hits.len());
                }
                if order.merchant.to_lowercase().contains(&query) {
                    first_merchant.get_or_insert(hits.len());
                }
            }
            if matched {
                hits.push(i);
            }
        }
        let position = if first {
            None
        } else {
            rows.iter()
                .position(|row| row.selected(self.ledger_cursor()))
        };
        let index = match exact_key.or(first_merchant) {
            Some(index) if first => index,
            _ => vim::next_match(&hits, position, reverse, count)?,
        };
        let (key, item) = rows[hits[index]].cursor();
        self.reveal_ledger_row(key, item);
        self.notice = format!("Match {} of {}", index + 1, hits.len());
        if hits.len() > 1 {
            self.notice.push_str(" · n/N next/previous");
        }
        self.scroll = 0;
        Ok(())
    }
}

// Each field reserves a fixed number of cells including its right gutter.
// The item label takes the rest. Reuse this layout for the heading, item
// rows and unresolved messages so wide characters cannot shift columns.
fn table_line(app: &App, row: Option<Row<'_>>, width: usize) -> Line<'static> {
    let mut flag = " ";
    let mut tree = "  ";
    let mut key = String::new();
    let mut merchant = String::new();
    let mut label = String::new();
    let mut amount = String::new();
    let mut delivery = String::new();
    let mut payment = String::new();
    let mut deadline = String::new();
    let mut refund = String::new();
    let mut invoice = String::new();
    let mut mail = String::new();
    match row {
        Some(Row::Document(doc)) => return finance::table_line(Some(doc), width),
        None if app.finance_context() => return finance::table_line(None, width),
        Some(Row::Order(order, child)) => {
            if let Some(i) = child {
                let item = &order.items[i];
                tree = if i + 1 == order.items.len() {
                    "└─"
                } else {
                    "├─"
                };
                label = item.name.clone();
                amount = item.amount.clone();
                delivery = item.delivery.clone();
                deadline = return_date(item);
            } else {
                if !order.attention.is_empty() {
                    flag = "!";
                }
                if !order.items.is_empty() {
                    tree = if app.ledger.expanded.contains(&order.key) {
                        "▾ "
                    } else {
                        "▸ "
                    };
                }
                key = order.key.clone();
                merchant = order.merchant.clone();
                label = match order.items.as_slice() {
                    [] => String::new(),
                    [item] => item.name.clone(),
                    items => format!("{} items", items.len()),
                };
                amount = order.amount.clone();
                delivery = order.delivery.clone();
                payment = order.payment.clone();
                refund = order.refund.clone();
                if let Some(item) = order
                    .items
                    .iter()
                    .filter(|i| i.status == "open" && i.return_by.is_some())
                    .min_by_key(|i| &i.return_by)
                {
                    deadline = return_date(item);
                }
                if !order.invoices.is_empty() {
                    invoice = "✓".into();
                }
                mail = order.messages.len().to_string();
            }
        }
        Some(Row::Unmatched(u)) => {
            if u.state == Association::Unmatched {
                flag = "!";
            }
            key = u.state.label().into();
            if let Some(m) = app
                .state
                .messages
                .iter()
                .find(|m| m.mail.id == u.message_id)
            {
                merchant = index::sender(&m.mail.from);
                label = m.mail.subject.clone();
            }
            mail = "1".into();
        }
        None => (),
    }
    if width < 122 && !merchant.is_empty() {
        label = format!("{merchant}  {label}");
    }
    if width < 58 && !key.is_empty() {
        label = format!("{key}  {label}");
    }
    let fields = [
        ("Order", key, 58, 13),
        ("Merchant", merchant, 122, 18),
        (
            if width < 122 {
                "Merchant / item"
            } else {
                "Item"
            },
            label,
            0,
            0,
        ),
        ("Amount", amount, 76, 14),
        ("Delivery", delivery, 42, 12),
        ("Payment", payment, 91, 11),
        ("Return by", deadline, 58, 13),
        ("Refund", refund, 106, 11),
        ("Inv", invoice, 83, 5),
        ("Mail", mail, 27, 5),
    ];
    let prefix = Line::from(vec![
        flag.fg(theme::ERROR),
        " ".into(),
        tree.fg(theme::LABEL),
    ]);
    columns(width, row.is_some(), prefix, fields)
}

fn columns<const N: usize>(
    width: usize,
    data: bool,
    mut line: Line<'static>,
    fields: [(&str, String, usize, usize); N],
) -> Line<'static> {
    let fixed: usize = line.width()
        + fields
            .iter()
            .filter(|(_, _, min, _)| width >= *min)
            .map(|(_, _, _, n)| n)
            .sum::<usize>();
    for (heading, value, min, size) in fields {
        if width < min {
            continue;
        }
        let size = if size == 0 {
            width.saturating_sub(fixed)
        } else {
            size
        };
        let text = if data { clean(&value) } else { heading.into() };
        let right = heading == "Amount";
        let part = clip(&text, size.saturating_sub(if right { 2 } else { 1 }));
        let pad = size - part.width();
        if right {
            line.push_span(format!("{}{part}  ", " ".repeat(pad - 2)));
        } else {
            line.push_span(format!("{part}{}", " ".repeat(pad)));
        }
    }
    if data {
        line
    } else {
        line.fg(theme::LABEL).bold()
    }
}

fn return_date(item: &OrderItem) -> String {
    match &item.return_by {
        Some(date) if item.estimated => format!("~{date}"),
        Some(date) => date.clone(),
        None => String::new(),
    }
}

fn dated(status: &str, date: Option<&str>) -> String {
    match date {
        Some(date) => format!("{status}  ·  {date}"),
        None if status.is_empty() => "—".into(),
        None => status.into(),
    }
}

impl App {
    pub(super) fn ledger_lines(&self, _area: Rect) -> Vec<Line<'static>> {
        if self.finance_context() {
            return self
                .selected_document()
                .map(finance::details)
                .unwrap_or_default();
        }
        let Some(o) = self.selected_order() else {
            if let Some(u) = self.state.ledger.unresolved.iter().find(|u| {
                self.ledger_key().strip_prefix("unmatched/") == Some(u.message_id.as_str())
            }) {
                return vec![
                    if u.state == Association::Unmatched {
                        "Unmatched message".fg(theme::ERROR).into()
                    } else {
                        format!("{} message", u.state.label())
                            .fg(theme::LABEL)
                            .into()
                    },
                    clean(&u.reason).into(),
                    Line::default(),
                    "Use :link-order or :wrong-context".into(),
                ];
            }
            return Vec::new();
        };
        let item = self.ledger.orders.item.and_then(|i| o.items.get(i));
        let mut lines = vec![Line::from(vec![
            format!("[{}]", clean(&o.key)).fg(theme::KEY),
            format!("  {}", clean(&o.merchant)).bold(),
            format!("  {}", clean(&o.amount)).into(),
        ])];
        for reason in &o.attention {
            lines.push(format!("! {}", clean(reason)).fg(theme::ERROR).into());
        }
        let single = item.or(match o.items.as_slice() {
            [only] => Some(only),
            _ => None,
        });
        let shown = single.map_or(o.items.as_slice(), std::slice::from_ref);
        for i in shown
            .iter()
            .filter(|i| i.arrives_on(&self.state.planning.today))
        {
            lines.push(header(
                "Today",
                &format!("{}  ·  {}", i.name, i.destination()),
            ));
        }
        if let Some(i) = single {
            lines.push(header("Item", &format!("{}  {}", i.name, i.amount)));
            lines.push(header(
                "Delivery",
                &dated(&i.delivery, i.received.as_deref().or(i.expected.as_deref())),
            ));
            if !i.street.is_empty() && !i.arrives_on(&self.state.planning.today) {
                lines.push(header("Street", &i.street));
            }
        } else {
            lines.push(header(
                "Delivery",
                &dated(&o.delivery, o.expected.as_deref()),
            ));
        }
        lines.push(header("Payment", &dated(&o.payment, o.pay_by.as_deref())));
        if !o.refund.is_empty() {
            lines.push(header("Refund", &dated(&o.refund, o.refund_by.as_deref())));
        }
        for i in shown {
            let mut details = Vec::new();
            if single.is_none() {
                details.push(i.name.as_str());
            }
            if !i.status.is_empty() {
                details.push(&i.status);
            }
            if let Some(date) = &i.return_by {
                details.push(date);
                if i.estimated {
                    details.push("estimated");
                }
            }
            if !details.is_empty() {
                lines.push(header(
                    if i.status.is_empty() && i.return_by.is_none() {
                        "Item"
                    } else {
                        "Return"
                    },
                    &details.join("  ·  "),
                ));
            }
        }
        if !o.instructions.is_empty() {
            lines.push(header("How to", &o.instructions));
        }
        let messages = self.ledger_messages();
        for m in &messages {
            if o.invoices.contains(&m.mail.id) {
                let document = if m.mail.invoice_files.is_empty() {
                    m.mail.subject.clone()
                } else {
                    format!(
                        "{}  ·  :invoice",
                        m.mail
                            .invoice_files
                            .iter()
                            .map(|d| d.name.as_str())
                            .collect::<Vec<_>>()
                            .join(", ")
                    )
                };
                lines.push(header("Invoice", &document));
            }
        }
        for task in self
            .state
            .todos
            .iter()
            .filter(|t| messages.iter().any(|m| m.issue.as_ref() == Some(&t.key)))
        {
            lines.push(header("Task", &format!("{}  {}", task.key, task.title)));
        }
        lines
    }

    pub(super) fn draw_ledger(&self, frame: &mut Frame, area: Rect) {
        let rows = self.ledger_rows(false);
        let pos = rows
            .iter()
            .position(|row| row.selected(self.ledger_cursor()));
        let wide = area.width >= 106 && !self.detail;
        let height = if self.detail || (!wide && self.focus_mail) {
            0
        } else {
            render::index_rows(rows.len(), area.height, area.height / 4, 5)
        };
        let header = u16::from(height > 0 && area.height >= 8);
        let gap = u16::from(height > 0 && rows.len() >= height as usize);
        let [title, list, _, status, body] = Layout::vertical([
            Constraint::Length(header),
            Constraint::Length(height),
            Constraint::Length(gap),
            Constraint::Length(1),
            Constraint::Min(0),
        ])
        .areas(area);
        let title_text = if self.finance_context() {
            "Documents"
        } else {
            "Orders"
        };
        self.status(frame, status, title_text, pos, rows.len());
        if height > 0 {
            let title = render::inset(title);
            frame.render_widget(table_line(self, None, title.width.into()), title);
            let height = usize::from(list.height);
            let start = (pos.unwrap_or_default() + 1)
                .saturating_sub(height)
                .min(rows.len());
            // Only format visible rows. As in the project tree, retain the
            // parent at the top when scrolling down a long list of items.
            let items = rows[start..]
                .iter()
                .take(height)
                .enumerate()
                .map(|(i, &row)| {
                    let row = match row {
                        Row::Order(o, Some(_)) if start > 0 && height >= 2 && i == 0 => {
                            Row::Order(o, None)
                        }
                        row => row,
                    };
                    table_line(self, Some(row), render::inset(list).width.into())
                });
            self.draw_index(
                frame,
                list,
                List::new(items),
                pos.map(|i| i.saturating_sub(start)),
                !self.focus_mail,
            );
        }
        let Some(index) = pos else {
            let hint = if self.finance_context() {
                if self.ledger_filter() == "all" {
                    "No invoices or receipts yet."
                } else {
                    "No matching documents. Use :filter all."
                }
            } else if self.ledger_filter() == "orders" && self.state.ledger.unmatched_count() > 0 {
                "No orders yet. Use :filter unmatched to review unlinked mail."
            } else if self.ledger_filter() == "all" {
                "No orders yet."
            } else {
                "No matching orders. Use :filter all."
            };
            frame.render_widget(Paragraph::new(hint), render::inset(render::below_bar(body)));
            return;
        };
        let key = match rows[index] {
            Row::Document(d) => {
                if d.number.is_empty() {
                    &d.issuer
                } else {
                    &d.number
                }
            }
            Row::Order(o, _) => &o.key,
            Row::Unmatched(u) => u.state.label(),
        };
        self.correspondence(frame, body, wide, key, |details| self.ledger_lines(details));
    }
}

#[cfg(test)]
mod tests {
    use super::super::{
        super::{FINANCE, ORDERS},
        display_tests::{reader, render_size},
    };
    use super::*;

    fn ledger() -> App {
        let mut app = reader();
        app.context_index = CONTEXTS.iter().position(|&name| name == ORDERS).unwrap();
        app.mode = Mode::Ledger;
        // Two orders share an invoice. One message is initially unassigned.
        let mut unmatched: Message =
            serde_json::from_value(serde_json::to_value(&app.state.messages[0]).unwrap()).unwrap();
        unmatched.mail.id = "unknown".into();
        unmatched.mail.subject = "Missing reference".into();
        app.state.messages.push(unmatched);
        for m in &mut app.state.messages {
            m.contexts = vec![ORDERS.into()];
            m.thread = m.mail.id.clone();
            m.issue = None;
        }
        app.state.ledger.orders = vec![
            Order {
                key: "PILOT-1".into(),
                merchant: "Druckerei".into(),
                messages: vec!["first".into(), "reply".into()],
                amount: "249.90 EUR".into(),
                delivery: "partial".into(),
                payment: "paid".into(),
                invoices: vec!["first".into()],
                items: vec![
                    OrderItem {
                        name: "紙の箱".into(),
                        status: "open".into(),
                        return_by: Some("2026-12-19".into()),
                        estimated: true,
                        ..Default::default()
                    },
                    OrderItem {
                        name: "Portfolio".into(),
                        delivery: "shipped".into(),
                        ..Default::default()
                    },
                ],
                attention: vec!["Return reminder".into()],
                ..Default::default()
            },
            Order {
                key: "B".into(),
                payment: "due".into(),
                messages: vec!["first".into()],
                invoices: vec!["first".into()],
                ..Default::default()
            },
        ];
        app.state.ledger.unresolved.push(Unresolved {
            message_id: "unknown".into(),
            reason: "No order number".into(),
            state: Association::Unmatched,
        });
        app.select(Path::new("/nonexistent-pilot"), 0);
        app
    }

    fn finance_ledger() -> App {
        let mut app = ledger();
        let policy = crate::prototype::policy::starter()
            .unwrap()
            .into_iter()
            .find(|p| p.name == FINANCE)
            .unwrap();
        app.state.policies.push(policy);
        for m in &mut app.state.messages {
            m.contexts.push(FINANCE.into());
        }
        app.state.ledger.documents = vec![
            FinanceDocument {
                key: "PILOT-1".into(),
                kind: "invoice".into(),
                issuer: "Druckerei".into(),
                number: "INV-49".into(),
                date: "2026-12-10".into(),
                total: "249.90 EUR".into(),
                payment: "due".into(),
                pay_by: Some("2026-12-28".into()),
                orders: vec!["PILOT-1".into(), "B".into()],
                messages: vec!["first".into(), "reply".into()],
            },
            FinanceDocument {
                key: "standalone".into(),
                kind: "receipt".into(),
                issuer: "Café 紙".into(),
                number: "RE-12".into(),
                date: "2026-12-09".into(),
                total: "2.50 EUR".into(),
                payment: "paid".into(),
                messages: vec!["unknown".into()],
                ..Default::default()
            },
        ];
        app.change_context(app.state.policies.len() - 1).unwrap();
        app.select(Path::new("/nonexistent-pilot"), 0);
        app
    }

    #[test]
    fn global_search_opens_a_receipt_hidden_by_the_invoices_filter() {
        let mut app = finance_ledger();
        let dir = Path::new("/nonexistent-pilot");
        app.set_ledger_filter("invoices").unwrap();
        app.change_context(0).unwrap();
        app.mode(Mode::Mail).unwrap();
        for ch in "//re-12".chars() {
            app.key(dir, Key::Char(ch).into()).unwrap();
        }
        app.key(dir, Key::Enter.into()).unwrap();
        assert_eq!(app.context(), FINANCE);
        assert_eq!(app.mode, Mode::Ledger);
        assert_eq!(app.ledger_filter(), "all");
        assert_eq!(app.selected_document().unwrap().number, "RE-12");
        assert_eq!(app.linked(), "unknown");
    }

    #[test]
    fn finance_lists_documents_and_searches_with_and_without_orders() {
        let mut app = finance_ledger();
        let dir = Path::new("/nonexistent-pilot");
        assert_eq!(app.ledger_count(), 2);
        assert_eq!(app.ledger_filter(), "all");
        assert_eq!(app.ledger_rows(false).len(), 2);
        for width in [24, 42, 54, 72, 84, 104, 122, 130, 145] {
            assert_eq!(table_line(&app, None, width).width(), width);
            for row in app.ledger_rows(false) {
                assert_eq!(table_line(&app, Some(row), width).width(), width);
            }
        }
        let screen = render_size(&app, 145, 40);
        let text: String = screen.content().iter().map(|c| c.symbol()).collect();
        for s in [
            "Issuer",
            "Druckerei",
            "Invoice",
            "INV-49",
            "249.90 EUR",
            "2026-12-28",
            "PILOT-1, B",
            "Receipt",
            "RE-12",
            "Documents  1/2",
            "Correspondence  2/2",
        ] {
            assert!(text.contains(s), "missing {s}");
        }
        assert!(!text.contains("unmatched") && !text.contains("attention"));
        for query in ["café", "re-12", "2.50 EUR", "paid"] {
            app.find_here(dir, query.into()).unwrap();
            assert_eq!(app.linked(), "unknown");
        }
        app.find_here(dir, "PILOT-1".into()).unwrap();
        assert_eq!(app.linked(), "reply");
        for (filter, kind) in [
            ("standalone", "receipt"),
            ("invoices", "invoice"),
            ("receipts", "receipt"),
            ("with-order", "invoice"),
        ] {
            app.set_ledger_filter(filter).unwrap();
            assert_eq!(app.ledger_rows(false).len(), 1);
            assert_eq!(app.selected_document().unwrap().kind, kind);
        }
        assert!(app.set_ledger_filter("returnable").is_err());
        assert!(app.find_here(dir, "café".into()).is_err());
        app.open_ledger_message("unknown");
        assert_eq!(app.ledger_filter(), "all");
        assert_eq!(app.linked(), "unknown");
    }

    #[test]
    fn finance_remembers_originals_independently_and_limits_actions_to_correspondence() {
        let mut app = finance_ledger();
        let dir = Path::new("/nonexistent-pilot");
        let finance = app.context_index;
        app.vim = true;
        assert!(app.insert_selection().is_err());
        assert!(!app.completions().contains(&"ignore"));
        assert!(app.completions().contains(&"filter"));
        assert!(!app.vim_shortcuts().join(" ").contains("Items"));
        let press = |app: &mut App, keys: &str| {
            for key in keys.chars() {
                app.key(dir, KeyEvent::new(Key::Char(key), KeyModifiers::NONE))
                    .unwrap();
            }
        };
        press(&mut app, "lk");
        assert_eq!(app.linked(), "first");
        let original = app.state.messages[0].contexts.clone();
        app.state.messages[0].contexts = vec![ORDERS.into()];
        assert!(!app.completions().contains(&"wrong-context"));
        assert!(!app.completions().contains(&"ignore"));
        assert!(app.insert_selection().is_err());
        app.state.messages[0].contexts = original;
        let actions = app.completions();
        assert!(actions.contains(&"ignore") && actions.contains(&"wrong-context"));
        assert!(
            !actions
                .iter()
                .any(|a| a.ends_with("-order") || matches!(*a, "invoice" | "ack-reminder"))
        );
        let screen = render_size(&app, 68, 28);
        let text: String = screen.content().iter().map(|c| c.symbol()).collect();
        assert!(text.contains("Tab documents") && text.contains("Desk delivery"));
        press(&mut app, "hjk");
        assert_eq!(app.linked(), "first");
        app.set_ledger_filter("invoices").unwrap();
        app.change_context(CONTEXTS.iter().position(|&c| c == ORDERS).unwrap())
            .unwrap();
        app.select(dir, 0);
        assert_eq!(app.ledger_filter(), "orders");
        assert_eq!(app.linked(), "reply");
        assert_eq!(app.ledger_count(), 1);
        app.change_context(finance).unwrap();
        app.select(dir, 0);
        assert_eq!(app.ledger_filter(), "invoices");
        assert_eq!(app.linked(), "first");
        assert!(!app.state.messages[1].mail.seen);
        app.state.messages[0].ignored = true;
        app.select(dir, 0);
        assert_eq!(app.linked(), "reply");
        app.state.messages[1].contexts = vec![ORDERS.into()];
        app.select(dir, 0);
        assert_eq!(app.linked(), "reply");
        assert!(!app.state.messages[1].in_context(FINANCE));
        app.state.messages[1].excluded_contexts.push(FINANCE.into());
        app.select(dir, 0);
        assert!(app.linked().is_empty());
    }

    #[test]
    fn todays_deliveries_follow_the_item_and_show_its_street() {
        let mut app = ledger();
        app.state.planning.today = "2026-12-14".into();
        let items = &mut app.state.ledger.orders[0].items;
        items[1].expected = Some("2026-12-14".into());
        items[1].street = "Church Street".into();
        app.set_ledger_filter("today").unwrap();
        assert_eq!(app.ledger_rows(false).len(), 1);
        assert!(app.ledger_lines(Rect::default()).iter().any(|l| {
            let text = l.to_string();
            text.contains("Today") && text.contains("Portfolio") && text.contains("Church Street")
        }));
        app.state.planning.today = "2026-12-15".into();
        assert!(app.ledger_rows(false).is_empty());
        app.set_ledger_filter("returnable").unwrap();
        assert_eq!(app.ledger_rows(false).len(), 1);
        app.state.ledger.orders[0].items[0].return_by = None;
        assert!(app.ledger_rows(false).is_empty());
    }

    #[test]
    fn selection_is_independent_per_order_and_survives_item_folds() {
        let mut app = ledger();
        app.set_ledger_filter("all").unwrap();
        app.vim = true;
        let dir = Path::new("/nonexistent-pilot");
        let press = |app: &mut App, keys: &str| {
            for key in keys.chars() {
                assert!(
                    !app.key(dir, KeyEvent::new(Key::Char(key), KeyModifiers::NONE))
                        .unwrap()
                );
            }
        };
        assert_eq!(app.ledger_messages().len(), 2);
        assert_eq!(app.linked(), "reply");
        press(&mut app, "lkl");
        assert!(app.detail && app.focus_mail);
        assert_eq!(app.linked(), "first");
        press(&mut app, "hhzo2j");
        assert!(!app.detail && !app.focus_mail);
        assert_eq!(app.ledger.orders.item, Some(1));
        assert_eq!(app.linked(), "first");
        press(&mut app, "zcj");
        assert_eq!(app.linked(), "unknown");
        assert!(app.selected_order().is_none());
        press(&mut app, "k");
        assert_eq!(app.linked(), "first");
        assert!(!app.mail_by_parent.contains_key("PILOT-1"));
    }

    #[test]
    fn ledger_search_hints_only_when_there_are_more_matches() {
        let dir = Path::new("/nonexistent-pilot");
        for vim in [false, true] {
            let mut app = ledger();
            app.vim = vim;
            app.state.ledger.orders[1].merchant = "Portfolio".into();
            app.find_here(dir, "portfolio".into()).unwrap();
            assert_eq!(app.selected_order().unwrap().key, "B");
            assert_eq!(app.notice, "Match 2 of 2 · n/N next/previous");
            for (key, index) in [('n', 1), ('N', 2)] {
                app.key(dir, KeyEvent::new(Key::Char(key), KeyModifiers::NONE))
                    .unwrap();
                assert_eq!(
                    app.notice,
                    format!("Match {index} of 2 · n/N next/previous")
                );
            }
            app.find_here(dir, "249.90 EUR".into()).unwrap();
            assert_eq!(app.notice, "Match 1 of 1");
        }
    }

    #[test]
    fn ledger_opens_on_purchases_and_search_prefers_an_exact_order_number() {
        let mut app = ledger();
        assert_eq!(app.ledger_filter(), "orders");
        assert_eq!(app.ledger_rows(false).len(), 2);
        assert_eq!(app.state.ledger.attention_count(), 1);
        assert_eq!(app.state.ledger.unmatched_count(), 1);
        app.state.ledger.orders[0].key = "AB-1_receipt".into();
        app.state.ledger.orders[1].key = "AB-1".into();
        app.search_ledger("ab-1", false, 1, true).unwrap();
        assert_eq!(app.selected_order().unwrap().key, "AB-1");
        app.state.ledger.orders[0].merchant = "Portfolio".into();
        app.search_ledger("portfolio", false, 1, true).unwrap();
        assert_eq!(app.notice, "Match 1 of 1");
        assert!(app.ledger.orders.item.is_none());
        app.set_ledger_filter("unmatched").unwrap();
        assert_eq!(app.ledger_rows(false).len(), 1);
        app.set_ledger_filter("all").unwrap();
        assert_eq!(app.ledger_rows(false).len(), 3);
    }

    #[test]
    fn filtered_search_reveals_items_and_keeps_unmatched_mail_accessible() {
        let mut app = ledger();
        app.set_ledger_filter("attention").unwrap();
        assert_eq!(app.ledger_rows(false).len(), 1);
        app.set_ledger_filter("all").unwrap();
        assert_eq!(app.ledger_rows(false).len(), 3);
        app.set_ledger_filter("orders").unwrap();
        assert_eq!(app.ledger_rows(false).len(), 2);
        app.set_ledger_filter("unmatched").unwrap();
        app.search_ledger("missing", false, 1, true).unwrap();
        assert_eq!(app.ledger_messages()[0].mail.id, "unknown");
        app.set_ledger_filter("orders").unwrap();
        app.search_ledger("PORTFOLIO", false, 1, true).unwrap();
        assert_eq!(app.ledger.orders.item, Some(1));
        assert_eq!(app.ledger_rows(false).len(), 4);
        app.fold_orders('M');
        assert_eq!(app.ledger.orders.item, None);
        app.set_ledger_filter("payments").unwrap();
        assert_eq!(app.selected_order().unwrap().key, "B");
        app.open_ledger_message("first");
        assert_eq!(app.selected_order().unwrap().key, "B");
        assert!(app.set_ledger_filter("bogus").is_err());
        app.open_order("PILOT-1");
        assert_eq!(app.ledger_filter(), "orders");
        app.set_ledger_filter("refunds").unwrap();
        assert!(app.ledger_messages().is_empty());
        app.open_ledger_message("unknown");
        assert_eq!(app.ledger_filter(), "unmatched");
        assert_eq!(app.linked(), "unknown");
    }

    #[test]
    fn long_item_list_keeps_order_and_cursor_visible() {
        let mut app = ledger();
        let items = &mut app.state.ledger.orders[0].items;
        items.extend((3..=15).map(|n| OrderItem {
            name: format!("Box {n}"),
            ..Default::default()
        }));
        app.fold_orders('o');
        app.step_ledger(15);
        let screen = render_size(&app, 135, 32);
        let index = screen
            .content()
            .chunks(135)
            .map(|row| row.iter().map(|c| c.symbol()).collect::<String>())
            .take_while(|line| !line.contains("Orders  "))
            .collect::<String>();
        assert!(index.contains("PILOT-1"));
        assert!(index.contains("Box 15"));
        assert!(!index.contains("Portfolio"));
    }

    #[test]
    fn ledger_table_and_shared_reader_fit_narrow_and_wide_panes() {
        let mut app = ledger();
        app.fold_orders('R');
        for width in [27, 42, 58, 76, 83, 91, 106, 122, 135] {
            assert_eq!(table_line(&app, None, width).width(), width);
            for row in app.ledger_rows(false) {
                let line = table_line(&app, Some(row), width);
                assert_eq!(line.width(), width, "{line}");
            }
        }
        let screen = render_size(&app, 135, 36);
        let rows: Vec<_> = screen
            .content()
            .chunks(135)
            .map(|row| row.iter().map(|cell| cell.symbol()).collect::<String>())
            .collect();
        let bar = rows
            .iter()
            .position(|row| row.contains("Orders  "))
            .unwrap();
        assert!(rows[bar - 1].trim().is_empty());
        assert!(rows.iter().any(|row| row.contains("~2026-12-19")));
        assert!(rows.iter().any(|row| row.contains("Correspondence  2/2")));
        assert!(!rows[bar + 1].contains('│'));
        assert!(rows[bar + 2].contains('│'));
        app.focus_mail = true;
        let screen = render_size(&app, 65, 28);
        let text: String = screen.content().iter().map(|c| c.symbol()).collect();
        assert!(text.contains("Tab orders"));
        assert!(text.contains("Friday option"));
        assert!(text.contains("Subject:"));
    }
}
