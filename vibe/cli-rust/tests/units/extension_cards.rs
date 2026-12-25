//! Cards of extensions in the transcript: how they fold, what a search finds and what a copy takes.

use std::collections::HashSet;

use serde_json::{json, Value};
use vibe_rs::app::App;
use vibe_rs::extension_ui;
use vibe_rs::selection::region;
use vibe_rs::session_nav;
use vibe_rs::transcript_search;

use crate::session_nav_support::{conversation, navigate};
use crate::support::{down, drag, redraw, row, send_mouse, up};

fn edit(status: &str) -> Value {
    json!({
        "id": "edit", "type": "effect", "toolCallId": "call", "generationStatus": "completed",
        "detail": {"kind": "file_edit", "toolName": "edit",
            "display": {"verb": "Editing", "message": "app.py"}},
        "state": {"status": status, "error": {"message": "no such text"}, "output": {
            "file": "app.py", "occurrences": [
                {"startLine": 12, "oldText": "secret old", "newText": "secret new"}]}},
    })
}

fn card(app: &mut App, revision: u64, card: Value) {
    let cards = json!({"call": {"revision": revision, "card": card}});
    extension_ui::on_updated(app, &json!({"cards": cards}));
}

fn line(text: &str) -> Value {
    json!({"kind": "line", "left": [{"text": text}]})
}

fn diff_card() -> Value {
    json!({"title": [{"text": "Deploy"}], "rows": [
        line("before the change"),
        {"kind": "diff", "old": "a = 1", "new": "a = 2", "path": "x.py", "startLine": 7},
    ]})
}

fn screen(app: &mut App) -> String {
    let buffer = redraw(app);
    let rows = (0..buffer.area.height).map(|y| row(&buffer, y).trim_end().to_owned());
    rows.collect::<Vec<_>>().join("\n")
}

#[test]
fn a_card_starts_closed_even_where_the_call_would_start_open() {
    let mut app = conversation(vec![edit("completed")], false);
    app.set_transcript_preview(5);
    assert!(screen(&mut app).contains("secret new"), "an edit opens");
    let rows = json!([line("three files")]);
    let expanded = json!([line("all of them")]);
    let shown = json!({"title": [{"text": "Edited"}], "rows": rows, "expanded": expanded});
    card(&mut app, 1, shown);

    let closed = screen(&mut app);
    assert!(
        closed.contains("⏵ Edited") && closed.contains("three files"),
        "{closed}"
    );
    assert!(
        !closed.contains("secret") && !closed.contains("all of them"),
        "{closed}"
    );
    let transcript = &app.view.transcript;
    assert!(transcript.expandable_ids().contains(&"edit".to_owned()));
    let revealed = transcript.toggle_fold(&mut app.view.expanded, "edit");
    assert_eq!(revealed, Some(true));
    app.view.transcript_cache.invalidate_layout();
    let open = screen(&mut app);
    assert!(
        open.contains("⏷ Edited") && open.contains("all of them"),
        "{open}"
    );
}

/// Folding a call by hand is stored as the opposite of its default, which a card turns.
#[test]
fn a_card_on_a_call_the_user_folded_starts_closed_too() {
    let mut app = conversation(vec![edit("completed")], false);
    app.set_transcript_preview(5);
    app.view.expanded.insert("edit".into());
    card(&mut app, 1, diff_card());
    let entry = app.view.transcript.entry_by_id("edit").unwrap();
    assert!(!entry.is_open(&app.view.expanded));

    card(&mut app, 2, Value::Null);
    let entry = app.view.transcript.entry_by_id("edit").unwrap();
    assert!(entry.is_open(&app.view.expanded));
}

#[test]
fn a_closed_card_still_shows_the_error_of_its_call() {
    for preview in [0, 5] {
        let mut app = conversation(vec![edit("failed")], false);
        app.set_transcript_preview(preview);
        card(&mut app, 1, diff_card());
        let shown = screen(&mut app);
        assert!(shown.contains("before the change"), "{shown}");
        assert!(shown.contains("no such text"), "{shown}");
    }
}

/// `(in the open body, only when closed, which match in the entry)` of each hit.
fn hits(app: &App, query: &str) -> Vec<(bool, bool, usize)> {
    let (_, hits) = transcript_search::index::search(&app.view.transcript, query, false);
    let each = hits.iter();
    each.map(|hit| (hit.in_body, hit.when_closed, hit.occurrence))
        .collect()
}

#[test]
fn a_search_finds_what_a_card_shows_and_not_the_result_it_hides() {
    let mut app = conversation(vec![edit("completed")], false);
    let mut own = diff_card();
    own["title"][0]["text"] = "Deploy needle".into();
    own["rows"][0] = line("needle in a row");
    own["expanded"] = json!([{"kind": "markdown", "text": "a **needle** and a needle"}]);
    card(&mut app, 1, own.clone());
    assert_eq!(hits(&app, "secret"), []);
    assert_eq!(hits(&app, "a = 2"), [(false, true, 0)]);
    let expected = [
        (false, false, 0),
        (false, true, 1),
        (true, false, 1),
        (true, false, 2),
    ];
    assert_eq!(hits(&app, "needle"), expected);

    // Without rows of its own for it, the open card shows the result.
    own["expanded"] = Value::Null;
    card(&mut app, 2, own);
    assert_eq!(hits(&app, "secret new"), [(true, false, 0)]);
}

#[test]
fn a_jump_folds_a_card_the_way_that_shows_the_match() {
    let mut app = conversation(vec![edit("completed")], false);
    let mut own = diff_card();
    own["expanded"] = json!([line("only inside")]);
    card(&mut app, 1, own);
    let find = |app: &mut App, query: &str| {
        transcript_search::command(app, query);
        app.view.expanded.contains("edit")
    };
    assert!(find(&mut app, "only inside"));
    assert!(!find(&mut app, "before the change"));
}

#[test]
fn a_copy_of_a_card_takes_no_line_numbers_and_signs() {
    let mut app = conversation(vec![edit("completed")], false);
    let mut own = diff_card();
    own["expanded"] = Value::Null;
    card(&mut app, 1, own);
    assert_eq!(
        copy_all(&mut app),
        "Deploy\nbefore the change\na = 1\na = 2"
    );

    // Open, it shows Vibe's own diff of the edit.
    app.view.expanded = HashSet::from(["edit".to_owned()]);
    app.view.transcript_cache.invalidate_layout();
    assert_eq!(copy_all(&mut app), "Deploy\nsecret old\nsecret new");
}

#[test]
fn c_on_a_card_copies_what_it_shows_and_not_the_result_it_hides() {
    let copied = |status: &str, expanded: Value| {
        let mut app = conversation(vec![edit(status)], false);
        let mut own = diff_card();
        own["expanded"] = expanded;
        card(&mut app, 1, own);
        navigate(&mut app);
        let item = session_nav::current(&app).cloned().expect("the call");
        let (transcript, _) = vibe_rs::subagents::active_transcript(&app);
        session_nav::text::shown(transcript, &item).unwrap_or_default()
    };
    let rows = json!([
        {"kind": "line", "left": [{"text": "app"}], "right": [{"text": "3 s"}]},
        {"kind": "markdown", "text": "It **works**."},
        {"kind": "diff", "old": "a = 1", "new": "a = 2"},
    ]);
    let shown = "app  3 s\nIt works.\na = 1\na = 2";
    assert_eq!(copied("completed", rows.clone()), shown);
    let failed = copied("failed", rows);
    assert!(
        failed.starts_with(shown) && failed.contains("no such text"),
        "{failed}"
    );
    // Open, it shows nothing. The closed one does.
    assert_eq!(
        copied("completed", json!([])),
        "before the change\na = 1\na = 2"
    );
    // Open, it shows the call's own result.
    assert!(copied("completed", Value::Null).contains("secret new"));
}

fn copy_all(app: &mut App) -> String {
    let buffer = redraw(app);
    let find = |text: &str| (0..24).find(|&y| row(&buffer, y).contains(text));
    let top = find("Deploy").unwrap();
    let last = (top..24).take_while(|&y| !row(&buffer, y).trim().is_empty());
    let bottom = last.last().unwrap();
    send_mouse(app, down(0, top));
    send_mouse(app, drag(70, bottom));
    redraw(app);
    let painted: String = region::extract_document(app).unwrap();
    send_mouse(app, up(70, bottom));
    app.selection.region = None;
    painted
}

fn show_card(app: &mut App, revision: u64, title: Option<&str>) {
    let card = title.map(|title| json!({"title": [{"text": title}], "rows": []}));
    let cards = json!({"call": {"revision": revision, "card": card}});
    let params = json!({"status": [], "dialogs": [], "cards": cards});
    extension_ui::on_updated(app, &params);
}

#[test]
fn a_card_shows_before_and_after_its_call_arrives_and_only_a_newer_one_replaces_it() {
    let mut app = App::default();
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
