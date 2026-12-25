//! What Python extensions show in the terminal, and the keys and clicks that run their commands.

pub mod screen;
mod shown;

use std::collections::HashSet;
use std::sync::Arc;

use crossterm::event::{KeyEvent, MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::Rect;
use serde_json::{json, Value};

use crate::app::App;
use crate::question_app::{self, QuestionSource};
use crate::server::{method, Client, UserQuestionResult};
pub use shown::{Card, CardChange, CardRow, Cards, Panel, Row, Shown, Text};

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

/// The context tokens in use and their limit: all the model takes while an extension holds compactions.
pub fn context_gauge(app: &App) -> (u64, u64) {
    let (used, limit) = app.session.tokens;
    let state = &app.extension_ui;
    let window = state.model_window.filter(|_| state.holds_compaction);
    (used, window.unwrap_or(limit))
}

/// Ask the server what extensions show in this session, which also tells it that they can.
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
            .map(|value| Shown::read(&value))
            .unwrap_or_else(|error| {
                tracing::warn!(%error, "cannot read what extensions show");
                Shown::default()
            });
        Event::Read(session_id, shown)
    });
}

pub fn on_updated(app: &mut App, params: &Value) {
    show(app, Shown::read(params));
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
            // The dialog still waits: the state, read again, brings it back.
            app.extension_ui.answered.remove(&id);
            read(app, client);
            crate::notices::failed(app, &format!("Failed to answer the extension: {error}"));
        }
    }
}

/// Whether keys typed on the open screen were lost, as the server took none for long.
pub fn lost_input(app: &App) -> bool {
    app.extension_ui.input.lost
}

/// Make the screen match `shown`: open the new dialogs and close those that are gone.
fn show(app: &mut App, shown: Shown) {
    let mut refolded = app.view.transcript.set_cards(&shown.cards);
    refolded.extend(app.subagents.transcripts.set_cards(shown.cards));
    for id in refolded {
        app.view.expanded.remove(&id);
    }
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
