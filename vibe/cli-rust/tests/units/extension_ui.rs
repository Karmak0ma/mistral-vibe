//! Dialogs, status texts and shortcuts of Python extensions.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::extension_ui;
use vibe_rs::question_app::{self, QuestionSource};

use crate::support::wired::Wired;
use crate::support::{bottom_bar_row, with_status};

fn app() -> App {
    let mut app = with_status(Status::Ready);
    app.session.session_id = Some("root".into());
    app
}

fn dialog(id: &str) -> Value {
    json!({"id": id, "extension": "demo", "title": "Which?", "detail": "", "options": ["a", "b"]})
}

fn update(app: &mut App, status: &[&str], dialogs: &[&str]) {
    let dialogs: Vec<Value> = dialogs.iter().map(|id| dialog(id)).collect();
    let params = json!({"sessionId": "root", "status": status, "dialogs": dialogs});
    extension_ui::on_updated(app, &params);
}

fn open(app: &App) -> Option<&str> {
    match app
        .question_app
        .source
        .as_ref()
        .filter(|_| app.question_app.open)?
    {
        QuestionSource::Extension(id) => Some(id),
        QuestionSource::Callback(address) => Some(&address.callback_id),
    }
}

#[test]
fn the_dialogs_on_screen_follow_the_state_of_the_server() {
    let mut app = app();
    update(&mut app, &[], &["one", "two"]);
    update(&mut app, &["busy"], &["one", "two"]);
    assert_eq!(open(&app), Some("one"));
    assert_eq!(app.question_app.pending.len(), 1, "none is queued twice");

    update(&mut app, &[], &["two"]);
    assert_eq!(open(&app), Some("two"));
    update(&mut app, &[], &[]);
    assert_eq!(open(&app), None);
}

#[test]
fn a_dialog_closes_when_its_session_is_left_and_not_when_a_subagent_ends() {
    let mut app = app();
    update(&mut app, &[], &["one"]);

    question_app::dismiss_sessions(&mut app, |session| session == Some("child"));
    assert_eq!(open(&app), Some("one"));
    question_app::dismiss_sessions(&mut app, |session| session == Some("root"));
    assert_eq!(open(&app), None);
}

#[tokio::test]
async fn an_answered_dialog_stays_closed_when_an_older_state_still_lists_it() {
    let mut wired = Wired::generating();
    wired.app.session.session_id = Some("root".into());
    let (app, client) = (&mut wired.app, &wired.client);
    update(app, &[], &["one"]);
    app.question_app.mount_time = None;

    question_app::move_down(app);
    question_app::select(app, client);
    update(app, &["busy"], &["one"]);

    assert_eq!(open(app), None);
    let request = wired.next_frame().await;
    assert_eq!(request["method"], "extensions/ui/answer");
    assert_eq!(
        request["params"],
        json!({"sessionId": "root", "dialogId": "one", "answer": "b"})
    );
}

#[test]
fn a_status_text_shortens_the_path_and_outlives_the_sessions_hint() {
    let mut app = App::default();
    app.session.cwd = Some("/tmp/some/long/project".into());
    app.session.tokens = (23_000, 600_000);
    app.extension_ui.status = vec!["2 subagents".into(), "dcp saved 40k".into()];
    let mut row = |width| bottom_bar_row(&mut app, width);

    let wide = row(100);
    assert!(
        wide.starts_with("← sessions · /tmp/some/long/project "),
        "{wide:?}"
    );
    assert!(
        wide.contains(" 2 subagents · dcp saved 40k · ctx "),
        "{wide:?}"
    );
    let narrow = row(60);
    assert!(narrow.starts_with("…/"), "{narrow:?}");
    assert!(
        narrow.contains(" 2 subagents · dcp saved 40k · ctx "),
        "{narrow:?}"
    );
    let tiny = row(24);
    assert!(tiny.contains("ctx"), "{tiny:?}");
}

#[tokio::test]
async fn a_shortcut_runs_its_command_and_other_keys_do_not() {
    let mut wired = Wired::generating();
    wired.app.session.session_id = Some("root".into());
    let (app, client) = (&mut wired.app, &wired.client);
    app.extension_commands = serde_json::from_value(json!([
        {"name": "tasks", "description": "", "shortcut": "ctrl+down"},
        {"name": "side", "description": "", "shortcut": "alt+s"},
        {"name": "help", "description": "", "shortcut": "f2"},
    ]))
    .unwrap();
    let key = KeyEvent::new;

    for other in [
        key(KeyCode::Down, KeyModifiers::NONE),
        key(KeyCode::Char('s'), KeyModifiers::NONE),
        key(KeyCode::Char('f'), KeyModifiers::NONE),
    ] {
        assert!(!extension_ui::run_shortcut(app, client, &other));
    }
    for (pressed, name) in [
        (key(KeyCode::Down, KeyModifiers::CONTROL), "tasks"),
        (key(KeyCode::Char('s'), KeyModifiers::ALT), "side"),
        (key(KeyCode::F(2), KeyModifiers::NONE), "help"),
    ] {
        vibe_rs::event_loop::route_key(&mut wired.app, &wired.client, pressed);
        assert_eq!(wired.next_frame().await["params"]["name"], name);
    }
}

#[tokio::test]
async fn a_session_that_opens_reads_what_extensions_show_only_when_there_are_some() {
    use vibe_rs::session_state::{adopt, Adopt};
    let state = || {
        serde_json::from_value(json!({"eventId": 1, "session": {"id": "next"}, "history": []}))
            .unwrap()
    };

    for active in [false, true] {
        let mut wired = Wired::generating();
        let runtime = json!({"runtime": {"extensionsActive": active}});
        extension_ui::apply_runtime(&mut wired.app, &runtime);
        adopt(&mut wired.app, &wired.client, &state(), Adopt::Replace);

        let read = "extensions/ui/read".to_owned();
        assert_eq!(wired.sent_methods().await.contains(&read), active);
    }
}
