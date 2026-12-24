//! Edit-effect diff rows.

mod line_numbers;
mod sides;
mod words;
mod wrap;

use std::ops::Range;

use line_numbers::next_line_number;
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::Span;
use sides::Sides;
use unicode_width::UnicodeWidthStr;
pub use wrap::{banded, wrap_row};

use super::super::theme;
use super::difflib;
use crate::ui::styled_text;
use crate::utils::text::expand_tabs_to;

/// The row tint over the backdrop, per theme brightness.
const BAND_ALPHA_DARK: f32 = 0.10;
const BAND_ALPHA_LIGHT: f32 = 0.20;
/// Context lines kept around each change.
pub const CONTEXT_LINES: usize = 3;
/// Columns between tab stops: code indented by tabs must leave room for itself.
const TAB_WIDTH: usize = 4;
/// The tint behind the words that changed, stronger than the row's.
const WORD_ALPHA: f32 = 0.35;
/// Minimum line-number width and fixed sign width in the diff gutter.
const MIN_LINENO_WIDTH: u16 = 5;
const SIGN_WIDTH: u16 = 2;

/// One match, expanded to whole lines, anchored at `start_line`.
pub struct DiffOccurrence {
    pub start_line: Option<u32>,
    /// Where it is after the edit, when that is another line.
    pub new_start_line: Option<u32>,
    pub old_lines: String,
    pub new_lines: String,
}

/// One rendered diff row: its gutter border, its full-width band, and its text.
pub struct DiffRow {
    pub border: Style,
    pub band: Option<Color>,
    pub gutter_width: u16,
    pub spans: Vec<Span<'static>>,
}

/// The reported occurrences, else the bare strings.
pub fn occurrences(output: &crate::server::FileEditEffectOutput) -> Vec<DiffOccurrence> {
    if output.occurrences.is_empty() {
        return vec![DiffOccurrence {
            start_line: None,
            new_start_line: None,
            old_lines: output.old_string.clone().unwrap_or_default(),
            new_lines: output.new_string.clone().unwrap_or_default(),
        }];
    }
    output
        .occurrences
        .iter()
        .map(|item| DiffOccurrence {
            start_line: item.start_line,
            new_start_line: item.new_start_line,
            old_lines: item.old_text.clone(),
            new_lines: item.new_text.clone(),
        })
        .collect()
}

/// The widest row gutter, uniform per view.
/// It is chrome, so selection and copy start after it.
pub fn gutter_width(occurrences: &[DiffOccurrence]) -> u16 {
    let line_number_width = occurrences
        .iter()
        .filter_map(|item| {
            let start = item.start_line?.max(item.new_start_line.unwrap_or(0)) as usize;
            let line_count = split_lines(&item.old_lines)
                .len()
                .max(split_lines(&item.new_lines).len());
            let last = start.saturating_add(line_count.saturating_sub(1));
            Some(formatted_line_number(last, MIN_LINENO_WIDTH).width() as u16)
        })
        .max()
        .unwrap_or(0);
    SIGN_WIDTH + line_number_width
}

/// The bare file extension, else no language.
pub fn language(file: &str) -> &str {
    file.rsplit_once('.').map(|(_, ext)| ext).unwrap_or("")
}

/// Every occurrence's hunks, separated by gap rows.
pub fn render_edit_diff(occurrences: &[DiffOccurrence], lang: &str) -> Vec<DiffRow> {
    let gutter_width = gutter_width(occurrences);
    let mut rows = Vec::new();
    for (index, occurrence) in occurrences.iter().enumerate() {
        if index > 0 {
            rows.push(gap_row());
        }
        // rstrip only: a trailing newline is a phantom line, but a leading one is
        // a real empty line anchored at `start_line`.
        let old = split_lines(&occurrence.old_lines);
        let new = split_lines(&occurrence.new_lines);
        let sides = Sides::new(&old, &new, lang);
        let offsets = occurrence.start_line.map(|old| {
            let new = occurrence.new_start_line.unwrap_or(old);
            [old, new].map(|line| line.saturating_sub(1) as usize)
        });
        for (index, hunk) in difflib::unified_diff(&old, &new, CONTEXT_LINES)
            .iter()
            .enumerate()
        {
            // The `@@` header is dropped (the gutter carries line numbers); a gap
            // row marks the break between hunks instead.
            if index > 0 {
                rows.push(gap_row());
            }
            rows.extend(render_hunk(hunk, offsets, gutter_width, &sides));
        }
    }
    rows
}

fn split_lines(text: &str) -> Vec<&str> {
    text.trim_end_matches('\n').split('\n').collect()
}

/// Render one hunk's rows, numbering them from the hunk header plus the `offsets` of the old and the new side.
fn render_hunk(
    hunk: &difflib::Hunk,
    offsets: Option<[usize; 2]>,
    gutter_width: u16,
    sides: &Sides,
) -> Vec<DiffRow> {
    let mut old_lineno = hunk.old_start;
    let mut new_lineno = hunk.new_start;
    let mut rows = Vec::new();
    let marks = words::changed(&hunk.rows);
    for ((prefix, code), marks) in hunk.rows.iter().zip(marks) {
        let side_lineno = if *prefix == '-' {
            old_lineno
        } else {
            new_lineno
        };
        let lineno = next_line_number(*prefix, &mut old_lineno, &mut new_lineno);
        let spans = sides.line(*prefix, side_lineno);
        rows.push(row(
            *prefix,
            offsets.map(|[old, new]| lineno + if *prefix == '-' { old } else { new }),
            gutter_width,
            (code, &marks),
            spans,
        ));
    }
    rows
}

fn row(
    prefix: char,
    lineno: Option<usize>,
    gutter_width: u16,
    (code, marks): (&str, &[Range<usize>]),
    spans_hint: Option<Vec<Span<'static>>>,
) -> DiffRow {
    let band = band(prefix);
    let background = band.unwrap_or_else(theme::background);
    let (sign_style, lineno_style) = gutter_styles(prefix, background);
    let gutter_width = if lineno.is_some() {
        gutter_width
    } else {
        SIGN_WIDTH
    };
    let mut spans = Vec::new();
    if let Some(lineno) = lineno {
        spans.push(Span::styled(
            formatted_line_number(lineno, gutter_width - SIGN_WIDTH),
            lineno_style,
        ));
    }
    spans.push(Span::styled(format!("{prefix} "), sign_style));
    spans.extend(mark(body(code, prefix, spans_hint), code, marks, prefix));
    DiffRow {
        border: border_style(prefix),
        band,
        gutter_width,
        spans,
    }
}

fn formatted_line_number(lineno: usize, width: u16) -> String {
    let width = width.saturating_sub(1) as usize;
    format!("{lineno:>width$} ")
}

/// The ellipsis separator between hunks and occurrences.
fn gap_row() -> DiffRow {
    let style = if theme::is_ansi() {
        theme::muted_style()
    } else {
        theme::text(theme::text_muted())
    };
    DiffRow {
        border: theme::muted_style(),
        band: None,
        gutter_width: 0,
        spans: vec![Span::styled("⋯", style)],
    }
}

/// Added/removed rows tint the whole row width.
fn band(prefix: char) -> Option<Color> {
    let added = match prefix {
        '+' => true,
        '-' => false,
        _ => return None,
    };
    if theme::is_ansi() {
        return theme::fixed::diff_tint(added).map(|(row, _)| row);
    }
    let tint = if added {
        theme::status_ready()
    } else {
        theme::error()
    };
    let alpha = if theme::is_dark() {
        BAND_ALPHA_DARK
    } else {
        BAND_ALPHA_LIGHT
    };
    Some(theme::blend(theme::background(), tint, alpha))
}

/// `spans`, which show `code`, with the `marks` of its bytes on a stronger tint. Where a row has
/// no tint a changed word is in reverse instead.
fn mark(
    spans: Vec<Span<'static>>,
    code: &str,
    marks: &[Range<usize>],
    prefix: char,
) -> Vec<Span<'static>> {
    if marks.is_empty() {
        return spans;
    }
    let style = |style: Style| {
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
    };
    let column = |byte: usize| expand(&code[..byte]).width();
    let mut rest = spans;
    let mut shown = Vec::new();
    let mut at = 0;
    for range in marks {
        let (from, to) = (column(range.start), column(range.end));
        // A split never leaves its first part empty.
        let (before, after) = match from - at {
            0 => (Vec::new(), rest),
            cells => styled_text::split_at_width(&rest, cells),
        };
        let (marked, after) = styled_text::split_at_width(&after, to - from);
        shown.extend(before);
        shown.extend(marked.into_iter().map(|span| {
            let marked = style(span.style);
            span.style(marked)
        }));
        (rest, at) = (after, to);
    }
    shown.extend(rest);
    shown
}

/// A tab occupies no cell, so it would leave the row's band and the cells it covers unpainted;
/// the same goes for the end of a CRLF line.
fn expand(code: &str) -> String {
    expand_tabs_to(code.trim_end_matches('\r'), TAB_WIDTH)
}

/// The expanding border tracks each row's class.
fn border_style(prefix: char) -> Style {
    match prefix {
        '+' => theme::text(theme::status_ready()),
        '-' => theme::text(theme::error()),
        _ => theme::muted_style(),
    }
}

/// Gutter styles, resolved against the row's own background.
fn gutter_styles(prefix: char, background: Color) -> (Style, Style) {
    let muted = dim_muted(background);
    match (prefix, theme::is_ansi()) {
        ('-', true) => (theme::text(theme::error()), theme::text(theme::error())),
        ('+', true) => (
            theme::text(theme::status_ready()),
            theme::text(theme::status_ready()),
        ),
        ('-', false) => (theme::text(theme::text_error()), muted),
        ('+', false) => (theme::text(theme::text_success()), muted),
        (_, _) => (theme::text(theme::text_muted()), muted),
    }
}

/// `dim $text-muted`: ANSI themes use the SGR dim, truecolor blends toward the row band.
fn dim_muted(background: Color) -> Style {
    if theme::is_ansi() {
        theme::muted_style()
    } else {
        theme::text(theme::blend(
            background,
            theme::text_muted(),
            theme::DIM_FACTOR,
        ))
    }
}

/// The row's code, from its side's whole-text highlight, dimmed on removed ANSI rows.
fn body(code: &str, prefix: char, highlighted: Option<Vec<Span<'static>>>) -> Vec<Span<'static>> {
    let code = expand(code);
    // Without a band to tell the sides apart.
    let dim = prefix == '-' && band(prefix).is_none();
    let plain = || {
        let style = theme::text(theme::code_plain());
        vec![Span::styled(
            code.clone(),
            if dim {
                style.add_modifier(Modifier::DIM)
            } else {
                style
            },
        )]
    };
    let Some(spans) = highlighted else {
        return plain();
    };
    spans
        .into_iter()
        .map(|span| {
            if dim {
                let style = span.style.add_modifier(Modifier::DIM);
                span.style(style)
            } else {
                span
            }
        })
        .collect()
}
