//! Search the first page without blocking typing or replacing the reader's view.
use super::*;
use crate::prototype::refresh;
use serde_json::Value;
use std::sync::mpsc::{self, Receiver, TryRecvError};

const DEBOUNCE: Duration = Duration::from_millis(300);
const POLL: Duration = Duration::from_millis(40);

#[derive(Default)]
pub(super) struct Archive {
    query: String,
    generation: i64,
    due: Option<Instant>,
    pub(super) open: bool,
    pending: Option<Receiver<Value>>,
    loaded: Option<Result<Box<Snapshot>, ()>>,
}

impl Archive {
    pub(super) fn poll(&mut self, dir: &Path, state: &Snapshot, query: &str) -> Option<Duration> {
        let query = query.trim();
        let Some(page) = state.page.as_ref().filter(|_| {
            !query.is_empty()
                && (self.open || query.chars().nth(1).is_some() || self.result(query).is_some())
        }) else {
            self.query.clear();
            self.loaded = None;
            self.due = None;
            return None;
        };
        let now = Instant::now();
        if self.query != query || self.generation != page.generation {
            query.clone_into(&mut self.query);
            self.generation = page.generation;
            self.loaded = None;
            self.due = Some(now + DEBOUNCE);
        }

        if self.open && self.loaded.as_ref().is_some_and(Result::is_err) {
            self.loaded = None;
            self.due = Some(now);
        }
        if let Some(pending) = &self.pending {
            let reply = match pending.try_recv() {
                Err(TryRecvError::Empty) => return Some(POLL),
                reply => reply.ok(),
            };
            self.pending = None;
            // An edit schedules a new lookup. Let the previous one finish
            // before starting another, but never decode its stale references.
            if self.due.is_none() {
                let result = reply
                    .and_then(|wire| refresh::decode(wire, state).ok())
                    .filter(|s| {
                        s.page.as_ref().is_some_and(|p| {
                            p.query == query && p.offset == 0 && p.context.is_none()
                        }) && s
                            .policies
                            .iter()
                            .map(|p| (&p.name, p.gdpr_strict))
                            .eq(state.policies.iter().map(|p| (&p.name, p.gdpr_strict)))
                    });
                self.loaded = Some(result.map(Box::new).ok_or(()));
            }
        }

        let due = self.due?;
        if !self.open && now < due {
            return Some(due - now);
        }
        self.due = None;
        match start(dir, state, query) {
            Ok(receiver) => {
                self.pending = Some(receiver);
                Some(POLL)
            }
            Err(_) => {
                self.loaded = Some(Err(()));
                None
            }
        }
    }

    pub(super) fn result(&self, query: &str) -> Option<Result<&Snapshot, ()>> {
        if self.query != query.trim() {
            return None;
        }
        Some(self.loaded.as_ref()?.as_deref().map_err(|_| ()))
    }

    pub(super) fn take(&mut self, query: &str) -> Option<Snapshot> {
        self.result(query)?.ok()?;
        self.loaded.take()?.ok().map(|state| *state)
    }
}

fn start(dir: &Path, state: &Snapshot, query: &str) -> Result<Receiver<Value>> {
    let request = refresh::page_request(state, 0, query.to_owned(), None)?;
    let dir = dir.to_owned();
    let (send, receive) = mpsc::channel();
    std::thread::Builder::new().spawn(move || {
        if let Ok(reply) = call(&dir, request) {
            // Closing the picker drops the receiver. An error drops the sender.
            let _ = send.send(reply);
        }
    })?;
    Ok(receive)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::prototype::ui::display_tests::reader;

    fn fixture() -> Snapshot {
        let mut state = reader().state;
        state.page.get_or_insert_default().compact = true;
        state
    }

    fn pending(archive: &mut Archive, state: &Snapshot) -> mpsc::Sender<Value> {
        assert_eq!(archive.poll(Path::new(""), state, "desk"), Some(DEBOUNCE));
        let (send, receive) = mpsc::channel();
        archive.due = None;
        archive.pending = Some(receive);
        send
    }

    #[test]
    fn skips_offline_and_short_queries_and_discards_obsolete_replies() {
        let mut archive = Archive::default();
        let state = fixture();
        let dir = Path::new("");
        assert_eq!(archive.poll(dir, &reader().state, "desk"), None);
        assert_eq!(archive.poll(dir, &state, " 界 "), None);
        let send = pending(&mut archive, &state);
        assert_eq!(archive.poll(dir, &state, "desk"), Some(POLL));
        assert_eq!(archive.poll(dir, &state, "lamp"), Some(POLL));
        send.send(Value::Null).unwrap();
        assert!(archive.poll(dir, &state, "lamp").is_some());
        assert!(archive.pending.is_none());
        assert!(archive.result("lamp").is_none());
        assert!(archive.result("desk").is_none());
    }

    #[test]
    fn compact_results_can_only_be_taken_for_the_current_query() {
        let mut archive = Archive::default();
        let state = fixture();
        let send = pending(&mut archive, &state);
        let Request::Archive {
            known: Some(known), ..
        } = refresh::page_request(&state, 0, "desk".into(), None).unwrap()
        else {
            panic!("expected a compact request")
        };
        let mut found = fixture();
        let page = found.page.as_mut().unwrap();
        page.query = "desk".into();
        page.ids = vec!["first".into()];
        let reply = known.encode(&found).unwrap();
        assert_eq!(reply["messages"][0], 0);
        send.send(reply).unwrap();
        assert_eq!(archive.poll(Path::new(""), &state, "desk"), None);
        assert!(archive.take("other").is_none());
        assert_eq!(
            archive.result("desk").unwrap().unwrap().messages[0].mail.id,
            "first"
        );
        assert_eq!(archive.take(" desk ").unwrap().page.unwrap().ids, ["first"]);
        assert!(archive.result("desk").is_none());
        assert!(state.page.unwrap().ids.is_empty());
    }

    #[test]
    fn a_changed_context_policy_or_failed_request_cannot_supply_a_result() {
        for changed in [true, false] {
            let mut archive = Archive::default();
            let state = fixture();
            let send = pending(&mut archive, &state);
            if changed {
                let mut found = fixture();
                found.page.as_mut().unwrap().query = "desk".into();
                found.policies[0].gdpr_strict = !found.policies[0].gdpr_strict;
                send.send(serde_json::to_value(found).unwrap()).unwrap();
            }
            drop(send);
            assert_eq!(archive.poll(Path::new(""), &state, "desk"), None);
            assert!(archive.result("desk").unwrap().is_err());
            assert!(archive.take("desk").is_none());
        }
    }
}
