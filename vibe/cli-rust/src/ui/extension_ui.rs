//! The panels of extensions beside the conversation, and the screen one shows in its place.

use ratatui::layout::Rect;
use ratatui::style::{Color, Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Borders, Padding, Paragraph};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::{hint_line, list_cursor, styled_text, theme, todo};
use crate::app::App;
use crate::extension_ui::{screen, Row, Text};
use crate::hints::{action, key};
use crate::mouse::{self, MouseTarget};

/// Panels stay open without the user's doing, so they need more room than the plan panel.
const MIN_PANEL_WIDTH: u16 = 100;
/// Below this height the plan panel keeps the column for itself.
const MIN_SHARED_HEIGHT: u16 = 12;

/// The session's area, the plan panel's and that of the extensions' panels.
pub fn split(app: &App, area: Rect) -> (Rect, Option<Rect>, Option<Rect>) {
    let (main, plan) = todo::split(app, area);
    if app.extension_ui.panels.is_empty() || area.width < MIN_PANEL_WIDTH {
        return (main, plan, None);
    }
    let Some(plan) = plan else {
        let (main, column) = todo::column(area);
        return (main, None, Some(column));
    };
    if area.height < MIN_SHARED_HEIGHT {
        return (main, Some(plan), None);
    }
    let above = Rect {
        height: plan.height / 2,
        ..plan
    };
    let below = Rect {
        y: above.bottom(),
        height: plan.height - above.height,
        ..plan
    };
    (main, Some(above), Some(below))
}

/// Every panel, one below the other. The column scrolls as a whole.
pub fn draw_panels(app: &mut App, f: &mut Frame, area: Rect) {
    f.buffer_mut().set_style(area, theme::screen_style());
    let block = Block::default()
        .borders(Borders::LEFT)
        .border_style(theme::border_style())
        .padding(Padding::horizontal(1));
    let inner = block.inner(area);
    f.render_widget(block, area);
    mouse::register_region(app, area, MouseTarget::ExtensionPanels);
    let width = inner.width as usize;
    let mut lines: Vec<(Line, Option<String>)> = Vec::new();
    for panel in &app.extension_ui.panels {
        if !lines.is_empty() {
            lines.push(Default::default());
        }
        let title = Style::new()
            .fg(theme::primary())
            .add_modifier(Modifier::BOLD);
        let title = cut(vec![Span::styled(panel.title.clone(), title)], width);
        lines.push((title.into(), None));
        for row in &panel.rows {
            let command = row.command();
            for line in panel_lines(row, width) {
                lines.push((line, command.map(str::to_owned)));
            }
        }
    }
    let state = &mut app.extension_ui;
    let hidden = lines.len().saturating_sub(inner.height.into());
    state.panel_scroll = state.panel_scroll.min(hidden);
    state.panel_clicks.clear();
    let shown = lines.into_iter().skip(state.panel_scroll);
    let mut painted = Vec::new();
    for (y, (line, command)) in (inner.y..inner.bottom()).zip(shown) {
        if let Some(command) = command {
            let row = Rect::new(inner.x, y, inner.width, 1);
            state.panel_clicks.push((row, command));
        }
        painted.push(line);
    }
    f.render_widget(Paragraph::new(painted), inner);
}

/// The open screen: a title row, a blank one, and the extension's rows.
pub fn draw_screen(app: &mut App, f: &mut Frame, area: Rect) {
    f.buffer_mut().set_style(area, theme::screen_style());
    mouse::register_region(app, area, MouseTarget::ExtensionScreen);
    app.view.selection_region = crate::selection::Region::default();
    let Some(shown) = &app.extension_ui.screen else {
        return;
    };
    let inner = Rect::new(
        area.x + 1.min(area.width),
        area.y,
        area.width.saturating_sub(2),
        area.height,
    );
    let title = theme::text(theme::primary()).add_modifier(Modifier::BOLD);
    let mut title = vec![
        Span::styled(shown.title.clone(), title),
        Span::styled(format!("  {}", shown.extension), theme::muted_style()),
    ];
    if crate::extension_ui::lost_input(app) {
        let warning = theme::text(theme::warning());
        title.push(Span::styled("  does not respond, keys are lost", warning));
    }
    let hint = hint_line::spans(&[(key::CTRL_C, action::CLOSE)]);
    let title = apart(title, hint, inner.width.into());
    f.render_widget(Paragraph::new(title), Rect { height: 1, ..inner });
    let body = Rect {
        y: inner.y + 2.min(inner.height),
        height: inner.height.saturating_sub(2),
        ..inner
    };
    let rows = shown.rows.iter().take(body.height.into());
    let lines: Vec<Line> = rows
        .map(|row| screen_line(row, body.width.into()))
        .collect();
    f.render_widget(Paragraph::new(lines), body);
    screen::drawn(app, body);
}

fn screen_line(row: &Row, width: usize) -> Line<'static> {
    match row {
        Row::Meter { fraction, style } => meter(*fraction, style, width),
        Row::Line {
            left,
            right,
            selected,
            ..
        } => marked(apart(spans(left), spans(right), width), *selected, width),
    }
}

/// Like a screen's row, but a text with nothing to its right wraps.
pub fn panel_lines(row: &Row, width: usize) -> Vec<Line<'static>> {
    match row {
        Row::Line {
            left,
            right,
            selected,
            ..
        } if right.is_empty() => {
            let rows = styled_text::wrap_hard(&spans(left), width);
            if rows.is_empty() {
                return vec![Line::default()];
            }
            let lines = rows.into_iter().map(Line::from);
            lines.map(|line| marked(line, *selected, width)).collect()
        }
        _ => vec![screen_line(row, width)],
    }
}

/// `left` and `right` at the two edges; `left` is cut to leave a cell between them.
fn apart(left: Vec<Span<'static>>, right: Vec<Span<'static>>, width: usize) -> Line<'static> {
    let mut right = cut(right, width);
    let taken = cells(&right);
    if taken == 0 {
        return cut(left, width).into();
    }
    let mut line = cut(left, width.saturating_sub(taken + 1));
    // A wide character in a column too narrow for it goes over the width.
    let gap = width.saturating_sub(taken + cells(&line));
    line.push(Span::raw(" ".repeat(gap)));
    line.append(&mut right);
    line.into()
}

/// The bar of a list's chosen row over the whole width. Its text color wins: others may not read on it.
fn marked(line: Line<'static>, selected: bool, width: usize) -> Line<'static> {
    if !selected {
        return line;
    }
    let gap = width.saturating_sub(cells(&line.spans));
    let mut spans = line.spans;
    spans.push(Span::raw(" ".repeat(gap)));
    for span in &mut spans {
        span.style = span.style.patch(list_cursor::style());
    }
    spans.into()
}

fn meter(fraction: f64, style: &str, width: usize) -> Line<'static> {
    let full = (fraction.clamp(0.0, 1.0) * width as f64).round() as usize;
    Line::from(vec![
        Span::styled("━".repeat(full), resolve(style)),
        Span::styled("━".repeat(width - full), theme::text(theme::gauge_track())),
    ])
}

fn cells(spans: &[Span]) -> usize {
    spans.iter().map(|span| span.content.width()).sum()
}

fn cut(spans: Vec<Span<'static>>, width: usize) -> Vec<Span<'static>> {
    if cells(&spans) <= width {
        return spans;
    }
    let Some(room) = width.checked_sub(1).filter(|&room| room > 0) else {
        return vec![Span::raw("…".repeat(width))];
    };
    let (mut kept, _) = styled_text::split_at_width(&spans, room);
    kept.push(Span::raw("…"));
    kept
}

pub fn spans(texts: &[Text]) -> Vec<Span<'static>> {
    let span = |text: &Text| Span::styled(text.text.clone(), resolve(&text.style));
    texts.iter().map(span).collect()
}

/// The words of `vibe.extensions.Span.style`. The server has checked them; a newer one may know more.
pub fn resolve(words: &str) -> Style {
    let mut style = theme::text(theme::foreground());
    let mut words = words.split_whitespace();
    while let Some(word) = words.next() {
        style = match word {
            "bold" => style.add_modifier(Modifier::BOLD),
            "italic" => style.add_modifier(Modifier::ITALIC),
            "underline" => style.add_modifier(Modifier::UNDERLINED),
            "muted" => style.patch(theme::muted_style()),
            "on" => match words.next().and_then(color) {
                Some(color) => style.bg(color),
                None => style,
            },
            _ => color(word).map_or(style, |color| style.fg(color)),
        };
    }
    style
}

/// A color of those words. `None` too for one the terminal has none for.
pub fn color(word: &str) -> Option<Color> {
    match word {
        "text" => Some(theme::foreground()),
        "muted" => Some(theme::muted()),
        "accent" => Some(theme::primary()),
        "success" => Some(theme::success()),
        "warning" => Some(theme::warning()),
        "error" => Some(theme::error()),
        "track" => Some(theme::gauge_track()),
        "surface" if theme::is_ansi() => theme::fixed::card_background(),
        "surface" => Some(theme::surface()),
        _ => theme::color_system::from_hex(word),
    }
}
