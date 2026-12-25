//! What an extension's answer, a bad part of its state, or a server that does not answer may do.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseEventKind};
use serde_json::{json, Value};
use vibe_rs::commands::CommandEvent;
use vibe_rs::extension_ui;
use vibe_rs::session_state::{adopt, Adopt};

use crate::support::wired::Wired;
use crate::support::{messages, mouse, render, rows, session_state};

/// Run `/work` in the session shown; the session its answer names.
async fn answer_to_work(wired: &mut Wired) -> String {
    let name = "work".to_owned();
    assert!(vibe_rs::commands::extension::run(
        &wired.app,
        &wired.client,
        name,
        String::new()
    ));
    let Some(CommandEvent::Extension { session_id, .. }) = wired.commands.recv().await else {
        panic!("the command answers")
    };
    session_id
}

fn move_to(wired: &mut Wired, session: &str, mode: Adopt) {
    let state = session_state(session, Vec::new());
    adopt(&mut wired.app, &wired.client, &state, mode);
}

/// The texts shown and the methods sent once the answer to `/work` lands.
async fn land(wired: &mut Wired, session: &str) -> (Vec<String>, Vec<String>) {
    wired.sent_frames().await;
    let answer = json!({"text": "Done.", "prompt": "Review it", "then": "reload"});
    let answer = Ok(serde_json::from_value(answer).unwrap());
    vibe_rs::commands::extension::apply(&mut wired.app, &wired.client, session, answer);
    let texts = messages(&wired.app).into_iter().map(|(_, text)| text);
    (texts.collect(), wired.sent_methods().await)
}

#[tokio::test]
async fn a_command_that_answers_in_another_session_does_nothing_there() {
    let mut wired = Wired::ready();
    let session = answer_to_work(&mut wired).await;
    move_to(&mut wired, "other", Adopt::Replace);

    let (texts, sent) = land(&mut wired, &session).await;
    assert!(texts.is_empty(), "{texts:?}");
    assert!(sent.is_empty(), "{sent:?}");
}

#[tokio::test]
async fn a_command_answers_the_conversation_a_compaction_moved_on() {
    let mut wired = Wired::ready();
    let session = answer_to_work(&mut wired).await;
    move_to(&mut wired, "compacted", Adopt::Handoff);
    move_to(&mut wired, "compacted-again", Adopt::Handoff);

    let (texts, sent) = land(&mut wired, &session).await;
    assert_eq!(texts, ["Done.", "Review it"]);
    assert!(
        sent.contains(&"session/turn/enqueue".to_owned()),
        "{sent:?}"
    );

    // Back in a session that shares no history with it, the old id is a foreign one.
    move_to(&mut wired, "other", Adopt::Replace);
    assert!(!wired.app.is_conversation("session"));
}

#[tokio::test]
async fn a_command_answered_while_its_session_is_cleared_does_nothing() {
    let mut wired = Wired::ready();
    let session = answer_to_work(&mut wired).await;
    wired.submit("/clear");
    assert!(wired.app.clearing.is_some());

    let (texts, _) = land(&mut wired, &session).await;
    assert!(!texts.contains(&"Done.".to_owned()), "{texts:?}");
}

fn state_with_bad_parts() -> Value {
    let dialog = |id: &str| json!({"id": id, "extension": "demo", "title": "Which?"});
    let card = |start: i64| {
        let diff = json!({"kind": "diff", "old": "a", "new": "b", "startLine": start});
        json!({"revision": 1, "card": {"title": [{"text": "Card"}], "rows": [diff]}})
    };
    json!({
        "sessionId": "session",
        "status": ["fine", 3],
        "dialogs": [{"id": "bad"}, dialog("one")],
        "panels": [{"title": "Broken", "rows": [{"kind": "new"}]}, {"title": "Panel", "rows": []}],
        "screen": {"id": "no rows"},
        "holdsCompaction": true,
        "cards": {"bad": card(-1), "call": card(1)},
    })
}

fn assert_good_parts_show(wired: &Wired) {
    let app = &wired.app;
    assert_eq!(app.extension_ui.status, ["fine"]);
    assert!(app.question_app.open, "the good dialog asks");
    let panels = app.extension_ui.panels.iter();
    assert_eq!(
        panels.map(|p| p.title.as_str()).collect::<Vec<_>>(),
        ["Panel"]
    );
    assert!(app.extension_ui.screen.is_none());
    let card = |id| app.view.transcript.entry_by_id(id).unwrap().card.is_some();
    assert_eq!((card("bad"), card("call")), (false, true));
}

fn with_calls(status: vibe_rs::app::Status) -> Wired {
    let mut wired = Wired::with_status(status);
    for call in ["bad", "call"] {
        let entry = json!({"id": call, "type": "effect", "toolCallId": call,
            "detail": {"kind": "tool"}, "state": {"status": "completed"}});
        wired.app.view.transcript.add(&json!({"entry": entry}));
    }
    wired
}

#[tokio::test]
async fn a_part_that_cannot_be_read_does_not_hide_the_others_in_an_update() {
    let mut wired = with_calls(vibe_rs::app::Status::Ready);
    wired.notify("extensions/ui/updated", state_with_bad_parts());
    assert_good_parts_show(&wired);
}

#[tokio::test]
async fn a_part_that_cannot_be_read_does_not_hide_the_others_in_a_read() {
    let mut wired = with_calls(vibe_rs::app::Status::Ready);
    let answer = |_: &Value| Some(Ok(state_with_bad_parts()));
    let (client, _frames) = vibe_rs::server::Client::stub_with_responder(answer);
    wired.client = std::sync::Arc::new(client);
    let runtime = json!({"runtime": {"extensionsActive": true}});
    extension_ui::apply_runtime(&mut wired.app, &runtime);

    extension_ui::read(&wired.app, &wired.client);
    let read = wired.events.recv().await.unwrap();
    vibe_rs::ui_event::apply(&mut wired.app, &wired.client, read);
    assert_good_parts_show(&wired);
}

#[tokio::test]
async fn a_dialog_whose_answer_fails_is_asked_for_again() {
    let mut wired = Wired::ready();
    let runtime = json!({"runtime": {"extensionsActive": true}});
    extension_ui::apply_runtime(&mut wired.app, &runtime);

    let failed = extension_ui::Event::AnswerFailed("one".into(), "refused".into());
    extension_ui::apply_event(&mut wired.app, &wired.client, failed);
    assert_eq!(wired.sent_methods().await, ["extensions/ui/read"]);
}

/// Show the card `revision` of the one call; the title of the card it has then.
fn card_title(wired: &mut Wired, revision: u64, title: &str) -> String {
    let card = json!({"title": [{"text": title}], "rows": []});
    let cards = json!({"call": {"revision": revision, "card": card}});
    extension_ui::on_updated(&mut wired.app, &json!({"cards": cards}));
    let entry = wired.app.view.transcript.entry_by_id("e").unwrap();
    entry.card.unwrap().title[0].text.clone()
}

#[tokio::test]
async fn another_session_does_not_keep_the_cards_of_the_one_before() {
    let mut wired = Wired::ready();
    let call = json!({"id": "e", "type": "effect", "toolCallId": "call",
        "detail": {"kind": "tool"}, "state": {"status": "completed"}});
    let open = |wired: &mut Wired, id: &str, mode| {
        let state = session_state(id, vec![call.clone()]);
        adopt(&mut wired.app, &wired.client, &state, mode);
    };
    open(&mut wired, "original", Adopt::Replace);
    assert_eq!(card_title(&mut wired, 9, "original"), "original");
    open(&mut wired, "original", Adopt::Resync);
    assert_eq!(card_title(&mut wired, 5, "late"), "original");

    open(&mut wired, "fork", Adopt::Replace);
    assert_eq!(card_title(&mut wired, 5, "fork"), "fork");
}

fn screen_of(wired: &mut Wired) {
    let screen = json!({"id": "one", "extension": "demo", "title": "Files", "rows": []});
    extension_ui::on_updated(&mut wired.app, &json!({"screen": screen}));
    draw(wired);
}

fn draw(wired: &mut Wired) -> String {
    let drawn = rows(&render(80, 24, |frame| wired.app.draw(frame)));
    extension_ui::screen::tell_size(&mut wired.app, &wired.client);
    drawn[0].clone()
}

fn press(wired: &mut Wired, character: char) {
    let key = KeyEvent::new(KeyCode::Char(character), KeyModifiers::NONE);
    vibe_rs::event_loop::route_key(&mut wired.app, &wired.client, key);
}

/// The next request of a screen's events, by name or kind, after the server answered the last.
async fn taken(wired: &mut Wired) -> Vec<String> {
    let answered = wired.events.recv().await.unwrap();
    vibe_rs::ui_event::apply(&mut wired.app, &wired.client, answered);
    let request = wired.next_frame().await;
    let events = request["params"]["events"].as_array().unwrap().iter();
    let name = |event: &Value| event.get("name").unwrap_or(&event["kind"]).clone();
    events
        .map(|event| name(event).as_str().unwrap().to_owned())
        .collect()
}

#[tokio::test]
async fn a_wheel_step_gives_way_to_a_key_while_the_server_is_busy() {
    let mut wired = Wired::ready();
    screen_of(&mut wired);
    wired.next_frame().await;

    press(&mut wired, 'a');
    let (config_tx, _config_rx) = tokio::sync::mpsc::channel(1);
    for _ in 0..1_000 {
        let wheel = mouse(MouseEventKind::ScrollDown, 5, 5);
        vibe_rs::mouse::handle(&mut wired.app, &wired.client, &config_tx, wheel);
    }
    press(&mut wired, 'b');
    assert!(!draw(&mut wired).contains("keys are lost"));

    let events = taken(&mut wired).await;
    assert_eq!(events.len(), 256);
    assert_eq!((events[0].as_str(), events[255].as_str()), ("a", "b"));
}

#[tokio::test]
async fn a_screen_says_that_keys_are_lost_and_its_close_never_is() {
    let mut wired = Wired::ready();
    screen_of(&mut wired);
    wired.next_frame().await;

    for _ in 0..300 {
        press(&mut wired, 'a');
    }
    assert!(draw(&mut wired).contains("does not respond, keys are lost"));
    let close = KeyEvent::new(KeyCode::Char('c'), KeyModifiers::CONTROL);
    vibe_rs::event_loop::route_key(&mut wired.app, &wired.client, close);

    let events = taken(&mut wired).await;
    assert_eq!(events.len(), 257);
    assert_eq!(events.last().unwrap(), "close");
    screen_of(&mut wired);
    assert!(!draw(&mut wired).contains("keys are lost"));
}

#[tokio::test]
async fn of_the_sizes_a_busy_server_has_not_heard_only_the_last_is_sent() {
    let mut wired = Wired::ready();
    screen_of(&mut wired);
    wired.next_frame().await;
    for width in [60, 50, 40] {
        render(width, 24, |frame| wired.app.draw(frame));
        extension_ui::screen::tell_size(&mut wired.app, &wired.client);
    }
    let answered = wired.events.recv().await.unwrap();
    vibe_rs::ui_event::apply(&mut wired.app, &wired.client, answered);
    let request = wired.next_frame().await;
    let events = request["params"]["events"].as_array().unwrap();
    assert_eq!(events.len(), 1, "{events:?}");
    assert_eq!(events[0]["width"], 38);
}
