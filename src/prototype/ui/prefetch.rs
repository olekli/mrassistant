//! Warm the built-in Mail reader's in-memory cache without delaying a selection.
use super::*;
use std::sync::mpsc::{self, Receiver, TryRecvError};

pub(super) struct Batch {
    generation: i64,
    keys: Vec<(String, String, i64)>,
    result: Receiver<Vec<String>>,
}

fn eligible(m: &Message) -> bool {
    !m.ignored && m.reply.is_none() && m.slack.is_none()
}

impl App {
    // Never wait on neighbours. A slow or failed batch leaves the usual
    // single-message fetch available for the selected row.
    pub(super) fn collect_prefetch(&mut self) {
        let Some(batch) = self.prefetch.take() else {
            return;
        };
        let bodies = match batch.result.try_recv() {
            Ok(bodies) => bodies,
            Err(TryRecvError::Empty) => {
                self.prefetch = Some(batch);
                return;
            }
            Err(TryRecvError::Disconnected) => return,
        };
        let Some(page) = &self.state.page else { return };
        if self.disconnected || page.generation != batch.generation {
            return;
        }
        for ((id, hash, revision), body) in batch.keys.into_iter().zip(bodies) {
            if page.ids.contains(&id)
                && self.state.messages.iter().any(|m| {
                    m.mail.id == id
                        && m.mail.fingerprint == hash
                        && m.revision == revision
                        && eligible(m)
                })
            {
                // A foreground read or an explicit plain/HTML toggle wins.
                self.live_bodies.entry(hash).or_insert(body);
            }
        }
    }

    pub(super) fn prefetch_mail(&mut self, dir: &Path, delta: isize) {
        if self.mode != Mode::Mail
            || self.reader != Reader::Builtin
            || self.state.status.live.is_none()
            || self.disconnected
            || self.prefetch.is_some()
        {
            return;
        }
        let Some(page) = &self.state.page else { return };
        // The archive page lists IDs by date, but the reader groups threads.
        let mut rows = self.messages();
        if delta < 0 {
            rows.reverse();
        }
        let Some(index) = rows.iter().position(|m| m.mail.id == self.selected) else {
            return;
        };
        let neighbours = rows[index + 1..].iter().copied().filter(|m| eligible(m));
        let cached = |m: &Message| self.live_bodies.contains_key(&m.mail.fingerprint);
        if neighbours.clone().take(2).all(cached) {
            return;
        }
        let keys: Vec<_> = neighbours
            .filter(|m| !cached(m))
            .take(5)
            .map(|m| (m.mail.id.clone(), m.mail.fingerprint.clone(), m.revision))
            .collect();
        let ids = keys.iter().map(|(id, _, _)| id.clone()).collect();
        let dir = dir.to_owned();
        let (send, result) = mpsc::channel();
        if std::thread::Builder::new()
            .spawn(move || {
                if let Ok(bodies) = mail::bodies(&dir, ids) {
                    let _ = send.send(bodies);
                }
            })
            .is_ok()
        {
            self.prefetch = Some(Batch {
                generation: page.generation,
                keys,
                result,
            });
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ready() -> App {
        let mut app = display_tests::reader();
        let page = app.state.page.get_or_insert_default();
        page.ids = vec!["first".into(), "reply".into()];
        let (send, result) = mpsc::channel();
        send.send(vec!["Default text".into(), "Reply text".into()])
            .unwrap();
        app.prefetch = Some(Batch {
            generation: page.generation,
            keys: page
                .ids
                .iter()
                .map(|id| (id.clone(), id.clone(), 1))
                .collect(),
            result,
        });
        app
    }

    #[test]
    fn foreground_choices_win_and_withdrawn_rows_stay_out_of_cache() {
        let mut app = ready();
        app.live_bodies
            .insert("first".into(), "My HTML view".into());
        app.state.messages[1].ignored = true;
        app.collect_prefetch();
        assert_eq!(app.live_bodies.len(), 1);
        assert_eq!(app.live_bodies["first"], "My HTML view");

        let mut app = ready();
        app.state.messages[0].mail.fingerprint = "replacement".into();
        app.state.messages[1].revision += 1;
        app.collect_prefetch();
        assert!(app.live_bodies.is_empty());

        let mut app = ready();
        app.state.page.as_mut().unwrap().generation += 1;
        app.collect_prefetch();
        assert!(app.live_bodies.is_empty());
    }
}
