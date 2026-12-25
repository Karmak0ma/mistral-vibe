//! What extensions show for tool calls in place of their results.

use super::grouping::opens_unfolded;
use super::{StoredEntry, Transcript};
use crate::extension_ui::{Card, Cards};
use crate::server::HistoryEntry;

impl Transcript {
    /// Take the cards that are newer than those known; the ids of the entries whose default fold turned.
    pub fn set_cards(&mut self, cards: &Cards) -> Vec<String> {
        let mut turned = Vec::new();
        for (call, change) in cards {
            let known = self.cards.get(call);
            if known.is_some_and(|known| known.revision >= change.revision) {
                continue;
            }
            let had_card = known.is_some_and(|known| known.card.is_some());
            self.cards.insert(call.clone(), change.clone());
            self.next_rev += 1;
            let shows = |stored: &&mut StoredEntry| call_id(&stored.typed) == Some(call);
            let Some(stored) = self.entries.iter_mut().rev().find(shows) else {
                continue;
            };
            stored.rev = self.next_rev;
            let opens = opens_unfolded(&stored.typed, self.preview_rows);
            if opens && had_card != change.card.is_some() {
                turned.push(stored.id.clone());
            }
        }
        turned
    }

    /// Forget the cards of a session that is left.
    pub fn clear_cards(&mut self) {
        self.cards.clear();
        self.next_rev += 1;
    }

    pub(super) fn card(&self, stored: &StoredEntry) -> Option<&Card> {
        self.cards.get(call_id(&stored.typed)?)?.card.as_deref()
    }
}

fn call_id(entry: &HistoryEntry) -> Option<&str> {
    match entry {
        HistoryEntry::Effect(effect) => effect.tool_call_id.as_deref(),
        _ => None,
    }
}
