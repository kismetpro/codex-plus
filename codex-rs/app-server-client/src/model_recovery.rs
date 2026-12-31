//! Coordinates live CLI events. Only a successful, installed summary may be forked.
//! Each UI widget owns its state. A new widget never inherits its parent's pending actions.
use codex_app_server_protocol::CodexErrorInfo;
use codex_app_server_protocol::ServerNotification;
use codex_app_server_protocol::ThreadItemPayload;
use codex_app_server_protocol::TurnError;
use codex_app_server_protocol::TurnStatus;

#[derive(Debug, Default)]
pub enum Recovery {
    #[default]
    Idle,
    Sampling(String),
    AwaitingCompact,
    Compacting {
        turn: String,
        installed: bool,
    },
    AwaitingContinue,
    Continuing(String),
}

#[derive(Debug, PartialEq, Eq)]
pub enum Action {
    Compact,
    Fork { compact_turn: String },
    Stopped,
}

pub fn model_session_limit(error: &TurnError) -> bool {
    matches!(
        error.codex_error_info,
        Some(CodexErrorInfo::ResponseStreamConnectionFailed {
            http_status_code: Some(400)
        })
    ) && serde_json::from_str::<serde_json::Value>(&error.message)
        .ok()
        .as_ref()
        .and_then(|body| body.get("error"))
        .is_some_and(codex_api::is_session_turn_limit)
}

impl Recovery {
    pub fn compacting(&self) -> bool {
        matches!(self, Self::AwaitingCompact | Self::Compacting { .. })
    }

    /// Call only for live notifications, never a restored thread snapshot.
    pub fn observe(&mut self, thread: &str, event: &ServerNotification) -> Option<Action> {
        match event {
            ServerNotification::TurnStarted(n) if n.thread_id == thread => {
                let id = &n.turn.id;
                *self = match self {
                    Self::AwaitingCompact => Self::Compacting {
                        turn: id.clone(),
                        installed: false,
                    },
                    Self::AwaitingContinue => Self::Continuing(id.clone()),
                    Self::Compacting { turn, .. } | Self::Continuing(turn) if turn == id => {
                        return None;
                    }
                    _ => Self::Sampling(id.clone()),
                };
            }
            ServerNotification::ItemCompleted(n) if n.thread_id == thread => {
                if let Self::Compacting { turn, installed } = self
                    && n.turn_id == *turn
                    && matches!(n.item.payload, ThreadItemPayload::ContextCompaction { .. })
                {
                    *installed = true;
                }
            }
            ServerNotification::TurnCompleted(n) if n.thread_id == thread => {
                let done = &n.turn;
                match self {
                    Self::Sampling(turn) if *turn == done.id => {
                        if done.status == TurnStatus::Failed
                            && done.error.as_ref().is_some_and(model_session_limit)
                        {
                            *self = Self::AwaitingCompact;
                            return Some(Action::Compact);
                        }
                        *self = Self::Idle;
                    }
                    Self::Compacting { turn, installed } if *turn == done.id => {
                        let ok = *installed
                            && done.status == TurnStatus::Completed
                            && done.error.is_none();
                        *self = Self::Idle;
                        return Some(if ok {
                            Action::Fork {
                                compact_turn: done.id.clone(),
                            }
                        } else {
                            Action::Stopped
                        });
                    }
                    Self::Continuing(turn) if *turn == done.id => {
                        *self = Self::Idle;
                    }
                    _ => {}
                }
            }
            _ => {}
        }
        None
    }
}
