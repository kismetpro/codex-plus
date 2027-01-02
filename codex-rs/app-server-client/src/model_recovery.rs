//! Coordinates live CLI events. Only a successful, installed summary may be forked.
//! Each UI widget owns its pending actions. The caller retains the failure count across forks.
use codex_app_server_protocol::ServerNotification;
use codex_app_server_protocol::ThreadItemPayload;
use codex_app_server_protocol::TurnStatus;
use codex_protocol::models::ResponseItem;

pub const MAX_IMMEDIATE_FAILURES: usize = 10;
pub const IMMEDIATE_FAILURE_LIMIT_MESSAGE: &str = "Automatic recovery stopped after 10 consecutive automatic continue turns failed without model progress. No further compaction or fork was started.";

#[derive(Debug, Default)]
pub enum Recovery {
    #[default]
    Idle,
    Sampling {
        turn: String,
        automatic: bool,
        progressed: bool,
        inline_compacting: bool,
    },
    AwaitingCompact,
    Compacting {
        turn: String,
        installed: bool,
    },
    AwaitingManualCompact,
    ManualCompacting {
        turn: String,
    },
    /// The next live turn is the automatic prompt submitted after a recovery fork.
    AwaitingContinue,
}

#[derive(Debug, PartialEq, Eq)]
pub enum Action {
    Compact,
    Fork { compact_turn: String },
    Stopped,
    LimitReached,
}

fn model_item(item: &ThreadItemPayload) -> bool {
    matches!(
        item,
        ThreadItemPayload::AgentMessage { .. }
            | ThreadItemPayload::Reasoning { .. }
            | ThreadItemPayload::Plan { .. }
            | ThreadItemPayload::CommandExecution { .. }
            | ThreadItemPayload::FileChange { .. }
            | ThreadItemPayload::McpToolCall { .. }
            | ThreadItemPayload::DynamicToolCall { .. }
            | ThreadItemPayload::CollabAgentToolCall { .. }
            | ThreadItemPayload::WebSearch(_)
            | ThreadItemPayload::ImageView { .. }
            | ThreadItemPayload::Sleep(_)
            | ThreadItemPayload::ImageGeneration(_)
    )
}

/// Accepted user input, hooks, summaries and tool replies also produce raw items.
fn raw_model_item(item: &ResponseItem) -> bool {
    match item {
        ResponseItem::Message { role, .. } => role == "assistant",
        ResponseItem::Reasoning { .. }
        | ResponseItem::LocalShellCall { .. }
        | ResponseItem::FunctionCall { .. }
        | ResponseItem::CustomToolCall { .. }
        | ResponseItem::ToolSearchCall { .. }
        | ResponseItem::WebSearchCall { .. }
        | ResponseItem::ImageGenerationCall { .. } => true,
        _ => false,
    }
}

fn progress_turn(event: &ServerNotification) -> Option<(&str, &str)> {
    match event {
        ServerNotification::ItemStarted(n) if model_item(&n.item.payload) => {
            Some((&n.thread_id, &n.turn_id))
        }
        ServerNotification::ItemCompleted(n) if model_item(&n.item.payload) => {
            Some((&n.thread_id, &n.turn_id))
        }
        ServerNotification::RawResponseItemCompleted(n) if raw_model_item(&n.item) => {
            Some((&n.thread_id, &n.turn_id))
        }
        ServerNotification::AgentMessageDelta(n) if !n.delta.is_empty() => {
            Some((&n.thread_id, &n.turn_id))
        }
        ServerNotification::PlanDelta(n) if !n.delta.is_empty() => Some((&n.thread_id, &n.turn_id)),
        ServerNotification::ReasoningTextDelta(n) if !n.delta.is_empty() => {
            Some((&n.thread_id, &n.turn_id))
        }
        ServerNotification::ReasoningSummaryTextDelta(n) if !n.delta.is_empty() => {
            Some((&n.thread_id, &n.turn_id))
        }
        ServerNotification::ReasoningSummaryPartAdded(n) => Some((&n.thread_id, &n.turn_id)),
        _ => None,
    }
}

impl Recovery {
    pub fn compacting(&self) -> bool {
        matches!(
            self,
            Self::AwaitingCompact
                | Self::Compacting { .. }
                | Self::AwaitingManualCompact
                | Self::ManualCompacting { .. }
        )
    }

    /// Call only for live notifications, never a restored thread snapshot.
    pub fn observe(
        &mut self,
        thread: &str,
        event: &ServerNotification,
        immediate_failures: &mut usize,
    ) -> Option<Action> {
        if let Self::Sampling {
            turn,
            progressed,
            inline_compacting,
            ..
        } = self
        {
            // Inline context compaction shares the sampling turn's ID. Its raw
            // assistant summary must not count as progress by the main model.
            match event {
                ServerNotification::ItemStarted(n)
                    if n.thread_id == thread
                        && n.turn_id == *turn
                        && matches!(
                            n.item.payload,
                            ThreadItemPayload::ContextCompaction { .. }
                        ) =>
                {
                    *inline_compacting = true;
                }
                ServerNotification::ItemCompleted(n)
                    if n.thread_id == thread
                        && n.turn_id == *turn
                        && matches!(
                            n.item.payload,
                            ThreadItemPayload::ContextCompaction { .. }
                        ) =>
                {
                    *inline_compacting = false;
                }
                _ => {}
            }
            if !*inline_compacting
                && progress_turn(event).is_some_and(|(event_thread, event_turn)| {
                    event_thread == thread && event_turn == turn.as_str()
                })
            {
                *progressed = true;
                *immediate_failures = 0;
            }
        }
        match event {
            ServerNotification::TurnStarted(n) if n.thread_id == thread => {
                let id = &n.turn.id;
                *self = match self {
                    Self::AwaitingCompact => Self::Compacting {
                        turn: id.clone(),
                        installed: false,
                    },
                    Self::AwaitingManualCompact => Self::ManualCompacting { turn: id.clone() },
                    Self::Compacting { turn, .. }
                    | Self::ManualCompacting { turn }
                    | Self::Sampling { turn, .. }
                        if turn == id =>
                    {
                        return None;
                    }
                    Self::AwaitingContinue => Self::Sampling {
                        turn: id.clone(),
                        automatic: true,
                        progressed: false,
                        inline_compacting: false,
                    },
                    _ => {
                        *immediate_failures = 0;
                        Self::Sampling {
                            turn: id.clone(),
                            automatic: false,
                            progressed: false,
                            inline_compacting: false,
                        }
                    }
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
                    Self::ManualCompacting { turn } if *turn == done.id => {
                        *self = Self::Idle;
                    }
                    Self::Sampling {
                        turn,
                        automatic,
                        progressed,
                        ..
                    } if *turn == done.id => {
                        // Failed turns include statusless streaming errors and
                        // failures without an error payload. Successful turns
                        // and explicit interruptions must remain stopped.
                        if done.status == TurnStatus::Failed {
                            if *automatic && !*progressed {
                                *immediate_failures = immediate_failures.saturating_add(1);
                                if *immediate_failures >= MAX_IMMEDIATE_FAILURES {
                                    *self = Self::Idle;
                                    return Some(Action::LimitReached);
                                }
                            } else {
                                *immediate_failures = 0;
                            }
                            *self = Self::AwaitingCompact;
                            return Some(Action::Compact);
                        }
                        *immediate_failures = 0;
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
                    _ => {}
                }
            }
            _ => {}
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn started() -> ServerNotification {
        serde_json::from_value(json!({
            "method": "turn/started",
            "params": {"threadId": "thread", "turn": {
                "id": "turn", "items": [], "status": "inProgress"
            }}
        }))
        .expect("turn start notification")
    }

    fn completed(status: &str, http_status: Option<u16>) -> ServerNotification {
        completed_with_error(
            status,
            http_status.map(|status| {
                json!({
                    "message": "arbitrary provider message",
                    "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": status}}
                })
            }),
        )
    }

    fn completed_with_error(status: &str, error: Option<serde_json::Value>) -> ServerNotification {
        serde_json::from_value(json!({
            "method": "turn/completed",
            "params": {"threadId": "thread", "turn": {
                "id": "turn", "items": [], "status": status,
                "error": error
            }}
        }))
        .expect("turn completion notification")
    }

    fn item(payload: serde_json::Value) -> ServerNotification {
        serde_json::from_value(json!({
            "method": "item/completed",
            "params": {"threadId": "thread", "turnId": "turn", "item": payload, "completedAtMs": 1}
        }))
        .expect("item completion notification")
    }

    #[test]
    fn manual_compaction_never_forks_or_starts_another_recovery() {
        for status in ["completed", "failed", "interrupted"] {
            let mut failures = 0;
            let mut recovery = Recovery::AwaitingManualCompact;
            recovery.observe("thread", &started(), &mut failures);
            recovery.observe("thread", &started(), &mut failures);
            assert_eq!(
                recovery.observe("thread", &completed(status, None), &mut failures),
                None
            );
            assert!(matches!(recovery, Recovery::Idle));
            recovery.observe("thread", &started(), &mut failures);
            assert_eq!(
                recovery.observe("thread", &completed("failed", None), &mut failures),
                Some(Action::Compact)
            );
        }
    }

    #[test]
    fn every_failed_turn_recovers_regardless_of_error_classification() {
        for error in [
            None,
            Some(json!({"message": "unclassified failure"})),
            Some(json!({
                "message": "GPT 本会话累计 API 调用次数已达 100 次上限。 (HTTP 400, invalid_request_error)",
                "codexErrorInfo": "invalidPrompt"
            })),
            Some(json!({"message": "stream ended", "codexErrorInfo": "other"})),
            Some(json!({
                "message": "service unavailable",
                "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 503}}
            })),
        ] {
            let mut failures = 0;
            let mut recovery = Recovery::Idle;
            recovery.observe("thread", &started(), &mut failures);
            assert_eq!(
                recovery.observe(
                    "thread",
                    &completed_with_error("failed", error),
                    &mut failures,
                ),
                Some(Action::Compact)
            );
            assert_eq!(failures, 0);
        }
    }

    #[test]
    fn mixed_immediate_failures_share_one_limit() {
        let mut failures = 0;
        for attempt in 1..=MAX_IMMEDIATE_FAILURES {
            let mut recovery = Recovery::AwaitingContinue;
            recovery.observe("thread", &started(), &mut failures);
            let error = (attempt % 2 == 0).then(|| {
                json!({"message": "SSE failure", "codexErrorInfo": "invalidPrompt"})
            });
            assert_eq!(
                recovery.observe(
                    "thread",
                    &completed_with_error("failed", error),
                    &mut failures,
                ),
                Some(if attempt == MAX_IMMEDIATE_FAILURES {
                    Action::LimitReached
                } else {
                    Action::Compact
                })
            );
            assert_eq!(failures, attempt);
        }
    }

    #[test]
    fn ten_immediate_continuation_failures_stop_across_forks() {
        let mut failures = 0;
        let mut recovery = Recovery::Idle;
        recovery.observe("thread", &started(), &mut failures);
        assert_eq!(
            recovery.observe("thread", &completed("failed", Some(400)), &mut failures),
            Some(Action::Compact)
        );
        assert_eq!(failures, 0);
        for attempt in 1..=10 {
            // A fresh UI widget keeps only the caller's accumulated failure count.
            let mut recovery = Recovery::AwaitingContinue;
            recovery.observe("thread", &started(), &mut failures);
            recovery.observe("thread", &started(), &mut failures);
            recovery.observe(
                "thread",
                &item(json!({"type": "userMessage", "id": "input", "content": []})),
                &mut failures,
            );
            assert_eq!(
                recovery.observe("thread", &completed("failed", Some(400)), &mut failures),
                Some(if attempt == 10 {
                    Action::LimitReached
                } else {
                    Action::Compact
                })
            );
            assert_eq!(failures, attempt);
            assert_eq!(
                recovery.observe("thread", &completed("failed", Some(400)), &mut failures),
                None
            );
        }
    }

    #[test]
    fn model_output_and_tool_calls_reset_immediate_failures() {
        for output in [
            json!({"type": "agentMessage", "id": "message", "text": "progress"}),
            json!({"type": "reasoning", "id": "reasoning", "summary": ["progress"]}),
            json!({"type": "dynamicToolCall", "id": "tool", "tool": "example", "arguments": {}, "status": "inProgress"}),
        ] {
            let mut failures = 9;
            let mut recovery = Recovery::AwaitingContinue;
            recovery.observe("thread", &started(), &mut failures);
            recovery.observe("thread", &item(output), &mut failures);
            assert_eq!(failures, 0);
            assert_eq!(
                recovery.observe("thread", &completed("failed", Some(400)), &mut failures),
                Some(Action::Compact)
            );
            assert_eq!(failures, 0);
        }
    }

    #[test]
    fn unrelated_and_stale_output_cannot_reset_the_counter() {
        let mut failures = 9;
        let mut recovery = Recovery::AwaitingContinue;
        recovery.observe("thread", &started(), &mut failures);
        for (thread, turn) in [("other", "turn"), ("thread", "old")] {
            let event = serde_json::from_value(json!({
                "method": "item/agentMessage/delta",
                "params": {"threadId": thread, "turnId": turn, "itemId": "message", "delta": "progress"}
            })).expect("text delta notification");
            recovery.observe("thread", &event, &mut failures);
        }
        assert_eq!(
            recovery.observe("thread", &completed("failed", Some(400)), &mut failures),
            Some(Action::LimitReached)
        );
    }

    #[test]
    fn raw_inputs_and_compaction_items_are_not_model_progress() {
        let mut failures = 9;
        let mut recovery = Recovery::AwaitingContinue;
        recovery.observe("thread", &started(), &mut failures);
        for input in [
            json!({"type": "message", "role": "user", "content": []}),
            json!({"type": "message", "role": "developer", "content": []}),
            json!({"type": "context_compaction"}),
            json!({"type": "function_call_output", "output": "tool reply"}),
        ] {
            let event = serde_json::from_value(json!({
                "method": "rawResponseItem/completed",
                "params": {"threadId": "thread", "turnId": "turn", "item": input}
            }))
            .expect("raw item notification");
            recovery.observe("thread", &event, &mut failures);
        }
        recovery.observe(
            "thread",
            &item(json!({"type": "contextCompaction", "id": "compact"})),
            &mut failures,
        );
        assert_eq!(
            recovery.observe("thread", &completed("failed", Some(400)), &mut failures),
            Some(Action::LimitReached)
        );
    }

    #[test]
    fn inline_compaction_summaries_are_not_main_model_progress() {
        for model_progress_after_summary in [false, true] {
            let mut failures = 9;
            let mut recovery = Recovery::AwaitingContinue;
            recovery.observe("thread", &started(), &mut failures);
            let compaction_start = serde_json::from_value(json!({
                "method": "item/started",
                "params": {"threadId": "thread", "turnId": "turn", "startedAtMs": 1,
                    "item": {"type": "contextCompaction", "id": "inline-compact"}}
            }))
            .expect("compaction start notification");
            recovery.observe("thread", &compaction_start, &mut failures);
            let summary = serde_json::from_value(json!({
                "method": "rawResponseItem/completed",
                "params": {"threadId": "thread", "turnId": "turn", "item": {
                    "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "compaction summary"}]
                }}
            }))
            .expect("raw summary notification");
            recovery.observe("thread", &summary, &mut failures);
            assert_eq!(failures, 9);
            recovery.observe(
                "thread",
                &item(json!({"type": "contextCompaction", "id": "inline-compact"})),
                &mut failures,
            );
            if model_progress_after_summary {
                recovery.observe(
                    "thread",
                    &item(json!({"type": "agentMessage", "id": "answer", "text": "progress"})),
                    &mut failures,
                );
            }
            assert_eq!(
                recovery.observe("thread", &completed("failed", Some(400)), &mut failures),
                Some(if model_progress_after_summary {
                    Action::Compact
                } else {
                    Action::LimitReached
                })
            );
            assert_eq!(failures, if model_progress_after_summary { 0 } else { 10 });
        }
    }

    #[test]
    fn compaction_requires_an_installed_summary_and_preserves_the_counter() {
        for installed in [false, true] {
            let mut failures = 9;
            let mut recovery = Recovery::AwaitingCompact;
            recovery.observe("thread", &started(), &mut failures);
            if installed {
                recovery.observe(
                    "thread",
                    &item(json!({"type": "contextCompaction", "id": "compact"})),
                    &mut failures,
                );
            }
            assert_eq!(
                recovery.observe("thread", &completed("completed", None), &mut failures),
                Some(if installed {
                    Action::Fork {
                        compact_turn: "turn".into(),
                    }
                } else {
                    Action::Stopped
                })
            );
            assert_eq!(failures, 9);
        }
        for status in ["failed", "interrupted"] {
            let mut recovery = Recovery::AwaitingCompact;
            let mut failures = 9;
            recovery.observe("thread", &started(), &mut failures);
            recovery.observe(
                "thread",
                &item(json!({"type": "contextCompaction", "id": "compact"})),
                &mut failures,
            );
            assert_eq!(
                recovery.observe("thread", &completed(status, Some(400)), &mut failures),
                Some(Action::Stopped)
            );
            assert_eq!(
                recovery.observe("thread", &completed(status, Some(400)), &mut failures),
                None
            );
        }
    }

    #[test]
    fn manual_turns_and_normal_completion_reset_the_counter() {
        let mut failures = 9;
        let mut recovery = Recovery::Idle;
        recovery.observe("thread", &started(), &mut failures);
        assert_eq!(failures, 0);
        assert_eq!(
            recovery.observe("thread", &completed("failed", Some(400)), &mut failures),
            Some(Action::Compact)
        );
        for (status, code) in [
            ("completed", None),
            ("interrupted", None),
            ("interrupted", Some(400)),
        ] {
            let mut recovery = Recovery::AwaitingContinue;
            failures = 9;
            recovery.observe("thread", &started(), &mut failures);
            assert_eq!(
                recovery.observe("thread", &completed(status, code), &mut failures),
                None
            );
            assert_eq!(failures, 0);
        }
    }
}
