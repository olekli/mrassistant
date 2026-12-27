//! Navigation between all-context views and the existing per-context reader.
use super::*;
use anyhow::Context;

impl App {
    pub(super) fn planning_task(&self) -> Option<&Todo> {
        match self.mode {
            Mode::Task if self.task_focus() => self.todo(),
            Mode::Briefing | Mode::Calendar => self.overview_task(),
            _ => None,
        }
    }

    // A link may cross a context boundary. Keep the path back to the
    // originating row, but avoid cycles when following a block back to Task.
    fn follow_link(&mut self, view: Mode, context: usize) -> Result<()> {
        let mut path = self.origins.clone();
        path.retain(|(m, _, _)| *m != view);
        path.push((self.mode, self.context_index, self.detail));
        self.change_context(context)?;
        self.mode(view)?;
        self.origins = path;
        self.scroll = 0;
        Ok(())
    }

    pub(super) fn open_reservation(&mut self) -> Result<()> {
        let task = self.planning_task().context("No task selected")?;
        let id = self
            .upcoming_blocks(task)
            .first()
            .context("No upcoming reservation · use :block to reserve time")?
            .id
            .clone();
        self.follow_link(Mode::Calendar, self.context_index)?;
        self.overview_select_event(&id);
        Ok(())
    }

    pub(super) fn open_overview_task(&mut self, dir: &Path) -> Result<()> {
        let task = self
            .overview_task()
            .context("No linked task · Enter for details")?;
        let key = task.key.clone();
        let context = self
            .contexts()
            .position(|n| n == task.context)
            .context("Unknown task context")?;
        self.follow_link(Mode::Task, context)?;
        self.task = key;
        self.select(dir, 0);
        Ok(())
    }

    pub(super) fn can_return(&self) -> bool {
        !self.origins.is_empty()
            && (self.task_focus() || self.mode == Mode::Calendar)
            && !self.detail
            && self.preview.is_none()
    }

    pub(super) fn return_from_link(&mut self, dir: &Path) -> Result<()> {
        let mut path = self.origins.clone();
        let Some((view, context, detail)) = path.pop() else {
            return Ok(());
        };
        self.change_context(context)?;
        self.mode(view)?;
        self.origins = path;
        self.detail = detail;
        self.select(dir, 0);
        self.scroll = 0;
        Ok(())
    }

    pub(super) fn overview_hints(&self) -> &'static [&'static str] {
        match self.mode {
            Mode::Briefing if self.state.page.is_some() => {
                &["l task", "x done", ":filter", "/ find", "Enter details"]
            }
            Mode::Calendar if self.state.slack_preview => &[
                "←/→ day",
                "+/- week",
                "T today",
                ":config",
                ":filter",
                ":date",
                "/ find",
                "Enter details",
            ],
            Mode::Calendar if self.state.page.is_some() => &[
                "←/→ day",
                "+/- week",
                "T today",
                ":refresh",
                ":filter",
                ":date",
                "/ find",
                "Enter details",
            ],
            Mode::Briefing => &[
                "l task",
                "x done",
                ":block",
                ":window",
                ":filter",
                "/ find",
                "Enter details",
            ],
            Mode::Calendar if self.overview_event().is_some_and(|e| e.kind == "block") => &[
                "l task",
                ":move-block",
                ":remove-block",
                "←/→ day",
                "T today",
                ":filter",
            ],
            _ => &[
                "←/→ day",
                "+/- week",
                "T today",
                ":filter",
                ":date",
                "/ find",
                "Enter details",
            ],
        }
    }

    pub(super) fn overview_filters(&self) -> Vec<(String, String)> {
        let mut filters = match self.mode {
            Mode::Briefing => vec![
                ("all".into(), "All open tasks · all contexts".into()),
                (
                    "attention".into(),
                    "Tasks needing attention · all contexts".into(),
                ),
            ],
            Mode::Calendar if self.state.page.is_some() => {
                vec![("all".into(), "All calendars · all contexts".into())]
            }
            _ => vec![
                ("all".into(), "All calendars · all contexts".into()),
                ("windows".into(), "Toggle availability windows".into()),
            ],
        };
        filters.extend(
            self.contexts()
                .map(|name| (format!("context:{name}"), format!("Context · {name}"))),
        );
        if self.mode == Mode::Calendar {
            filters.extend(
                self.state
                    .planning
                    .calendars
                    .iter()
                    .filter(|c| c.name != "Availability")
                    .map(|c| {
                        (
                            format!("calendar:{}", c.name),
                            format!("Calendar · {}", c.name),
                        )
                    }),
            );
        }
        filters
    }
}
