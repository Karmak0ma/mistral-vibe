//! The searchable text of an extension's card: what it shows, and not a result it hides.

use super::{diff_text, seg, RawSegment};
use crate::extension_ui::{Card, CardRow, Row, Text};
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
