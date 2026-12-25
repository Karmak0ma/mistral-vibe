//! The bytes that lines kept in a cache hold.

use ratatui::text::Line;

use super::{LinkedLines, Run, Target};
use crate::selection::Fold;

impl LinkedLines {
    pub(in crate::ui::markdown) fn retained_bytes(&self) -> usize {
        self.lines.capacity() * std::mem::size_of::<Line<'static>>()
            + self.runs.capacity() * std::mem::size_of::<Vec<Run>>()
            + self
                .runs
                .iter()
                .map(|runs| runs.capacity() * std::mem::size_of::<Run>())
                .sum::<usize>()
            + self.targets.capacity() * std::mem::size_of::<Target>()
            + self.folds.capacity() * std::mem::size_of::<Option<Fold>>()
            + self.gaps.capacity() * std::mem::size_of::<usize>()
            + self.gutters.retained_bytes()
            + self
                .targets
                .iter()
                .map(|target| target.url.capacity())
                .sum::<usize>()
    }
}
