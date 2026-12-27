//! What a shell call's block shows besides its output: its purpose, command and outcome.

use serde_json::Value;

use super::EffectEntry;
use crate::utils::datetime;

/// Names the kind of call, as an extension's card does.
pub const SHELL_LABEL: &str = "[bash]";

/// Shorter calls do not show how long they took.
const SHOWN_DURATION_MS: u64 = 1_000;

impl EffectEntry {
    /// The command as the model wrote it.
    pub fn shell_command(&self) -> &str {
        self.shell_input("command")
            .unwrap_or_else(|| self.summary().1)
    }

    /// The model's few words on what the command is for.
    pub fn shell_description(&self) -> Option<&str> {
        self.shell_input("description")
            .map(str::trim)
            .filter(|text| !text.is_empty())
    }

    /// How a settled call ended, as a mark and what follows it: `✗` and `failed · 12s`.
    /// `span_ms` stands in for a duration the server does not name.
    pub fn shell_outcome(&self, span_ms: Option<u64>) -> Option<(&'static str, String)> {
        if !self.is_terminal() {
            return None;
        }
        let (mark, word) = match self.status() {
            _ if self.is_muted() => ("–", "skipped"),
            _ if self.is_denied() => ("✗", "denied"),
            Some("failed") => ("✗", "failed"),
            _ if !self.success() => ("✗", "failed"),
            _ => ("✓", ""),
        };
        let named = self.state.as_ref().map(|state| state.duration_ms as u64);
        let duration = named.filter(|&ms| ms > 0).or(span_ms).unwrap_or(0);
        let elapsed = (duration >= SHOWN_DURATION_MS).then(|| datetime::elapsed(duration));
        let parts: Vec<&str> = [word]
            .into_iter()
            .chain(elapsed.as_deref())
            .filter(|part| !part.is_empty())
            .collect();
        Some((mark, parts.join(" · ")))
    }

    fn shell_input(&self, key: &str) -> Option<&str> {
        self.input()?.get(key).and_then(Value::as_str)
    }
}
