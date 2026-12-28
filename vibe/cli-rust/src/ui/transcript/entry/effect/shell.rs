//! A shell call with previews on: `[bash]` and its purpose, the command, how it ended, then its output.

use ratatui::style::Modifier;
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::super::bordered::{body_width, prefix, BORDER_WIDTH};
use super::{push_result, PREVIEW_HEADER_ROWS};
use crate::selection::Fold;
use crate::server::effect_output::NO_CONTENT;
use crate::server::{BodyLine, EffectEntry, SHELL_LABEL};
use crate::ui::markdown::LinkedLines;
use crate::ui::{highlight, styled_text, theme};
use crate::utils::text;

const PROMPT: &str = "$ ";

type Row = (Vec<Span<'static>>, Option<u16>);

/// The call with a blank first cell for its marker: all of it, or with `preview` a header of a few rows and that many of its last output rows.
pub(super) fn rows(
    effect: &EffectEntry,
    body: &[BodyLine],
    span_ms: Option<u64>,
    preview: usize,
    width: u16,
) -> LinkedLines {
    let muted = theme::muted_style();
    let title = theme::blocks().tool_title.unwrap_or_else(theme::primary);
    let accent = theme::text(title).add_modifier(Modifier::BOLD);
    let mut title = vec![
        Span::raw(" "),
        Span::raw(" "),
        Span::styled(SHELL_LABEL, accent),
        Span::raw(" "),
    ];
    let title_width: usize = title.iter().map(|span| span.content.width()).sum();
    let title_room = usize::from(width).saturating_sub(title_width);
    let mut below: Vec<(Vec<Span<'static>>, Option<Fold>)> = Vec::new();
    let suffix = effect.summary().2;

    if let Some(purpose) = effect.shell_description() {
        let purpose = text::single_line(purpose);
        let style = theme::text(theme::foreground()).add_modifier(Modifier::BOLD);
        if preview > 0 {
            let room = title_room.saturating_sub(suffix.width() + 1);
            title.push(Span::styled(text::ellipsize(&purpose, room), style));
        } else {
            let wrapped =
                styled_text::wrap_hard_folded(&[Span::styled(purpose, style)], title_room);
            hang(&mut title, &mut below, wrapped, title_width);
        }
        let lead = usize::from(BORDER_WIDTH) + PROMPT.width();
        let room = usize::from(body_width(width)).saturating_sub(PROMPT.width());
        let limit = PREVIEW_HEADER_ROWS - 1;
        for (index, (mut row, gap)) in command(effect, room, limit, preview > 0)
            .into_iter()
            .enumerate()
        {
            let prompt = if index == 0 { PROMPT } else { "  " };
            row.insert(0, Span::styled(prompt, muted));
            let lead = lead as u16;
            below.push((row, Fold::hung(gap, lead).or(Some(Fold::indented(lead)))));
        }
    } else {
        let room = title_room.saturating_sub(usize::from(BORDER_WIDTH));
        let wrapped = command(effect, room, PREVIEW_HEADER_ROWS, preview > 0);
        hang(&mut title, &mut below, wrapped, title_width);
    }
    if !suffix.is_empty() {
        title.push(Span::styled(format!(" {suffix}"), muted));
    }

    let silent = matches!(body, [line] if line.text == NO_CONTENT);
    let mut output = LinkedLines::default();
    let mut hidden = 0;
    if !silent && !body.is_empty() {
        // Each line takes a row or more, so only the last ones can show.
        let skipped = match preview {
            0 => 0,
            rows => body.len().saturating_sub(rows),
        };
        push_result(&mut output, effect, &body[skipped..], width);
        if preview > 0 {
            let cut = output.len().saturating_sub(preview);
            output.retain(|index, _| index >= cut);
            hidden = skipped + cut;
        }
    }
    if !output.is_empty() {
        // Space between the command and what it printed.
        below.push((Vec::new(), None));
    }
    let outcome = outcome(effect.shell_outcome(span_ms), hidden, silent);
    if !outcome.is_empty() {
        below.push((outcome, None));
    }

    let mut lines = LinkedLines::default();
    lines.push(Line::from(title));
    let last = below.len().saturating_sub(1);
    for (index, (mut row, fold)) in below.into_iter().enumerate() {
        row.insert(0, prefix(output.is_empty() && index == last, muted));
        lines.push_folded(Line::from(row), fold);
    }
    lines.append(output);
    lines
}

/// Put the first row after the title and the others under it, below its border.
fn hang(
    title: &mut Vec<Span<'static>>,
    below: &mut Vec<(Vec<Span<'static>>, Option<Fold>)>,
    rows: Vec<Row>,
    indent: usize,
) {
    let mut rows = rows.into_iter();
    title.extend(rows.next().unwrap_or_default().0);
    let pad = indent.saturating_sub(usize::from(BORDER_WIDTH));
    for (mut row, gap) in rows {
        row.insert(0, Span::raw(" ".repeat(pad)));
        let indent = indent as u16;
        below.push((
            row,
            Fold::hung(gap, indent).or(Some(Fold::indented(indent))),
        ));
    }
}

/// The highlighted command, wrapped; when `closed` at most `limit` rows, the last one marking a cut.
fn command(effect: &EffectEntry, width: usize, limit: usize, closed: bool) -> Vec<Row> {
    let bounded = text::bounded_message(effect.shell_command().trim_end());
    let source = text::multi_line(&bounded);
    // One line more than can show tells that there is a cut.
    let taken = if closed { limit + 1 } else { usize::MAX };
    let source = source
        .lines()
        .take(taken)
        .map(text::expand_tabs)
        .collect::<Vec<_>>()
        .join("\n");
    let lines = highlight::code(&source, "bash").unwrap_or_else(|| {
        let style = theme::text(theme::effect_message());
        source
            .lines()
            .map(|line| vec![Span::styled(line.to_owned(), style)])
            .collect()
    });
    let mut rows: Vec<Row> = Vec::new();
    for line in &lines {
        let wrapped = styled_text::wrap_hard_folded(line, width);
        if wrapped.is_empty() {
            rows.push(Row::default());
        }
        rows.extend(wrapped);
    }
    if closed && rows.len() > limit {
        rows.truncate(limit);
        if let Some((row, _)) = rows.last_mut() {
            *row = styled_text::split_at_width(row, width.saturating_sub(2)).0;
            row.push(Span::styled(" …", theme::muted_style()));
        }
    }
    rows
}

/// How the call ended and how much of its output is not shown, which parts the command from the output.
fn outcome(ended: Option<(&str, String)>, hidden: usize, silent: bool) -> Vec<Span<'static>> {
    let muted = theme::muted_style();
    let mut spans = Vec::new();
    if let Some((mark, text)) = ended {
        let color = match mark {
            "✓" => theme::success(),
            "✗" => theme::error(),
            _ => theme::muted(),
        };
        let style = theme::text(color).add_modifier(Modifier::BOLD);
        spans.push(Span::styled(mark.to_owned(), style));
        if !text.is_empty() {
            let style = if mark == "✗" { style } else { muted };
            spans.push(Span::styled(format!(" {text}"), style));
        }
        if silent {
            spans.push(Span::styled(format!(" {NO_CONTENT}"), muted));
        }
    }
    if hidden > 0 {
        let gap = if spans.is_empty() { "" } else { " " };
        let noun = if hidden == 1 { "line" } else { "lines" };
        spans.push(Span::styled(
            format!("{gap}… {hidden} earlier {noun}"),
            muted,
        ));
    }
    spans
}
