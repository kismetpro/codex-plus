use super::ResponsesStreamRequest;
use super::ResponsesStreamRetryState;
use super::compaction_retry_delay;
use super::handle_response_stream_error;
use super::log_retry;
use super::should_report_first_websocket_retry;
use crate::realtime_history::RealtimeHistoryState;
use crate::session::step_context::StepContext;
use crate::session::tests::make_session_and_context;
use codex_analytics::CompactionPhase;
use codex_async_utils::OrCancelExt;
use codex_http_client::RetryAfter;
use codex_protocol::error::CodexErr;
use codex_protocol::error::CodexErrorDetails;
use codex_protocol::error::RetryLimitReachedError;
use codex_protocol::error::UnexpectedResponseError;
use http::StatusCode;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::Mutex;
use tokio::time::Instant;
use tracing_test::internal::MockWriter;

#[test]
fn compaction_backoff_is_exponential_and_capped() {
    let delays = (1..=10).map(compaction_retry_delay).collect::<Vec<_>>();
    assert_eq!(
        delays,
        [1, 2, 4, 8, 16, 30, 30, 30, 30, 30].map(Duration::from_secs)
    );
    assert_eq!(compaction_retry_delay(u64::MAX), Duration::from_secs(30));
}

#[test_case::test_case(ResponsesStreamRequest::LocalCompaction(CompactionPhase::PreTurn); "local pre turn")]
#[test_case::test_case(ResponsesStreamRequest::LocalCompaction(CompactionPhase::MidTurn); "local mid turn")]
#[test_case::test_case(ResponsesStreamRequest::LocalCompaction(CompactionPhase::StandaloneTurn); "local standalone")]
#[test_case::test_case(ResponsesStreamRequest::LocalCompaction(CompactionPhase::PostTurn); "local post turn")]
#[test_case::test_case(ResponsesStreamRequest::RemoteCompactionV2(CompactionPhase::PreTurn); "remote pre turn")]
#[test_case::test_case(ResponsesStreamRequest::RemoteCompactionV2(CompactionPhase::MidTurn); "remote mid turn")]
#[test_case::test_case(ResponsesStreamRequest::RemoteCompactionV2(CompactionPhase::StandaloneTurn); "remote standalone")]
#[test_case::test_case(ResponsesStreamRequest::RemoteCompactionV2(CompactionPhase::PostTurn); "remote post turn")]
#[tokio::test]
async fn compaction_errors_stop_after_ten_retries(request: ResponsesStreamRequest) {
    let (session, turn) = make_session_and_context().await;
    let step = StepContext::for_test(Arc::new(turn));
    let mut client = session.services.model_client.new_session();
    let mut state = ResponsesStreamRetryState::default();
    tokio::time::pause();
    for attempt in 1..=11 {
        let before = Instant::now();
        let result = handle_response_stream_error(
            &mut state,
            CodexErr::InvalidRequest(format!("failure-{attempt}")).with_http_400(),
            &mut client,
            &session,
            &step,
            request,
        )
        .await;
        if attempt <= 10 {
            result.expect("compaction failure should retry");
            assert_eq!(state.retries, attempt);
            assert!(Instant::now() - before >= compaction_retry_delay(attempt));
        } else {
            let error = result.expect_err("eleventh failed attempt must stop");
            assert_eq!(error.to_string(), "failure-11");
            assert!(error.is_http_400());
            assert_eq!(state.retries, 10);
            assert_eq!(Instant::now(), before);
        }
    }
}

#[tokio::test]
async fn compaction_retries_provider_errors_and_invalid_summaries() {
    let (session, turn) = make_session_and_context().await;
    let step = StepContext::for_test(Arc::new(turn));
    let mut client = session.services.model_client.new_session();
    tokio::time::pause();
    for error in [
        CodexErr::InvalidRequest("provider HTTP 400".into()),
        CodexErr::InternalServerError,
        CodexErr::ServerOverloaded,
        CodexErr::QuotaExceeded,
        CodexErr::Stream("stream interrupted".into()),
        CodexErr::Fatal("Compaction completed without an assistant summary".into()),
    ] {
        let mut state = ResponsesStreamRetryState::default();
        handle_response_stream_error(
            &mut state,
            error,
            &mut client,
            &session,
            &step,
            ResponsesStreamRequest::LocalCompaction(CompactionPhase::StandaloneTurn),
        )
        .await
        .expect("each compaction starts with a fresh retry budget");
        assert_eq!(state.retries, 1);
    }
}

#[tokio::test]
async fn compaction_backoff_respects_server_deadlines() {
    let (session, turn) = make_session_and_context().await;
    let step = StepContext::for_test(Arc::new(turn));
    let mut client = session.services.model_client.new_session();
    let mut state = ResponsesStreamRetryState::default();
    tokio::time::pause();
    let advice = RetryAfter::from_delay(Duration::from_secs(12)).expect("retry deadline");
    handle_response_stream_error(
        &mut state,
        CodexErr::ServerOverloaded.with_retry_after(advice),
        &mut client,
        &session,
        &step,
        ResponsesStreamRequest::LocalCompaction(CompactionPhase::PreTurn),
    )
    .await
    .expect("retry after the provider deadline");
    assert!(Instant::now() >= advice.deadline());
    assert_eq!(state.retries, 1);
}

#[tokio::test]
async fn compaction_backoff_can_be_cancelled() {
    let (session, turn) = make_session_and_context().await;
    let step = StepContext::for_test(Arc::new(turn));
    let mut client = session.services.model_client.new_session();
    let mut state = ResponsesStreamRetryState::default();
    tokio::time::pause();
    let retry = handle_response_stream_error(
        &mut state,
        CodexErr::InvalidRequest("provider rejection".into()),
        &mut client,
        &session,
        &step,
        ResponsesStreamRequest::LocalCompaction(CompactionPhase::StandaloneTurn),
    )
    .or_cancel(&step.turn_cancellation);
    tokio::pin!(retry);
    assert!(futures::poll!(&mut retry).is_pending());
    step.turn_cancellation.cancel();
    assert!(retry.await.is_err());
}

#[tokio::test]
async fn compaction_does_not_retry_explicit_stop_controls() {
    let (session, turn) = make_session_and_context().await;
    let step = StepContext::for_test(Arc::new(turn));
    let mut client = session.services.model_client.new_session();
    tokio::time::pause();
    for error in [
        CodexErr::TurnAborted,
        CodexErr::Interrupted,
        CodexErr::SessionBudgetExceeded,
        CodexErr::new(CodexErrorDetails::InferenceHookDenied {
            message: "stop requested by hook".into(),
        }),
        CodexErr::UsageAccountingFailed("unsettled request".into()),
    ] {
        let mut state = ResponsesStreamRetryState::default();
        let before = Instant::now();
        assert!(
            handle_response_stream_error(
                &mut state,
                error,
                &mut client,
                &session,
                &step,
                ResponsesStreamRequest::LocalCompaction(CompactionPhase::PreTurn),
            )
            .await
            .is_err()
        );
        assert_eq!(state.retries, 0);
        assert_eq!(Instant::now(), before);
    }
}

#[tokio::test]
async fn sampling_invalid_requests_remain_terminal() {
    let (session, turn) = make_session_and_context().await;
    let step = StepContext::for_test(Arc::new(turn));
    let mut client = session.services.model_client.new_session();
    let mut state = ResponsesStreamRetryState::default();
    assert!(
        handle_response_stream_error(
            &mut state,
            CodexErr::InvalidRequest("provider rejection".into()),
            &mut client,
            &session,
            &step,
            ResponsesStreamRequest::Sampling,
        )
        .await
        .is_err()
    );
    assert_eq!(state.retries, 0);
}

// Debug builds also notify on short reconnects. Exercise the release decision directly.
#[tokio::test(start_paused = true)]
async fn first_websocket_retry_notice_requires_a_long_server_delay() {
    let limit = |status| {
        CodexErr::RetryLimit(RetryLimitReachedError {
            status,
            request_id: None,
        })
    };
    let delay = Duration::from_secs(10);
    let deadline = RetryAfter::from_delay(delay).expect("valid deadline");
    let err = limit(StatusCode::TOO_MANY_REQUESTS);
    assert!(!should_report_first_websocket_retry(&err, delay));
    let err = err.with_retry_after(deadline);
    assert!(should_report_first_websocket_retry(&err, delay));
    assert!(should_report_first_websocket_retry(
        &CodexErr::ServerOverloaded.with_retry_after(deadline),
        delay
    ));
    for other in [
        limit(StatusCode::SERVICE_UNAVAILABLE),
        CodexErr::QuotaExceeded,
    ] {
        assert!(!should_report_first_websocket_retry(
            &other.with_retry_after(deadline),
            delay
        ));
    }
    tokio::time::advance(Duration::from_millis(1)).await;
    assert!(!should_report_first_websocket_retry(
        &err,
        err.retry_delay(/*retry_count*/ 1).expect("server advice")
    ));
}

#[test_case::test_case(ResponsesStreamRequest::Sampling; "sampling")]
#[test_case::test_case(ResponsesStreamRequest::LocalCompaction(CompactionPhase::PreTurn); "local compaction")]
#[tokio::test]
async fn retry_logs_context_without_provider_details(request: ResponsesStreamRequest) {
    let (_session, turn_context) = make_session_and_context().await;
    let buffer: &'static std::sync::Mutex<Vec<u8>> =
        Box::leak(Box::new(std::sync::Mutex::new(Vec::new())));
    let subscriber = tracing_subscriber::fmt()
        .with_ansi(false)
        .with_max_level(tracing::Level::WARN)
        .with_writer(MockWriter::new(buffer))
        .finish();
    let _subscriber_guard = tracing::subscriber::set_default(subscriber);

    let err = CodexErr::UnexpectedStatus(UnexpectedResponseError {
        status: StatusCode::BAD_GATEWAY,
        body: "private response body".into(),
        user_message: None,
        url: Some("https://provider.test/responses?api_key=private-key".into()),
        cf_ray: None,
        request_id: None,
        identity_authorization_error: None,
        identity_error_code: None,
    });
    log_retry(
        request,
        &turn_context,
        &err,
        /*retries*/ 2,
        /*max_retries*/ 5,
        Duration::from_secs(1),
    );

    let logs = String::from_utf8(
        buffer
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clone(),
    )
    .expect("retry log should be valid utf-8");
    assert!(logs.contains(&format!("request={request:?}")));
    assert!(logs.contains(&format!("turn_id={}", turn_context.sub_id)));
    assert!(logs.contains("retries=2"));
    assert!(logs.contains("max_retries=5"));
    assert!(logs.contains("delay=1s"));
    assert!(logs.contains("error_kind=\"unexpected_status\""));
    assert!(logs.contains("http_status_code=502"));
    assert!(!logs.contains("private-key"));
    assert!(!logs.contains("private response body"));
}

#[tokio::test]
async fn websocket_recovery_waits_for_server_deadline_and_next_request() {
    let (session, turn) = make_session_and_context().await;
    let client = &session.services.model_client;
    let mut stream = client.new_session();
    tokio::time::pause();
    let advice = RetryAfter::from_delay(Duration::from_mins(10)).expect("retry deadline");
    let error = CodexErr::ServerOverloaded.with_retry_after(advice);
    assert!(stream.try_switch_fallback_transport(&turn.session_telemetry, &error));

    tokio::time::advance(Duration::from_mins(5)).await;
    client.retry_websocket_at_request_start();
    assert!(!client.responses_websocket_enabled());

    tokio::time::advance(Duration::from_mins(5)).await;
    // A 426 on the HTTP POST is not a WebSocket handshake rejection.
    let http_error = CodexErr::UnexpectedStatus(UnexpectedResponseError {
        status: StatusCode::UPGRADE_REQUIRED,
        body: String::new(),
        user_message: None,
        url: None,
        cf_ray: None,
        request_id: None,
        identity_authorization_error: None,
        identity_error_code: None,
    });
    assert!(!stream.try_switch_fallback_transport(&turn.session_telemetry, &http_error));
    assert!(!client.responses_websocket_enabled());
    client.retry_websocket_at_request_start();
    assert!(client.responses_websocket_enabled());
}

/// Time spent reporting a retry must count toward the server's original deadline.
#[tokio::test]
#[expect(
    clippy::await_holding_invalid_type,
    reason = "test holds the event-delivery lock to delay notification while virtual time advances"
)]
async fn stream_retry_preserves_deadline_across_delayed_notification() {
    let (mut session, turn_context) = make_session_and_context().await;
    let step_context = StepContext::for_test(Arc::new(turn_context));
    session.realtime_history = Some(Mutex::new(RealtimeHistoryState::default()));
    let mut client_session = session.services.model_client.new_session();
    // The second retry emits a notification even when release builds hide the first.
    let mut retry_state = ResponsesStreamRetryState {
        retries: 1,
        ..Default::default()
    };

    tokio::time::pause();
    let advice = RetryAfter::from_delay(Duration::from_secs(10)).expect("retry deadline");
    tokio::time::advance(Duration::from_secs(4)).await;

    // Hold the event-delivery lock so reporting the error consumes part of the deadline.
    let history_guard = session.realtime_history.as_ref().unwrap().lock().await;
    let retry = handle_response_stream_error(
        &mut retry_state,
        CodexErr::InternalServerError.with_retry_after(advice),
        &mut client_session,
        &session,
        &step_context,
        ResponsesStreamRequest::Sampling,
    );
    tokio::pin!(retry);
    assert!(futures::poll!(&mut retry).is_pending());
    tokio::time::advance(Duration::from_secs(4)).await;
    drop(history_guard);

    assert!(futures::poll!(&mut retry).is_pending());
    tokio::time::advance(Duration::from_secs(1)).await;
    assert!(futures::poll!(&mut retry).is_pending());
    retry.await.expect("retry should be allowed");
    // Tokio rounds timer deadlines up to the next millisecond.
    let resumed_at = Instant::now();
    assert!(
        (advice.deadline()..=advice.deadline() + Duration::from_millis(1)).contains(&resumed_at),
        "retry resumed at {resumed_at:?}, expected {advice:?}"
    );
}
