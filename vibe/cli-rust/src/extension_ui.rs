//! What Python extensions show: their dialogs, which the question box asks, their status texts in
//! the bottom bar, their panels and screens, and the keys that run their commands.

pub mod screen;

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use crossterm::event::{KeyEvent, MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::Rect;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::app::App;
use crate::question_app::{self, QuestionSource};
use crate::server::{
    method, Client, QuestionChoice, UserQuestion, UserQuestionRequest, UserQuestionResult,
};

/// What the app keeps of the last state the server sent.
#[derive(Debug, Default)]
pub struct State {
    /// Whether the server has extensions. Without them there is nothing to ask it for.
    active: bool,
    /// What the model takes, when an extension can hold compactions.
    model_window: Option<u64>,
    /// Whether one does now.
    holds_compaction: bool,
    /// One text per extension that has one.
    pub status: Vec<String>,
    /// Dialogs answered here that the server may still list, as its state can cross the answer.
    answered: HashSet<String>,
    pub panels: Vec<Panel>,
    /// Lines scrolled off the top of the panels' column.
    pub panel_scroll: usize,
    /// The rows of the last frame that run a command, and the command.
    pub panel_clicks: Vec<(Rect, String)>,
    pub screen: Option<screen::Screen>,
    /// Where its rows are.
    area: Rect,
    /// Screens closed here that the server may still list.
    closed: HashSet<String>,
    input: screen::Input,
}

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
#[derive(Debug, Default, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Shown {
    #[serde(default)]
    status: Vec<String>,
    #[serde(default)]
    dialogs: Vec<Dialog>,
    #[serde(default)]
    panels: Vec<Panel>,
    #[serde(default)]
    screen: Option<screen::Screen>,
    #[serde(default)]
    holds_compaction: bool,
    /// Those that changed; in the answer to a read, all.
    #[serde(default)]
    cards: Cards,
}

#[derive(Debug, Deserialize)]
struct Dialog {
    id: String,
    extension: String,
    title: String,
    #[serde(default)]
    detail: String,
    /// The choices; without them the user types a text.
    #[serde(default)]
    options: Option<Vec<String>>,
}

impl Dialog {
    fn request(self) -> UserQuestionRequest {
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

pub enum Event {
    /// The state of the session named, which may not be the one shown any more.
    Read(String, Shown),
    /// The server did not take the answer to this dialog.
    AnswerFailed(String, String),
    /// The server has what the user did on a screen, or never will.
    InputTaken,
}

/// Take the extensions a `{runtime: {...}}` value names.
pub fn apply_runtime(app: &mut App, runtime: &Value) {
    app.extension_commands = crate::commands::extension::read(runtime);
    app.extension_ui.active = runtime
        .pointer("/runtime/extensionsActive")
        .and_then(Value::as_bool)
        .unwrap_or_default();
    app.extension_ui.model_window = runtime
        .pointer("/runtime/modelContextWindow")
        .and_then(Value::as_u64);
}

/// The context tokens in use, and how many there can be: until Vibe compacts, or all the model
/// takes while an extension keeps Vibe from that.
pub fn context_gauge(app: &App) -> (u64, u64) {
    let (used, limit) = app.session.tokens;
    let state = &app.extension_ui;
    let window = state.model_window.filter(|_| state.holds_compaction);
    (used, window.unwrap_or(limit))
}

/// Ask the server what extensions show in the session just opened, which also tells it that
/// they can show something here.
pub fn read(app: &App, client: &Arc<Client>) {
    let session_id = app.session.session_id.clone();
    let Some(session_id) = session_id.filter(|_| app.extension_ui.active) else {
        return;
    };
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = json!({"sessionId": session_id});
        let shown = client
            .request(method::EXTENSIONS_UI_READ, params)
            .await
            .and_then(|value| Ok(Shown::deserialize(value)?))
            .unwrap_or_else(|error| {
                tracing::warn!(%error, "cannot read what extensions show");
                Shown::default()
            });
        Event::Read(session_id, shown)
    });
}

pub fn on_updated(app: &mut App, params: &Value) {
    match Shown::deserialize(params) {
        Ok(shown) => show(app, shown),
        Err(error) => tracing::warn!(%error, "unreadable extension state"),
    }
}

pub fn apply_event(app: &mut App, client: &Arc<Client>, event: Event) {
    match event {
        Event::Read(session_id, shown) => {
            if app.session.session_id.as_deref() == Some(&session_id) {
                show(app, shown);
            }
        }
        Event::InputTaken => screen::send(app, client),
        Event::AnswerFailed(id, error) => {
            // The server's next state brings the dialog back.
            app.extension_ui.answered.remove(&id);
            crate::notices::failed(app, &format!("Failed to answer the extension: {error}"));
        }
    }
}

/// Make the screen match `shown`: open the new dialogs and close those that are gone.
fn show(app: &mut App, shown: Shown) {
    app.view.transcript.set_cards(&shown.cards);
    app.subagents.transcripts.set_cards(shown.cards);
    let state = &mut app.extension_ui;
    state.status = shown.status;
    state.panels = shown.panels;
    state.holds_compaction = shown.holds_compaction;
    let top = shown.screen.as_ref().map(|screen| screen.id.as_str());
    state.closed.retain(|id| Some(id.as_str()) == top);
    let open = |screen: &screen::Screen| !state.closed.contains(&screen.id);
    state.screen = shown.screen.filter(open);
    let listed: HashSet<String> = shown.dialogs.iter().map(|each| each.id.clone()).collect();
    for id in question_app::extension_dialogs(app) {
        if !listed.contains(&id) {
            question_app::dismiss(app, &QuestionSource::Extension(id));
        }
    }
    app.extension_ui.answered.retain(|id| listed.contains(id));
    for dialog in shown.dialogs {
        if !app.extension_ui.answered.contains(&dialog.id) {
            let source = QuestionSource::Extension(dialog.id.clone());
            question_app::ask(app, source, dialog.request());
        }
    }
}

/// Send the user's answer to the dialog `id`, or that there is none.
pub fn answer(app: &mut App, client: &Arc<Client>, id: String, result: UserQuestionResult) {
    let Some(session_id) = app.session.session_id.clone() else {
        return;
    };
    let answer = result.answers.into_iter().next().map(|each| each.answer);
    app.extension_ui.answered.insert(id.clone());
    let tx = app.events.clone();
    let client = client.clone();
    crate::work::spawn(async move {
        let params = json!({"sessionId": session_id, "dialogId": id, "answer": answer});
        if let Err(error) = client.request(method::EXTENSIONS_UI_ANSWER, params).await {
            let failed = Event::AnswerFailed(id, format!("{error:#}"));
            crate::input::deliver(tx, failed).await;
        }
    });
}

/// Run the extension command `key` belongs to; `false` leaves the key to the prompt.
pub fn run_shortcut(app: &App, client: &Arc<Client>, key: &KeyEvent) -> bool {
    let Some(name) = screen::key_name(key) else {
        return false;
    };
    let mut commands = app.extension_commands.iter();
    let command = commands.find(|command| command.shortcut.as_ref() == Some(&name));
    command.is_some_and(|command| {
        crate::commands::extension::run(app, client, command.name.clone(), String::new())
    })
}

/// The painted panel row at `at` that runs a command.
pub fn panel_click(app: &App, at: (u16, u16)) -> Option<&(Rect, String)> {
    let mut rows = app.extension_ui.panel_clicks.iter();
    rows.find(|(row, _)| row.contains(at.into()))
}

pub fn panel_mouse(app: &App, client: &Arc<Client>, event: MouseEvent) {
    let at = (event.column, event.row);
    if event.kind != MouseEventKind::Up(MouseButton::Left) || !crate::mouse::clicked(app, at) {
        return;
    }
    if let Some((_, command)) = panel_click(app, at) {
        let (name, args) = command.split_once(' ').unwrap_or((command, ""));
        crate::commands::extension::run(app, client, name.into(), args.trim().into());
    }
}
