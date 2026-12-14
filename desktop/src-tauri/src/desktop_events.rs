use serde::Serialize;
use serde_json::Value;
use std::collections::VecDeque;
use std::time::{Duration, Instant};

const EVENT_TTL: Duration = Duration::from_secs(30);
const EVENT_CAPACITY: usize = 32;

pub(crate) enum DesktopAction {
    OpenNewTask,
    OpenEngineDiagnostics,
    FocusTask(Value),
    ConfirmStopAllQuit(Value),
}

impl DesktopAction {
    fn into_parts(self) -> (&'static str, Value) {
        match self {
            Self::OpenNewTask => ("desktop://open-new-task", Value::Null),
            Self::OpenEngineDiagnostics => ("desktop://open-engine-diagnostics", Value::Null),
            Self::FocusTask(target) => ("desktop://focus-task", target),
            Self::ConfirmStopAllQuit(status) => ("desktop://confirm-stop-all-quit", status),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct DesktopEvent {
    id: String,
    pub(crate) event: &'static str,
    payload: Value,
}

struct PendingEvent {
    expires_at: Instant,
    event: DesktopEvent,
}

#[derive(Default)]
pub(crate) struct DesktopEvents {
    last_id: u64,
    pending: VecDeque<PendingEvent>,
}

impl DesktopEvents {
    fn prune(&mut self, now: Instant) {
        while self
            .pending
            .front()
            .is_some_and(|entry| entry.expires_at <= now)
        {
            self.pending.pop_front();
        }
    }

    pub(crate) fn push(&mut self, action: DesktopAction, now: Instant) -> DesktopEvent {
        self.prune(now);
        if self.pending.len() == EVENT_CAPACITY {
            self.pending.pop_front();
        }
        self.last_id += 1;
        let (event, payload) = action.into_parts();
        let event = DesktopEvent {
            // A decimal string preserves the monotonic ID in JavaScript.
            id: self.last_id.to_string(),
            event,
            payload,
        };
        self.pending.push_back(PendingEvent {
            expires_at: now + EVENT_TTL,
            event: event.clone(),
        });
        event
    }

    pub(crate) fn snapshot(&mut self, now: Instant) -> Vec<DesktopEvent> {
        self.prune(now);
        self.pending
            .iter()
            .map(|entry| entry.event.clone())
            .collect()
    }

    pub(crate) fn acknowledge(&mut self, id: &str, now: Instant) {
        self.prune(now);
        self.pending.retain(|entry| entry.event.id != id);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn ready_replays_the_live_envelope_until_the_exact_event_is_acknowledged() {
        let mut events = DesktopEvents::default();
        let now = Instant::now();
        let target = json!({"task_id": "T-0123456789abcdef", "tab": "chat", "anchor": "latest"});
        let task = events.push(DesktopAction::FocusTask(target.clone()), now);
        let create = events.push(DesktopAction::OpenNewTask, now);
        let diagnostics = events.push(DesktopAction::OpenEngineDiagnostics, now);
        let status = json!({"active_count": 1, "active_tasks": [{"id": target["task_id"]}]});
        let quit = events.push(DesktopAction::ConfirmStopAllQuit(status.clone()), now);
        assert_eq!(task.id, "1");
        assert_eq!(create.id, "2");
        assert_eq!(diagnostics.id, "3");
        assert_eq!(quit.id, "4");
        assert_eq!(
            serde_json::to_value(&task).unwrap(),
            json!({"id": "1", "event": "desktop://focus-task", "payload": target})
        );
        assert_eq!(quit.payload, status);
        let pending = vec![
            task.clone(),
            create.clone(),
            diagnostics.clone(),
            quit.clone(),
        ];
        assert_eq!(events.snapshot(now), pending);
        assert_eq!(events.snapshot(now), pending);

        events.acknowledge(&create.id, now);
        events.acknowledge(&create.id, now);
        events.acknowledge("5", now);
        assert_eq!(events.snapshot(now), vec![task, diagnostics, quit]);
        assert_eq!(events.push(DesktopAction::OpenNewTask, now).id, "5");
    }

    #[test]
    fn oldest_events_expire_and_capacity_drops_the_oldest_pending_only() {
        let mut events = DesktopEvents::default();
        let now = Instant::now();
        for _ in 0..EVENT_CAPACITY {
            events.push(DesktopAction::OpenNewTask, now);
        }
        let later = now + Duration::from_secs(1);
        let latest = events.push(DesktopAction::OpenEngineDiagnostics, later);
        let pending = events.snapshot(later);
        assert_eq!(pending.len(), EVENT_CAPACITY);
        assert_eq!(pending.first().unwrap().id, "2");
        assert_eq!(pending.last(), Some(&latest));
        assert_eq!(events.snapshot(now + EVENT_TTL), vec![latest]);
        assert!(events.snapshot(later + EVENT_TTL).is_empty());
    }
}
