use serde_json::json;

use super::{push_effect, EffectView};
use crate::server::EffectEntry;
use crate::ui::markdown::LinkedLines;

const WIDTH: u16 = 60;
const COMMAND: &str =
    "uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload --log-level debug";

fn rows(message: &str, suffix: &str, expanded: bool) -> Vec<String> {
    let effect: EffectEntry = serde_json::from_value(json!({
        "detail": {"kind": "shell", "display": {"verb": "Running", "message": message}},
        "state": {"status": "completed", "outputText": "ok",
            "output": {"stdout": "ok", "stderr": "", "output": "ok", "truncated": false},
            "display": {"success": true,
            "verb": "Started", "message": message, "suffix": suffix}}
    }))
    .unwrap();
    let view = EffectView {
        index: 0,
        rev: 0,
        in_progress: false,
        local: false,
        expanded,
        preview: 0,
        card: None,
    };
    let mut lines = LinkedLines::default();
    push_effect(&mut lines, &effect, view, None, 0, WIDTH, None);
    lines.lines().iter().map(ToString::to_string).collect()
}

fn fits(rows: &[String]) -> bool {
    rows.iter()
        .all(|row| row.chars().count() <= usize::from(WIDTH))
}

#[test]
fn collapsed_header_keeps_its_suffix_after_the_ellipsis() {
    let rows = rows(COMMAND, "(running)", false);
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert!(rows[0].ends_with("… (running)"), "{rows:?}");
    assert!(fits(&rows), "{rows:?}");
}

#[test]
fn expanded_header_ends_with_its_suffix_after_the_last_word() {
    let plain = rows(COMMAND, "", true);
    let tagged = rows(COMMAND, "(running)", true);
    assert!(plain.len() > 2, "{plain:?}");
    assert_eq!(tagged.len(), plain.len(), "{tagged:?}");
    let last = plain
        .iter()
        .rposition(|row| row.ends_with("debug"))
        .unwrap();
    for (index, (tagged, plain)) in tagged.iter().zip(&plain).enumerate() {
        let expected = match index == last {
            true => format!("{plain} (running)"),
            false => plain.clone(),
        };
        assert_eq!(tagged, &expected, "{index}");
    }
    assert!(fits(&tagged), "{tagged:?}");
}

#[test]
fn expanded_header_moves_a_suffix_that_does_not_fit_to_its_own_row() {
    let message = "a".repeat(95);
    let plain = rows(&message, "", true);
    let tagged = rows(&message, "(running)", true);
    let last = plain.iter().rposition(|row| row.ends_with('a')).unwrap();
    assert_eq!(tagged[..=last], plain[..=last], "{tagged:?}");
    // Same gutter and hang as the message row above it, then the suffix.
    let hang = tagged[last].trim_end_matches('a');
    assert_eq!(tagged[last + 1], format!("{hang}(running)"), "{tagged:?}");
    assert_eq!(tagged[last + 2..], plain[last + 1..], "{tagged:?}");
    assert!(fits(&tagged), "{tagged:?}");
}

fn running(message: &str, suffix: &str) -> LinkedLines {
    let effect: EffectEntry = serde_json::from_value(json!({
        "detail": {"kind": "shell", "display": {"verb": "Running",
            "message": message, "suffix": suffix}},
        "state": {"status": "running"}
    }))
    .unwrap();
    let view = EffectView {
        index: 0,
        rev: 0,
        in_progress: true,
        local: false,
        expanded: false,
        preview: 0,
        card: None,
    };
    let mut lines = LinkedLines::default();
    push_effect(&mut lines, &effect, view, None, 0, WIDTH, None);
    lines
}

#[test]
fn running_header_wraps_long_lines_under_the_message_column() {
    let lines = running(&format!("set -e\n{COMMAND}"), "");
    let rows: Vec<String> = lines.lines().iter().map(ToString::to_string).collect();
    assert_eq!(rows.len(), 3, "{rows:?}");
    assert!(fits(&rows), "{rows:?}");
    let hang = " ".repeat("■ Running ".chars().count());
    assert!(
        rows[1..].iter().all(|row| row.starts_with(&hang)),
        "{rows:?}"
    );
    // The command's own line opens a row; its wrapped rows fold back into it on copy.
    assert!(
        lines.folds()[1].is_some_and(|fold| fold.breaks),
        "{:?}",
        lines.folds()
    );
    assert!(
        lines.folds()[2].is_some_and(|fold| !fold.breaks),
        "{:?}",
        lines.folds()
    );
}

#[test]
fn running_header_ends_with_its_suffix_after_the_last_word() {
    let lines = running("line one\nline two", "(running)");
    let rows: Vec<String> = lines.lines().iter().map(ToString::to_string).collect();
    assert_eq!(rows.len(), 2, "{rows:?}");
    assert!(rows[0].ends_with("line one"), "{rows:?}");
    assert!(rows[1].ends_with("line two (running)"), "{rows:?}");
    assert!(
        lines.folds()[1].is_some_and(|fold| fold.breaks),
        "{:?}",
        lines.folds()
    );
}

#[test]
fn running_header_wraps_at_the_full_width_before_its_suffix() {
    let plain = running(COMMAND, "");
    let tagged = running(COMMAND, "(running)");
    let plain: Vec<String> = plain.lines().iter().map(ToString::to_string).collect();
    let rows: Vec<String> = tagged.lines().iter().map(ToString::to_string).collect();
    assert!(rows.len() > 1, "{rows:?}");
    assert_eq!(
        rows[..plain.len() - 1],
        plain[..plain.len() - 1],
        "{rows:?}"
    );
    assert!(rows.last().unwrap().ends_with(" (running)"), "{rows:?}");
    assert!(fits(&rows), "{rows:?}");
    // The wrapped rows fold back into the command on copy, with no suffix between them.
    assert!(
        tagged.folds()[1].is_some_and(|fold| !fold.breaks),
        "{:?}",
        tagged.folds()
    );
}

#[test]
fn an_expanded_header_with_a_huge_message_wraps_only_its_bounded_text() {
    let rows = rows(&"A".repeat(1_200_000), "", true);
    let painted: usize = rows.iter().map(|row| row.matches('A').count()).sum();
    assert!(fits(&rows));
    assert_eq!(painted, crate::utils::text::MESSAGE_MAX_CHARS);
    assert!(rows.iter().any(|row| row.contains("[truncated]")));
}

fn preview(kind: &str, status: &str, printed: usize) -> Vec<String> {
    let text: Vec<String> = (1..=printed).map(|n| format!("line {n}")).collect();
    let text = text.join("\n");
    let effect: EffectEntry = serde_json::from_value(json!({
        "detail": {"kind": kind, "display": {"verb": "Ran", "message": "x"}},
        "state": {"status": status, "outputText": text}
    }))
    .unwrap();
    let view = EffectView {
        index: 0,
        rev: 0,
        in_progress: status == "running",
        local: false,
        expanded: false,
        preview: 3,
        card: None,
    };
    let mut lines = LinkedLines::default();
    push_effect(&mut lines, &effect, view, None, 0, WIDTH, None);
    lines.lines()[1..].iter().map(ToString::to_string).collect()
}

/// A command and a running call show the end of their output, other calls the start.
#[test]
fn a_preview_counts_the_lines_it_leaves_out() {
    let end = [
        "│ … 97 earlier lines",
        "│ line 98",
        "│ line 99",
        "└ line 100",
    ];
    assert_eq!(preview("shell", "completed", 100), end);
    assert_eq!(preview("tool", "running", 100), end);
    let start = ["│ line 1", "│ line 2", "│ line 3", "└ … 97 more lines"];
    assert_eq!(preview("tool", "completed", 100), start);
}

#[test]
fn a_preview_shows_a_last_line_instead_of_counting_it() {
    let rows = ["│ line 1", "│ line 2", "│ line 3", "└ line 4"];
    assert_eq!(preview("tool", "completed", 4), rows);
    assert_eq!(preview("shell", "completed", 4), rows);
}

fn card(status: &str, expanded: bool, extra: serde_json::Value) -> Vec<String> {
    let effect: EffectEntry = serde_json::from_value(json!({
        "detail": {"kind": "tool", "display": {"verb": "Called", "message": "x"}},
        "state": {"status": status, "outputText": "for the model",
            "error": {"message": "it broke"}}
    }))
    .unwrap();
    let mut card = json!({
        "title": [{"text": "Compressed", "style": "bold on accent"}],
        "rows": [
            {"kind": "line", "left": [{"text": "left"}], "right": [{"text": "right"}]},
            {"kind": "meter", "fraction": 0.5},
        ],
    });
    card.as_object_mut()
        .unwrap()
        .extend(extra.as_object().unwrap().clone());
    let card = serde_json::from_value(card).unwrap();
    let view = EffectView {
        index: 0,
        rev: 0,
        in_progress: status == "running",
        local: false,
        expanded,
        preview: 0,
        card: Some(&card),
    };
    let mut lines = LinkedLines::default();
    push_effect(&mut lines, &effect, view, None, 0, 24, None);
    lines.lines().iter().map(ToString::to_string).collect()
}

#[test]
fn a_card_takes_the_place_of_a_call_and_opens() {
    let rows = [
        "⏵ Compressed",
        "│ left           right",
        "└ ━━━━━━━━━━━━━━━━━━━━",
    ];
    assert_eq!(card("completed", false, json!({})), rows);
    // Without rows of its own for it, an open card shows what the model reads.
    let open = ["⏷ Compressed", "└ for the model"];
    assert_eq!(card("completed", true, json!({})), open);
    let expanded = json!({"expanded": [
        {"kind": "markdown", "text": "# Title\n- item"},
        {"kind": "diff", "old": "a b", "new": "a c", "path": "x.py"},
    ]});
    let open = card("completed", true, expanded);
    assert_eq!(open.first().unwrap(), "⏷ Compressed");
    assert!(
        open[1].starts_with("│ ") && open[1].contains("Title"),
        "{open:?}"
    );
    assert!(open.iter().any(|row| row.contains("+ a c")), "{open:?}");
}

/// The card may be from before the failure.
#[test]
fn a_card_never_hides_that_its_call_failed() {
    let rows = card("failed", false, json!({}));
    assert_eq!(rows.last().unwrap(), "└ Error: it broke");
}

#[test]
fn a_background_covers_the_whole_width() {
    let rows = card("completed", false, json!({"background": "#202020"}));
    assert!(rows.iter().all(|row| row.chars().count() == 24), "{rows:?}");
    assert!(rows[1].starts_with("  left"), "{rows:?}");
}
