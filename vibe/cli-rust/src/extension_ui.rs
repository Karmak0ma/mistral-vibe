//! What Python extensions show: their dialogs, which the question box asks, their status texts in
//! the bottom bar, and the keys that run their commands.

use std::collections::HashSet;
use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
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
    /// One text per extension that has one.
    pub status: Vec<String>,
    /// Dialogs answered here that the server may still list, as its state can cross the answer.
    answered: HashSet<String>,
}

/// An `extensions/ui/read` answer or the params of `extensions/ui/updated`.
#[derive(Debug, Default, Deserialize)]
pub struct Shown {
    #[serde(default)]
    status: Vec<String>,
    #[serde(default)]
    dialogs: Vec<Dialog>,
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
}

/// Take the extensions a `{runtime: {...}}` value names.
pub fn apply_runtime(app: &mut App, runtime: &Value) {
    app.extension_commands = crate::commands::extension::read(runtime);
    app.extension_ui.active = runtime
        .pointer("/runtime/extensionsActive")
        .and_then(Value::as_bool)
        .unwrap_or_default();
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

pub fn apply_event(app: &mut App, event: Event) {
    match event {
        Event::Read(session_id, shown) => {
            if app.session.session_id.as_deref() == Some(&session_id) {
                show(app, shown);
            }
        }
        Event::AnswerFailed(id, error) => {
            // The server's next state brings the dialog back.
            app.extension_ui.answered.remove(&id);
            crate::notices::failed(app, &format!("Failed to answer the extension: {error}"));
        }
    }
}

/// Make the screen match `shown`: open the new dialogs and close those that are gone.
fn show(app: &mut App, shown: Shown) {
    app.extension_ui.status = shown.status;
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
    let command = app.extension_commands.iter().find(|command| {
        command
            .shortcut
            .as_deref()
            .is_some_and(|text| is_key(text, key))
    });
    command.is_some_and(|command| {
        crate::commands::extension::run(app, client, command.name.clone(), String::new())
    })
}

/// Whether `text`, such as `ctrl+alt+x`, `alt+up` or `f2`, names `key`.
fn is_key(text: &str, key: &KeyEvent) -> bool {
    let mut parts = text.split('+').rev();
    let code = match parts.next().unwrap_or_default() {
        "up" => KeyCode::Up,
        "down" => KeyCode::Down,
        "left" => KeyCode::Left,
        "right" => KeyCode::Right,
        name => match (name.strip_prefix('f'), name.chars().next()) {
            (Some(number), _) if !number.is_empty() => {
                let Ok(number) = number.parse() else {
                    return false;
                };
                KeyCode::F(number)
            }
            (_, Some(character)) => KeyCode::Char(character),
            _ => return false,
        },
    };
    let modifiers = parts.fold(KeyModifiers::NONE, |all, name| match name {
        "ctrl" => all | KeyModifiers::CONTROL,
        "alt" => all | KeyModifiers::ALT,
        _ => all,
    });
    key.code == code && key.modifiers == modifiers
}
