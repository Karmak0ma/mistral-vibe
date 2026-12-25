//! Hit-map rows a painted entry adds: its groups' header rows, its chrome columns and its groups' outlines.

use std::ops::Range;

use ratatui::buffer::Buffer;

use super::entry;
use crate::selection::RowChrome;
use crate::transcript::TranscriptEntry;
use crate::ui::markdown;
use crate::ui::transcript::Outline;

/// Register the header row a group `key` paints after its gap row at `y`, returning where its content starts.
pub(super) fn push_header(
    hitmap: &mut Vec<(u16, u16, Option<u16>, String)>,
    y: i32,
    bounds: &Range<i32>,
    key: Option<&String>,
) -> i32 {
    let Some(key) = key else {
        return y;
    };
    let (top, bottom) = ((y + 1).max(bounds.start), (y + 2).min(bounds.end));
    if bottom > top {
        hitmap.push((top as u16, bottom as u16, None, key.clone()));
    }
    y + 2
}

/// Whether a rail leads the entry's rows, chrome which a selection leaves out: a `/btw` thread's `│` or a `Worked for` one.
pub(in crate::ui::transcript) fn railed(
    expansion: &entry::ExpansionView<'_>,
    value: &TranscriptEntry<'_>,
) -> bool {
    expansion.details.is_some_and(|step| step.expanded) || crate::side_question::in_thread(value.id)
}

/// Register the gutters of a card's diff rows, before the entry's own chrome: a row's first range counts.
pub(in crate::ui::transcript) fn push_card_gutters(
    chrome: &mut Vec<RowChrome>,
    value: &TranscriptEntry<'_>,
    rendered: &entry::RenderedEntry,
    (top, visible): (i32, Range<i32>),
    railed: bool,
) {
    if value.card.is_none() {
        return;
    }
    let indent = if railed { entry::DETAILS_INDENT } else { 0 };
    let (border, _) = entry::chrome(value, true);
    for &(line, gutter) in rendered.gutters() {
        let y = top + line as i32;
        if visible.contains(&y) {
            chrome.push((y as u16, y as u16 + 1, indent, border, gutter));
        }
    }
}

/// Register the chrome and the outlines of an entry's rows `(rail, content, bottom)`, its columns starting at `left`.
pub(super) fn push_edges(
    (chrome, outlines): (&mut Vec<RowChrome>, &mut Vec<Outline>),
    rows: (i32, i32, i32),
    left: u16,
    expansion: &entry::ExpansionView<'_>,
    value: &TranscriptEntry<'_>,
) {
    let visible = expansion.content_visible(value);
    let own = visible.then(|| entry::chrome(value, expansion.shows_result()));
    push_chrome(
        chrome,
        rows,
        railed(expansion, value),
        own.unwrap_or_default(),
    );
    let rail = (expansion.details)
        .filter(|step| step.expanded)
        .map(|step| &step.details.key);
    let group = (value.group.as_ref())
        .filter(|_| visible)
        .map(|group| &group.key);
    push_outlines(outlines, rows, left, (rail, group));
    if let Some(key) = crate::side_question::rail_key(value.id) {
        push_outlines(outlines, rows, left, (Some(&key), None));
    }
}

/// Register the chrome of rows `(rail, content, bottom)`: a `Worked for` rail, then the entry's own columns.
pub(in crate::ui::transcript) fn push_chrome(
    chrome: &mut Vec<RowChrome>,
    (rail, content, bottom): (i32, i32, i32),
    railed: bool,
    (border, gutter): (u16, u16),
) {
    let indent = if railed { entry::DETAILS_INDENT } else { 0 };
    if railed && rail < content {
        chrome.push((rail as u16, content as u16, indent, 0, 0));
    }
    if indent > 0 || border > 0 || gutter > 0 {
        chrome.push((content as u16, bottom as u16, indent, border, gutter));
    }
}

/// Paint the hover style on the links under the pointer.
pub(super) fn hover(
    buffer: &mut Buffer,
    links: &[markdown::Link],
    mouse_position: Option<(u16, u16)>,
) {
    let Some(position) = mouse_position else {
        return;
    };
    for link in links.iter().filter(|link| link.contains(position)) {
        link.paint_hover(buffer);
    }
}

/// Register the outline glyph columns of rows `(rail, content, bottom)`: an open `Worked for` rail, then an open tool group's border.
fn push_outlines(
    outlines: &mut Vec<Outline>,
    (rail, content, bottom): (i32, i32, i32),
    mut left: u16,
    (details, group): (Option<&String>, Option<&String>),
) {
    let mut push = |top: i32, left: u16, key: &String| {
        if bottom > top {
            let (rows, columns) = (top as u16..bottom as u16, left..left + 1);
            let key = key.clone();
            outlines.push(Outline { rows, columns, key });
        }
    };
    if let Some(key) = details {
        push(rail, left, key);
        left += entry::DETAILS_INDENT;
    }
    if let Some(key) = group {
        push(content, left, key);
    }
}
