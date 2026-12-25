//! The edit diff of the open approval is built once, not for every frame.

use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::approval::{apply_event, Event};

use crate::approval_outside_scope::open_callback;
use crate::support::{redraw, row, with_status};

fn drawn(app: &mut App) -> String {
    let buffer = redraw(app);
    (0..buffer.area.height).map(|y| row(&buffer, y)).collect()
}

/// Where the built rows are: the same place for the same rows.
fn built(app: &App) -> *const () {
    let (_, rows) = app.approval.detail_diff.as_ref().expect("a diff");
    rows.as_ptr().cast()
}

#[tokio::test]
async fn an_open_approval_builds_its_diff_again_only_when_the_edit_changes() {
    let mut app = with_status(Status::Ready);
    let input = json!({"filePath": "a.py", "oldString": "one", "newString": "two"});
    let effect = json!({"kind": "file_edit", "toolName": "edit", "input": input});
    open_callback(&mut app, "first", json!({"effect": effect}));
    assert!(drawn(&mut app).contains("+ two"));
    let first = built(&app);
    drawn(&mut app);
    assert_eq!(built(&app), first);

    let changes = json!([{"startLine": 3, "oldText": "one", "newText": "three"}]);
    let output = json!({"file": "a.py", "occurrences": changes});
    let preview = Event::Preview {
        callback_id: "first".into(),
        output: serde_json::from_value(output).unwrap(),
    };
    apply_event(&mut app, preview);
    let shown = drawn(&mut app);
    assert!(
        shown.contains("+ three") && !shown.contains("+ two"),
        "{shown}"
    );
}
