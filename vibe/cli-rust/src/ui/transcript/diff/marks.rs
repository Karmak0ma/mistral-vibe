//! The stronger tint behind the words that changed.

use std::ops::Range;

use ratatui::style::{Modifier, Style};
use ratatui::text::Span;
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

use super::TAB_WIDTH;
use crate::ui::theme;

/// The tint behind the words that changed, stronger than the row's.
const WORD_ALPHA: f32 = 0.35;

/// `spans`, which show `code`, with the `marks` of its bytes on a stronger tint.
pub(super) fn mark(
    spans: Vec<Span<'static>>,
    code: &str,
    marks: &[Range<usize>],
    prefix: char,
) -> Vec<Span<'static>> {
    if marks.is_empty() {
        return spans;
    }
    let mut marks = columns(code, marks).into_iter().peekable();
    let mut shown = Vec::new();
    let mut column = 0;
    for span in spans {
        let (plain, strong) = (span.style, strong(span.style, prefix));
        let mut run = String::new();
        let mut marked = false;
        for grapheme in span.content.graphemes(true) {
            // A mark without a cell of its own ends here too.
            while marks.next_if(|mark| mark.end <= column).is_some() {}
            let starts = marks.peek().is_some_and(|mark| mark.start <= column);
            if starts != marked && !run.is_empty() {
                let style = if marked { strong } else { plain };
                shown.push(Span::styled(std::mem::take(&mut run), style));
            }
            marked = starts;
            run.push_str(grapheme);
            column += grapheme.width();
        }
        shown.push(Span::styled(run, if marked { strong } else { plain }));
    }
    shown
}

/// Where a row has no tint, a changed word is in reverse instead.
fn strong(style: Style, prefix: char) -> Style {
    if theme::is_ansi() {
        return match theme::fixed::diff_tint(prefix == '+') {
            Some((_, word)) => style.bg(word),
            None => style.add_modifier(Modifier::REVERSED),
        };
    }
    let tint = if prefix == '+' {
        theme::status_ready()
    } else {
        theme::error()
    };
    style.bg(theme::blend(theme::background(), tint, WORD_ALPHA))
}

/// The columns of the characters that the byte ranges `marks` touch, in one pass over `code`.
fn columns(code: &str, marks: &[Range<usize>]) -> Vec<Range<usize>> {
    let mut columns = Vec::with_capacity(marks.len());
    let mut marks = marks.iter().peekable();
    let (mut column, mut from) = (0, None);
    for (start, grapheme) in code.grapheme_indices(true) {
        let end = start + grapheme.len();
        let next = match grapheme {
            "\t" => column + TAB_WIDTH - column % TAB_WIDTH,
            _ => column + grapheme.width(),
        };
        while let Some(mark) = marks.peek().filter(|mark| mark.start < end) {
            let opened = *from.get_or_insert(column);
            if mark.end > end {
                // It goes on in the next character.
                break;
            }
            columns.push(opened..next);
            from = None;
            marks.next();
        }
        column = next;
    }
    columns
}

#[cfg(test)]
mod tests;
