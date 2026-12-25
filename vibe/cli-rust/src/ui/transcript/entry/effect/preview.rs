//! The few rows of its result a closed call shows, and how many lines it leaves out.

use ratatui::text::{Line, Span};

use super::super::bordered::prefix;
use super::push_result;
use crate::server::BodyLine;
use crate::ui::markdown::LinkedLines;
use crate::ui::theme;

/// At most `rows` rows of the result: the end of a command or a running call, the start of others.
pub(super) fn push_preview(
    lines: &mut LinkedLines,
    effect: &crate::server::EffectEntry,
    body: &[BodyLine],
    width: u16,
    rows: usize,
) {
    let end = effect.kind() == Some("shell") || !effect.is_terminal();
    // Only the lines that can show are wrapped; edits and todos draw rows of their own instead.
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
