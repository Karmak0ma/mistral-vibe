//! The state of extensions as the server sends it.

use std::collections::HashMap;
use std::sync::Arc;

use serde::de::DeserializeOwned;
use serde::Deserialize;
use serde_json::Value;

use super::screen::Screen;
use crate::server::{QuestionChoice, UserQuestion, UserQuestionRequest};

#[derive(Debug, Deserialize)]
pub struct Panel {
    pub title: String,
    pub rows: Vec<Row>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(tag = "kind", rename_all = "lowercase")]
pub enum Row {
    Line {
        left: Vec<Text>,
        #[serde(default)]
        right: Vec<Text>,
        #[serde(default)]
        selected: bool,
        #[serde(default)]
        command: Option<String>,
    },
    Meter {
        fraction: f64,
        #[serde(default)]
        style: String,
    },
}

/// What the transcript shows of a tool call in place of its result.
#[derive(Debug, Deserialize)]
pub struct Card {
    pub title: Vec<Text>,
    pub rows: Vec<CardRow>,
    /// In place of `rows` when open; `None` for the call's result.
    #[serde(default)]
    pub expanded: Option<Vec<CardRow>>,
    #[serde(default)]
    pub background: String,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "kind", rename_all = "lowercase")]
pub enum CardRow {
    Markdown {
        text: String,
    },
    #[serde(rename_all = "camelCase")]
    Diff {
        old: String,
        new: String,
        #[serde(default)]
        path: String,
        #[serde(default)]
        start_line: Option<u32>,
    },
    #[serde(untagged)]
    Row(Row),
}

/// A call's card, or that it has none any more.
#[derive(Clone, Debug, Deserialize)]
pub struct CardChange {
    /// Grows with every change: a read and an update can arrive in the wrong order.
    pub revision: u64,
    #[serde(default)]
    pub card: Option<Arc<Card>>,
}

/// By tool call.
pub type Cards = HashMap<String, CardChange>;

#[derive(Clone, Debug, Deserialize)]
pub struct Text {
    pub text: String,
    #[serde(default)]
    pub style: String,
}

impl Row {
    pub fn command(&self) -> Option<&str> {
        match self {
            Row::Line { command, .. } => command.as_deref(),
            Row::Meter { .. } => None,
        }
    }
}

/// An `extensions/ui/read` answer or the params of `extensions/ui/updated`.
#[derive(Debug, Default)]
pub struct Shown {
    pub(super) status: Vec<String>,
    pub(super) dialogs: Vec<Dialog>,
    pub(super) panels: Vec<Panel>,
    pub(super) screen: Option<Screen>,
    pub(super) holds_compaction: bool,
    /// Those that changed; in the answer to a read, all.
    pub(super) cards: Cards,
}

impl Shown {
    /// Each part is read by itself: one that cannot be read must not hide the others.
    pub(super) fn read(value: &Value) -> Self {
        let cards = value["cards"].as_object().into_iter().flatten();
        Self {
            status: list(value, "status"),
            dialogs: list(value, "dialogs"),
            panels: list(value, "panels"),
            screen: part("screen", &value["screen"]).flatten(),
            holds_compaction: value["holdsCompaction"].as_bool().unwrap_or_default(),
            cards: cards
                .filter_map(|(call, change)| Some((call.clone(), part("card", change)?)))
                .collect(),
        }
    }
}

fn list<T: DeserializeOwned>(value: &Value, name: &'static str) -> Vec<T> {
    let items = value[name].as_array().into_iter().flatten();
    items.filter_map(|item| part(name, item)).collect()
}

/// `value` as a `T`, or a line in the log.
fn part<T: DeserializeOwned>(name: &'static str, value: &Value) -> Option<T> {
    T::deserialize(value)
        .inspect_err(
            |error| tracing::warn!(name, %error, "unreadable part of what extensions show"),
        )
        .ok()
}

#[derive(Debug, Deserialize)]
pub(super) struct Dialog {
    pub(super) id: String,
    extension: String,
    title: String,
    #[serde(default)]
    detail: String,
    /// The choices; without them the user types a text.
    #[serde(default)]
    options: Option<Vec<String>>,
}

impl Dialog {
    pub(super) fn request(self) -> UserQuestionRequest {
        let choice = |label| QuestionChoice {
            label,
            description: String::new(),
            recommended: false,
        };
        UserQuestionRequest {
            questions: vec![UserQuestion {
                question: self.title,
                context: self.detail,
                header: String::new(),
                hide_other: self.options.is_some(),
                options: self.options.into_iter().flatten().map(choice).collect(),
                multi_select: false,
            }],
            // The box is also the agent's: say who asks.
            footer_note: Some(format!("Asked by the extension {}", self.extension)),
        }
    }
}
