//! Effect (tool call) header and the dispatch into its result body.

use ratatui::style::Modifier;
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::super::super::{pulse, theme};
use super::super::diff;
use super::bordered::{prefix, BORDER_WIDTH};
use super::card;
use super::effect_body::{push_edit_diff, push_effect_body, push_todo_body};
use super::expand_marker;
use crate::extension_ui::Card;
use crate::selection::{fold, Fold};
use crate::server::BodyLine;
use crate::ui::markdown::LinkedLines;
use crate::utils::{clean::clean_output, text};

pub(super) struct EffectView<'a> {
    /// Entry position and revision: the result-body cache key.
    pub index: usize,
    pub rev: u64,
    pub in_progress: bool,
    pub local: bool,
    pub expanded: bool,
    /// Rows of the result to show while not expanded, 0 for none.
    pub preview: usize,
    /// What an extension shows in place of all this.
    pub card: Option<&'a Card>,
}

/// Rows a preview's header message wraps to at most: a heredoc command is as long as a result.
const PREVIEW_HEADER_ROWS: usize = 4;

/// Gutter width of the edit diff this effect renders, or `None` when it renders
/// none. The selection treats it as chrome.
pub(super) fn diff_gutter(effect: &crate::server::EffectEntry, expanded: bool) -> Option<u16> {
    if !expanded {
        return None;
    }
    let output = effect.file_edit_output()?;
    Some(diff::gutter_width(&diff::occurrences(output)))
}

pub(super) fn push_effect(
    lines: &mut LinkedLines,
    effect: &crate::server::EffectEntry,
    view: EffectView<'_>,
    attached_output: Option<&str>,
    pulse_frame: usize,
    width: u16,
    cache: Option<&mut crate::ui::markdown::MarkdownCache>,
) {
    let EffectView {
        index,
        rev,
        in_progress,
        local,
        expanded,
        preview,
        card,
    } = view;
    let (verb, message, suffix) = effect.summary();
    // Built only when shown: a collapsed row must not format its whole result every frame.
    let body = || {
        let body = effect.body();
        if !body.is_empty() {
            return body;
        }
        attached_output
            .map(|text| {
                clean_output(text)
                    .lines()
                    .map(|line| BodyLine::from(line.to_owned()))
                    .collect()
            })
            .unwrap_or_default()
    };
    let has_body =
        effect.has_body() || attached_output.is_some_and(|text| !clean_output(text).is_empty());
    let shown = (expanded || preview > 0) && has_body;
    // A settled result with nothing to unfold shows the inert marker in the
    // disclosure slot instead of the fold triangle.
    let unfolds = has_body || card.is_some_and(|card| card.expanded.is_some());
    let inert = !in_progress && !unfolds;
    let settled_marker = if inert {
        "▪".to_string()
    } else {
        expand_marker(expanded).to_string()
    };
    let (marker, marker_color) = if in_progress && local {
        ("✕".to_string(), theme::error())
    } else if in_progress {
        (pulse::glyph(pulse_frame).to_string(), theme::foreground())
    } else if effect.status() == Some("failed") {
        (settled_marker, theme::foreground())
    } else if effect.is_muted() {
        (settled_marker, theme::muted())
    } else if effect.success() {
        (settled_marker, theme::status_ready())
    } else {
        (settled_marker, theme::error())
    };
    let marker_style = if effect.is_muted() || inert {
        theme::muted_style()
    } else if effect.status() == Some("failed") {
        theme::dim(marker_color)
    } else {
        theme::text(marker_color)
    };
    let mut spans = vec![Span::styled(marker, marker_style)];
    if let Some(card) = card {
        let rev = rev.wrapping_mul(2).wrapping_add(u64::from(expanded));
        let build = || {
            let mut result = LinkedLines::default();
            if !expanded || card.expanded.is_some() {
                card::push_rows(&mut result, card, expanded, width);
            }
            // The card may be from before the call failed, and must not hide that it did.
            let failed = effect.is_terminal() && effect.status() != Some("completed");
            match preview {
                _ if !failed && !(expanded && card.expanded.is_none()) => {}
                0 => push_result(&mut result, effect, &body(), width),
                rows => push_preview(&mut result, effect, &body(), width, rows),
            }
            result
        };
        let result = match cache {
            Some(cache) => {
                let prepared = cache.prepare_lines(index, rev, width, theme::active_index(), build);
                prepared.linked().clone()
            }
            None => build(),
        };
        card::push(lines, card, spans, result, width);
        return;
    }
    let summary = |color| {
        if shown || (in_progress && local) {
            theme::text(color)
        } else {
            theme::dim(color)
        }
    };
    let (verb_color, message_color) = (theme::effect_verb(), theme::effect_message());
    if !verb.is_empty() {
        spans.push(Span::raw(" "));
        spans.push(Span::styled(
            verb.to_string(),
            summary(verb_color).add_modifier(Modifier::BOLD),
        ));
    }
    // Rows after the first hang under the message column.
    let mut hanging = Vec::new();
    // A running or expanded header ends with its suffix; a collapsed header's single row does.
    let trailing = (in_progress || shown) && !message.is_empty() && !suffix.is_empty();
    if !message.is_empty() {
        spans.push(Span::raw(" "));
        let indent: usize = spans.iter().map(|span| span.content.width()).sum();
        let style = summary(message_color);
        // A collapsed row keeps room for the suffix and its gap after the ellipsis.
        let reserved = if trailing || suffix.is_empty() {
            indent
        } else {
            indent + suffix.width() + 1
        };
        let mut rows = header_message(message, !in_progress, shown, width, reserved);
        let available = usize::from(width).saturating_sub(indent);
        if preview > 0 && rows.len() > PREVIEW_HEADER_ROWS {
            rows.truncate(PREVIEW_HEADER_ROWS);
            if let Some((row, _)) = rows.last_mut() {
                *row = text::ellipsize(&format!("{row} …"), available);
            }
        }
        // The trailing suffix follows the last word, or opens its own row when that one is full.
        if trailing
            && rows
                .last()
                .is_none_or(|(row, _)| row.width() + 1 + suffix.width() > available)
        {
            rows.push((String::new(), None));
        }
        let last = rows.len().saturating_sub(1);
        let row_spans = |index: usize, row: String| {
            let mut spans = vec![Span::styled(row, style)];
            if trailing && index == last {
                if !spans[0].content.is_empty() {
                    spans.push(Span::raw(" "));
                }
                spans.push(Span::styled(suffix.to_string(), theme::muted_style()));
            }
            spans
        };
        let mut rows = rows.into_iter().enumerate();
        spans.extend(row_spans(0, rows.next().unwrap_or_default().1 .0));
        hanging = rows
            .map(|(index, (row, gap))| {
                // The gutter cells are prefixed once the body below is known.
                let hang = indent.saturating_sub(BORDER_WIDTH as usize);
                let mut line = Line::from(Span::raw(" ".repeat(hang)));
                line.spans.extend(row_spans(index, row));
                let hang = hang as u16;
                (line, Fold::hung(gap, hang).or(Some(Fold::indented(hang))))
            })
            .collect();
    }
    // The suffix widget sits right after the header text, one cell in, muted
    // like the rest of the chrome.
    if !suffix.is_empty() && !trailing {
        spans.push(Span::raw(" "));
        spans.push(Span::styled(suffix.to_string(), theme::muted_style()));
    }
    lines.push(Line::from(spans));
    // Rows between the header and the body: the wrapped header.
    let mut between = LinkedLines::default();
    for (line, fold) in hanging {
        between.push_folded(line, fold);
    }
    let mut result = LinkedLines::default();
    let build = || {
        let mut result = LinkedLines::default();
        match preview {
            0 => push_result(&mut result, effect, &body(), width),
            rows => push_preview(&mut result, effect, &body(), width, rows),
        }
        result
    };
    match cache.filter(|_| shown) {
        Some(cache) => {
            // The preview and the whole result of one revision are two bodies.
            let rev = rev.wrapping_add((preview as u64).wrapping_mul(0xC2B2_AE3D_27D4_EB4F));
            let prepared = cache.prepare_lines(index, rev, width, theme::active_index(), build);
            result.append(prepared.linked().clone());
        }
        None if shown => result = build(),
        None => {}
    }
    // A body's border climbs through those rows up to the header's arrow.
    let gutter = if result.is_empty() {
        Span::raw(" ".repeat(BORDER_WIDTH as usize))
    } else {
        prefix(false, theme::muted_style())
    };
    between.prefix(|_| gutter.clone());
    lines.append(between);
    lines.append(result);
}

/// At most `rows` rows of the result, and one that counts the lines left out. A command and a
/// call still running show their end, where the outcome and the news are; the others their start.
fn push_preview(
    lines: &mut LinkedLines,
    effect: &crate::server::EffectEntry,
    body: &[BodyLine],
    width: u16,
    rows: usize,
) {
    let end = effect.kind() == Some("shell") || !effect.is_terminal();
    // Only the lines that can show are wrapped and highlighted: a result can have thousands.
    // Edits and todos draw rows of their own instead of the body.
    let own_rows = effect.file_edit_output().is_some() || effect.todo_rows().is_some();
    let dropped = match own_rows {
        true => 0,
        false => body.len().saturating_sub(rows + 2),
    };
    let body = match end {
        true => &body[dropped..],
        false => &body[..body.len() - dropped],
    };
    let mut result = LinkedLines::default();
    push_result(&mut result, effect, body, width);
    let cut = result.len().saturating_sub(rows);
    // One line more takes the same room as the row that would count it.
    if cut <= 1 {
        lines.append(result);
        return;
    }
    let style = theme::muted_style();
    let note = |border, what| {
        Line::from(vec![
            border,
            Span::styled(format!("… {} {what} lines", dropped + cut), style),
        ])
    };
    match end {
        true => {
            result.retain(|index, _| index >= cut);
            lines.push(note(prefix(false, style), "earlier"));
            lines.append(result);
        }
        false => {
            result.retain(|index, _| index < rows);
            lines.append(result);
            lines.push(note(prefix(true, style), "more"));
        }
    }
}

/// The result body under the header: a pure function of the effect, its body, and width.
fn push_result(
    lines: &mut LinkedLines,
    effect: &crate::server::EffectEntry,
    body: &[BodyLine],
    width: u16,
) {
    if let Some(output) = effect.file_edit_output() {
        push_edit_diff(
            lines,
            &diff::render_edit_diff(&diff::occurrences(output), diff::language(&output.file)),
            width,
            effect.result_warnings(),
        );
        return;
    }
    if let Some(rows) = effect.todo_rows() {
        push_todo_body(lines, &rows, width);
        return;
    }
    // Read, write, and scratchpad note results render as fenced code
    // blocks: they highlight from the file's extension, and unhighlightable
    // content keeps the plain code colour.
    let code_path = effect.code_path();
    let fenced = code_path.is_some()
        || matches!(
            effect
                .detail
                .as_ref()
                .and_then(|detail| detail.kind.as_deref()),
            Some("file_read" | "file_write")
        );
    let content_style = if fenced {
        theme::text(theme::code_plain())
    } else {
        theme::muted_style()
    };
    let lang = code_path.map(diff::language).unwrap_or("");
    push_effect_body(
        lines,
        body,
        width,
        content_style,
        lang,
        effect.result_warnings(),
    );
}

/// Collapsed settled headers flatten to one ellipsized row; the others keep their newlines and wrap.
fn header_message(
    message: &str,
    settled: bool,
    expanded: bool,
    width: u16,
    indent: usize,
) -> Vec<(String, Option<u16>)> {
    let available = (width as usize).saturating_sub(indent);
    let bounded = text::bounded_message(message);
    let message = bounded.as_ref();
    if settled && !expanded {
        return vec![(
            text::ellipsize(&text::single_line(message), available),
            None,
        )];
    }
    text::multi_line(message)
        .lines()
        .flat_map(|line| fold::wrap_hard(line, available))
        .collect()
}

#[cfg(test)]
mod tests;
