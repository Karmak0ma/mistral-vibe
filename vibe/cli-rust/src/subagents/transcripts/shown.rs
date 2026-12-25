//! How children show their tool calls: with previews, and with the cards of extensions.

use super::SubagentTranscripts;
use crate::extension_ui::Cards;

impl SubagentTranscripts {
    /// Apply `transcript_preview_lines` to every cached child, and to those read later.
    pub fn set_preview_rows(&mut self, rows: usize) {
        self.preview_rows = rows;
        for (_, child) in &mut self.ordered {
            child.transcript.set_preview_rows(rows);
        }
    }

    /// Show these cards in every child that has their calls, now or later; see `Transcript::set_cards`.
    pub fn set_cards(&mut self, cards: Cards) -> Vec<String> {
        let children = self.ordered.iter_mut();
        let turned = children
            .flat_map(|(_, child)| child.transcript.set_cards(&cards))
            .collect();
        for (call, change) in cards {
            let known = self.cards.get(&call);
            if known.is_none_or(|known| known.revision < change.revision) {
                self.cards.insert(call, change);
            }
        }
        turned
    }

    pub fn clear_cards(&mut self) {
        self.cards.clear();
        for (_, child) in &mut self.ordered {
            child.transcript.clear_cards();
        }
    }
}
