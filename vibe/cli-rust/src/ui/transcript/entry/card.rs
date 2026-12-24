//! What an extension shows for a tool call: a title after Vibe's mark, and rows below it.

use ratatui::style::Style;
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::bordered::{body_width, prefix, BORDER_WIDTH};
use super::effect_body::push_edit_diff;
use crate::extension_ui::{Card, CardRow};
use crate::ui::markdown::{self, LinkedLines};
use crate::ui::transcript::diff;
use crate::ui::{extension_ui, styled_text, theme};

/// The rows of `card`, open or not.
pub(super) fn push_rows(lines: &mut LinkedLines, card: &Card, open: bool, width: u16) {
    let rows = match &card.expanded {
        Some(expanded) if open => expanded,
        _ => &card.rows,
    };
    for row in rows {
        match row {
            CardRow::Row(row) => {
                for line in extension_ui::panel_lines(row, body_width(width).into()) {
                    push_line(lines, line);
                }
            }
            CardRow::Markdown { text } => {
                let mut body = markdown::status_linked(text, body_width(width));
                // A heading's margin would only part it from the title.
                let blank = |line: &Line| line.width() == 0;
                let gap = body.lines().iter().take_while(|line| blank(line)).count();
                body.retain(|index, _| index >= gap || !lines.is_empty());
                body.prefix(|_| border());
                lines.append(body);
            }
            CardRow::Diff {
                old,
                new,
                path,
                start_line,
            } => {
                let occurrence = diff::DiffOccurrence {
                    start_line: *start_line,
                    new_start_line: None,
                    old_lines: old.clone(),
                    new_lines: new.clone(),
                };
                let rows = diff::render_edit_diff(&[occurrence], diff::language(path));
                push_edit_diff(lines, &rows, width, &[]);
            }
        }
    }
}

fn border() -> Span<'static> {
    prefix(false, theme::muted_style())
}

fn push_line(lines: &mut LinkedLines, mut line: Line<'static>) {
    line.spans.insert(0, border());
    lines.push(line);
}

/// The whole card: `mark` and the title, then `body`, whose rows have their border.
pub(super) fn push(
    lines: &mut LinkedLines,
    card: &Card,
    mark: Vec<Span<'static>>,
    mut body: LinkedLines,
    width: u16,
) {
    let mut shown = LinkedLines::default();
    let room = usize::from(width.saturating_sub(BORDER_WIDTH)).max(1);
    let title = styled_text::wrap_hard(&extension_ui::spans(&card.title), room);
    let mut title = title.into_iter();
    let mut first = mark;
    first.push(Span::raw(" "));
    first.extend(title.next().unwrap_or_default());
    shown.push(Line::from(first));
    for row in title {
        let mut row = Line::from(row);
        let hang = if body.is_empty() {
            Span::raw("  ")
        } else {
            border()
        };
        row.spans.insert(0, hang);
        shown.push(row);
    }
    let background = extension_ui::color(&card.background);
    // One end for all the rows; those of a background need no border to belong together.
    let last = body.len().saturating_sub(1);
    for (index, line) in body.lines_mut().iter_mut().enumerate() {
        let Some(edge) = line.spans.first_mut() else {
            continue;
        };
        *edge = match background {
            Some(_) => Span::raw(" ".repeat(edge.content.width())),
            None => prefix(index == last, edge.style),
        };
    }
    shown.append(body);
    if let Some(color) = background {
        for line in shown.lines_mut() {
            for span in &mut line.spans {
                span.style.bg = span.style.bg.or(Some(color));
            }
            let gap = usize::from(width).saturating_sub(line.width());
            let fill = Style::default().bg(color);
            line.spans.push(Span::styled(" ".repeat(gap), fill));
        }
    }
    lines.append(shown);
}
