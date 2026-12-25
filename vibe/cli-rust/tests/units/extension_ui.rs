//! Dialogs, status texts, shortcuts, panels and screens of Python extensions.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::{json, Value};
use vibe_rs::app::{App, Status};
use vibe_rs::extension_ui;
use vibe_rs::question_app::{self, QuestionSource};

use crate::support::wired::Wired;
use crate::support::{bottom_bar_row, down, render, rows, up, with_status};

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

#[test]
fn the_gauge_counts_against_the_whole_window_while_an_extension_holds_compactions() {
    let mut app = app();
    app.session.tokens = (23_000, 256_000);
    let runtime = json!({"runtime": {"extensionsActive": true, "modelContextWindow": 1_000_000}});
    extension_ui::apply_runtime(&mut app, &runtime);
    assert_eq!(extension_ui::context_gauge(&app), (23_000, 256_000));

    extension_ui::on_updated(&mut app, &json!({"holdsCompaction": true}));
    assert_eq!(extension_ui::context_gauge(&app), (23_000, 1_000_000));
    let footer = bottom_bar_row(&mut app, 100);
    assert!(footer.contains("23k/1M"), "{footer:?}");

    update(&mut app, &[], &[]);
    assert_eq!(extension_ui::context_gauge(&app), (23_000, 256_000));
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

fn text(text: &str) -> Value {
    json!([{"text": text, "style": "bold accent"}])
}

fn show(app: &mut App, panels: Value, screen: Value) {
    let params = json!({"sessionId": "root", "status": [], "dialogs": [], "panels": panels, "screen": screen});
    extension_ui::on_updated(app, &params);
}

fn screen(id: &str) -> Value {
    json!({"id": id, "extension": "demo", "title": "Files", "rows": [
        {"kind": "line", "left": text("a long name of a file"), "right": text("+10"), "selected": true},
        {"kind": "meter", "fraction": 0.5, "style": "warning"},
    ]})
}

/// What the event loop does for one frame.
fn frame(wired: &mut Wired, width: u16) -> Vec<String> {
    let drawn = rows(&render(width, 24, |frame| wired.app.draw(frame)));
    extension_ui::screen::tell_size(&mut wired.app, &wired.client);
    drawn
}

#[tokio::test]
async fn panels_stand_beside_the_conversation_and_a_click_runs_the_command_of_a_row() {
    let mut wired = Wired::ready();
    let panels = json!([{"extension": "demo", "title": "Agents", "rows": [
        {"kind": "line", "left": text("explore reads the long documentation of the project"), "command": "agents open 3"},
        {"kind": "line", "left": text("tokens"), "right": text("12k")},
    ]}]);
    show(&mut wired.app, panels, Value::Null);

    let hidden = frame(&mut wired, 99).join("\n");
    assert!(
        !hidden.contains("Agents"),
        "the conversation needs the room"
    );
    let wide = frame(&mut wired, 120);
    assert!(
        wide[0].ends_with(&format!("│ {:<38}", "Agents")),
        "{:?}",
        wide[0]
    );
    assert!(
        wide[2].contains("│ of the project"),
        "it wraps: {:?}",
        wide[2]
    );
    let last = wide.iter().find(|row| row.contains("tokens")).unwrap();
    assert!(last.ends_with("12k "), "{last:?}");

    let (tx, _rx) = tokio::sync::mpsc::channel(1);
    for (y, runs) in [(0, false), (2, true)] {
        for event in [down(90, y), up(90, y)] {
            vibe_rs::mouse::handle(&mut wired.app, &wired.client, &tx, event);
        }
        let sent = wired.sent_frames().await;
        let command = sent
            .iter()
            .find(|frame| frame["method"] == "extensions/command");
        assert_eq!(command.is_some(), runs);
        if let Some(command) = command {
            assert_eq!(command["params"]["name"], "agents");
            assert_eq!(command["params"]["args"], "open 3");
        }
    }

    wired.app.todo_sidebar.open = true;
    let both = frame(&mut wired, 120).join("\n");
    assert!(both.contains("Todos") && both.contains("Agents"));
}

#[tokio::test]
async fn a_screen_hears_its_size_first_and_then_every_key_in_order() {
    let mut wired = Wired::ready();
    show(&mut wired.app, json!([]), screen("one"));
    let press = |wired: &mut Wired, code, modifiers| {
        let key = KeyEvent::new(code, modifiers);
        vibe_rs::event_loop::route_key(&mut wired.app, &wired.client, key);
    };

    let drawn = frame(&mut wired, 40);
    assert!(drawn[0].starts_with(" Files  demo"), "{:?}", drawn[0]);
    assert!(drawn[0].ends_with("Ctrl+C close "), "{:?}", drawn[0]);
    assert_eq!(drawn[2], format!(" {:<34} +10 ", "a long name of a file"));
    frame(&mut wired, 40);
    // The first request is not answered yet for the client.
    press(&mut wired, KeyCode::Char('a'), KeyModifiers::NONE);
    press(&mut wired, KeyCode::BackTab, KeyModifiers::SHIFT);
    press(&mut wired, KeyCode::Up, KeyModifiers::SHIFT);
    press(&mut wired, KeyCode::Char('x'), KeyModifiers::CONTROL);
    vibe_rs::event_loop::route_paste(&mut wired.app, &wired.client, "two words".into());

    let sent = wired.sent_frames().await;
    let [first] = sent.as_slice() else {
        panic!("one at a time: {sent:?}")
    };
    assert_eq!(
        first["params"]["events"],
        json!([{"kind": "resize", "width": 38, "height": 22, "screenId": "one"}])
    );
    let answered = wired.events.recv().await.unwrap();
    vibe_rs::ui_event::apply(&mut wired.app, &wired.client, answered);
    let next = wired.next_frame().await;
    let events = next["params"]["events"].as_array().unwrap();
    let keys: Vec<_> = events
        .iter()
        .map(|event| {
            (
                event["name"].as_str().unwrap(),
                event["text"].as_str().unwrap(),
            )
        })
        .collect();
    let expected = [
        ("a", "a"),
        ("shift+tab", ""),
        ("shift+up", ""),
        ("ctrl+x", ""),
        ("paste", "two words"),
    ];
    assert_eq!(keys, expected);
}

#[tokio::test]
async fn ctrl_c_closes_a_screen_without_its_extension() {
    let mut wired = Wired::answering_only(&[]);
    show(&mut wired.app, json!([]), screen("one"));
    frame(&mut wired, 40);

    let key = KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL);
    let quits = vibe_rs::event_loop::route_key(&mut wired.app, &wired.client, key);
    assert!(!quits);
    // A state that crossed the key on its way.
    show(&mut wired.app, json!([]), screen("one"));
    assert!(wired.app.extension_ui.screen.is_none());
    show(&mut wired.app, json!([]), screen("below"));
    assert!(wired.app.extension_ui.screen.is_some());
}

fn show_card(app: &mut App, revision: u64, title: Option<&str>) {
    let card = title.map(|title| json!({"title": [{"text": title}], "rows": []}));
    let cards = json!({"call": {"revision": revision, "card": card}});
    let params = json!({"sessionId": "root", "status": [], "dialogs": [], "cards": cards});
    extension_ui::on_updated(app, &params);
}

#[test]
fn a_card_shows_before_and_after_its_call_arrives_and_only_a_newer_one_replaces_it() {
    let mut app = app();
    let title = |app: &App| {
        let entry = app.view.transcript.entry_by_id("effect").unwrap();
        assert!(
            entry.group.is_none() || entry.card.is_none(),
            "a group would hide it"
        );
        entry.card.map(|card| card.title[0].text.clone())
    };
    show_card(&mut app, 5, Some("early"));
    for id in ["other", "effect"] {
        let call = if id == "effect" { "call" } else { "none" };
        let entry = json!({"id": id, "type": "effect", "toolCallId": call,
            "detail": {"kind": "tool"}, "state": {"status": "completed"}});
        app.view.transcript.add(&json!({"entry": entry}));
    }
    assert_eq!(title(&app).as_deref(), Some("early"));

    let before = app.view.transcript.revision();
    show_card(&mut app, 7, Some("late"));
    assert!(
        app.view.transcript.revision() > before,
        "it is painted again"
    );
    show_card(&mut app, 6, Some("crossed the last one on its way"));
    assert_eq!(title(&app).as_deref(), Some("late"));

    show_card(&mut app, 8, None);
    assert_eq!(title(&app), None);
}
