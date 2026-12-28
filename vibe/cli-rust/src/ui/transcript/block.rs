//! The background a theme gives a kind of transcript entry, painted under rows that are already laid out:
//! no row moves, so clicks, search and copies need not know of it.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;
use ratatui::style::Color;

use super::entry::{ExpansionView, RenderedEntry, DETAILS_INDENT};
use super::search_highlight;
use super::viewport::railed;
use crate::server::HistoryEntry;
use crate::transcript::{TranscriptEntry, TurnDetails};
use crate::ui::theme;

/// Rows a queued prompt's header takes above it: a gap, the header and its separator.
const QUEUE_HEADER_ROWS: usize = 3;

pub(super) struct Block {
    color: Color,
    /// The entry's rows above the block.
    first: usize,
    /// The row after its last one.
    end: usize,
    /// The columns left of it, which hold the rail of a group.
    indent: u16,
    /// The rows of a diff, by row of the entry. They stay on the plain background, which the colors of
    /// their bands are made for: a green block hides the green of an added row.
    diff: Vec<usize>,
}

impl Block {
    /// The block of an entry whose own rows show; `None` when the theme gives its kind no color.
    pub(super) fn of(
        entry: &TranscriptEntry<'_>,
        rendered: &RenderedEntry,
        details: Option<&TurnDetails>,
        expansion: &ExpansionView<'_>,
    ) -> Option<Self> {
        let color = color(entry)?;
        let mut above = search_highlight::header_rows(entry, details, expansion.details);
        if entry.queue_header {
            above += QUEUE_HEADER_ROWS;
        }
        let gaps = rendered.gaps();
        let margin = (above..)
            .take_while(|row| gaps.binary_search(row).is_ok())
            .count();
        // A prompt and a tool call have two rows above them, and the lower one is their padding.
        let margin = match entry.entry {
            HistoryEntry::Message(_) | HistoryEntry::Effect(_) if margin > 1 => margin - 1,
            _ => margin,
        };
        // The row below the last step of a `Worked for` group is not of that step.
        let closes = expansion.details.is_some_and(|step| step.last(entry.index));
        Some(Self {
            color,
            first: above + margin,
            end: rendered.lines().len() - usize::from(closes),
            indent: if railed(expansion, entry) {
                DETAILS_INDENT
            } else {
                0
            },
            diff: rendered.gutters().iter().map(|&(row, _)| row).collect(),
        })
    }

    /// Paint it in `rect`, which shows the entry from its row `offset` on.
    pub(super) fn paint(&self, buffer: &mut Buffer, rect: Rect, offset: u16) {
        let indent = self.indent.min(rect.width);
        for (line, row) in rect.rows().zip(usize::from(offset)..) {
            if (self.first..self.end).contains(&row) && !self.diff.contains(&row) {
                let area = Rect {
                    x: line.x + indent,
                    width: line.width - indent,
                    ..line
                };
                fill(buffer, area, self.color);
            }
        }
    }
}

/// Whether a tool call has a blank row above and below it inside its block. The members of a group are packed.
pub(super) fn padded(entry: &TranscriptEntry<'_>) -> bool {
    entry.group.is_none()
        && matches!(entry.entry, HistoryEntry::Effect(_))
        && color(entry).is_some()
}

/// Put `color` behind the cells of `rect` that have no background of their own, as a changed diff row has.
pub(super) fn fill(buffer: &mut Buffer, rect: Rect, color: Color) {
    let plain = theme::background();
    for position in rect.intersection(buffer.area).positions() {
        let cell = &mut buffer[position];
        if cell.bg == plain || cell.bg == Color::Reset {
            cell.bg = color;
        }
    }
}

fn color(entry: &TranscriptEntry<'_>) -> Option<Color> {
    let blocks = theme::blocks();
    match entry.entry {
        HistoryEntry::Message(message) => match message.role.as_str() {
            "user" | crate::side_question::QUESTION_ROLE => blocks.user,
            "assistant" => blocks.assistant,
            _ => None,
        },
        HistoryEntry::Reasoning(_) => blocks.thinking,
        HistoryEntry::Effect(_) if entry.entry.in_progress() => blocks.tool_running,
        HistoryEntry::Effect(effect) if !effect.success() || effect.status() == Some("failed") => {
            blocks.tool_error
        }
        HistoryEntry::Effect(_) => blocks.tool,
        _ => None,
    }
}
