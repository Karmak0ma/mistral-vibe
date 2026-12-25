//! The text of an extension's card, to search and to copy: what it shows, and not a result it hides.

use super::{diff_text, seg, RawSegment};
use crate::extension_ui::{Card, CardRow, Row, Text};
use crate::ui::markdown;
use crate::ui::transcript::DiffOccurrence;

/// The title, the rows of the closed card, then those of the open one, in the order they are painted.
pub(super) fn segments(
    card: &Card,
    failed: bool,
    result: impl FnOnce() -> String,
) -> Vec<RawSegment> {
    let mut segments = vec![seg(join(&card.title), false, false)];
    segments.extend(rows(&card.rows).map(|segment| RawSegment {
        when_closed: true,
        ..segment
    }));
    let open = card.expanded.as_deref().unwrap_or_default();
    segments.extend(rows(open).map(|segment| RawSegment {
        in_body: true,
        ..segment
    }));
    // An error shows below any card.
    if card.expanded.is_none() || failed {
        segments.push(seg(result(), false, true));
    }
    segments
}

/// What the open card shows below its title; without anything there, the closed one's rows or the title.
pub(super) fn copied(card: &Card, failed: bool, result: &str) -> String {
    let mut parts: Vec<String> = card.expanded.iter().flatten().map(row_text).collect();
    // An error shows below any card.
    if card.expanded.is_none() || failed {
        parts.push(result.to_owned());
    }
    let some = |text: &String| !text.trim().is_empty();
    let closed = card.rows.iter().map(row_text).collect();
    [parts, closed, vec![join(&card.title)]]
        .into_iter()
        .map(|parts| parts.join("\n"))
        .find(some)
        .unwrap_or_default()
}

fn row_text(row: &CardRow) -> String {
    match row {
        CardRow::Markdown { text } => markdown::plain(text),
        _ => {
            let sides = rows(std::slice::from_ref(row)).map(|segment| segment.text);
            let sides: Vec<String> = sides.filter(|text| !text.is_empty()).collect();
            sides.join("  ")
        }
    }
}

fn rows(rows: &[CardRow]) -> impl Iterator<Item = RawSegment> + '_ {
    rows.iter().flat_map(|row| match row {
        CardRow::Row(Row::Line { left, right, .. }) => vec![
            seg(join(left), false, false),
            seg(join(right), false, false),
        ],
        CardRow::Row(Row::Meter { .. }) => Vec::new(),
        CardRow::Markdown { text } => vec![seg(text.clone(), true, false)],
        CardRow::Diff { old, new, .. } => {
            let occurrence = DiffOccurrence {
                start_line: None,
                new_start_line: None,
                old_lines: old.clone(),
                new_lines: new.clone(),
            };
            vec![seg(diff_text(&[occurrence]), false, false)]
        }
    })
}

fn join(texts: &[Text]) -> String {
    texts.iter().map(|text| text.text.as_str()).collect()
}
