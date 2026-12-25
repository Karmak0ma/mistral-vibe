//! The line numbers and signs that lead diff rows, which a copy skips.

use ratatui::text::Line;

use super::LinkedLines;
use crate::selection::Fold;

/// Sorted `(line, columns)`.
#[derive(Clone, Default)]
pub(super) struct Gutters(Vec<(usize, u16)>);

impl Gutters {
    pub(super) fn append(&mut self, other: Self, offset: usize) {
        self.extend(
            other
                .0
                .into_iter()
                .map(|(line, width)| (line + offset, width)),
        );
    }

    /// Make room for a line inserted at `at`.
    pub(super) fn shift(&mut self, at: usize) {
        let below = self.0.iter_mut().filter(|(line, _)| *line >= at);
        below.for_each(|(line, _)| *line += 1);
    }

    pub(super) fn at(&self, line: usize) -> Option<u16> {
        let index = self.0.binary_search_by_key(&line, |(line, _)| *line).ok()?;
        Some(self.0[index].1)
    }

    pub(super) fn retained_bytes(&self) -> usize {
        self.0.capacity() * std::mem::size_of::<(usize, u16)>()
    }
}

impl Extend<(usize, u16)> for Gutters {
    fn extend<I: IntoIterator<Item = (usize, u16)>>(&mut self, rows: I) {
        self.0.extend(rows);
    }
}

impl LinkedLines {
    /// The `(line, columns)` of each diff row's line number and sign, in order.
    pub fn gutters(&self) -> &[(usize, u16)] {
        &self.gutters.0
    }

    /// [`Self::push_folded`] for a diff row, whose text starts after `gutter` columns.
    pub fn push_diff(&mut self, line: Line<'static>, fold: Option<Fold>, gutter: u16) {
        if gutter > 0 {
            self.gutters.0.push((self.len(), gutter));
        }
        self.push_folded(line, fold);
    }
}
