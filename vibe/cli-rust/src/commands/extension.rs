//! Slash commands of Python extensions, which the server names and runs without a model call.

use std::sync::Arc;

use serde::Deserialize;
use serde_json::Value;

use super::event::CommandEvent;
use super::submission::new_message_id;
use crate::app::App;
use crate::completion_manager::{CompletionEntry, Origin};
use crate::input::deliver;
use crate::server::request_error::describe;
use crate::server::{method, Client};
use crate::work::Work;

/// A command of the runtime's `extensionCommands`; the name has no slash.
#[derive(Clone, Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExtensionCommand {
    pub name: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub input_hint: Option<String>,
    /// A key that runs it from the prompt, such as `alt+s`.
    #[serde(default)]
    pub shortcut: Option<String>,
}

/// An `extensions/command` answer.
#[derive(Debug, Default, Deserialize)]
pub struct Answer {
    #[serde(default)]
    text: String,
    /// What the command asks of the model, sent as the user's prompt.
    #[serde(default)]
    prompt: Option<String>,
    /// What to do next: `reload`, `login`, `logout` or `key:<provider>`, for the server's own commands.
    #[serde(default)]
    then: Option<String>,
}

/// The commands in a `{runtime: {...}}` value; none from a server without extensions.
pub fn read(runtime: &Value) -> Vec<ExtensionCommand> {
    runtime
        .pointer("/runtime/extensionCommands")
        .and_then(|commands| Vec::deserialize(commands).ok())
        .unwrap_or_default()
}

/// The command `value` starts with, and what follows it. A built-in of the same name wins.
pub fn find<'a>(app: &'a App, value: &'a str) -> Option<(&'a ExtensionCommand, &'a str)> {
    let rest = value.strip_prefix('/')?;
    let (word, args) = rest.split_once(char::is_whitespace).unwrap_or((rest, ""));
    if super::parse(value).is_some() {
        return None;
    }
    let mut commands = app.extension_commands.iter();
    let command = commands.find(|command| command.name.eq_ignore_ascii_case(word))?;
    Some((command, args.trim()))
}

/// Rows for the slash popup.
pub fn entries(app: &App) -> impl Iterator<Item = CompletionEntry> + '_ {
    app.extension_commands.iter().filter_map(|command| {
        let label = format!("/{}", command.name);
        super::parse(&label).is_none().then(|| CompletionEntry {
            label,
            description: match &command.shortcut {
                Some(key) => format!("{} ({key})", command.description),
                None => command.description.clone(),
            },
            origin: Some(Origin::Extension),
        })
    })
}

/// The hint after `/command ` until an argument is typed.
pub fn argument_hint<'a>(app: &'a App, prefix: Option<char>, body: &str) -> Option<&'a str> {
    let word = body.strip_suffix(' ').filter(|_| prefix == Some('/'))?;
    let mut commands = app.extension_commands.iter();
    let command = commands.find(|command| command.name.eq_ignore_ascii_case(word))?;
    command.input_hint.as_deref()
}

/// Run the command; false while there is no session yet. It may wait for the user, on a dialog or a screen.
pub fn run(app: &App, client: &Arc<Client>, name: String, args: String) -> bool {
    let Some(session_id) = app.session.session_id.clone() else {
        return false;
    };
    let tx = app.command_tx.clone();
    let params = serde_json::json!({"sessionId": &session_id, "name": &name, "args": args});
    let sent = client.send_now_tracked(method::EXTENSIONS_COMMAND, params);
    crate::work::spawn_daemon(async move {
        let (answer, _work) = match sent {
            Ok(answer) => match answer.await {
                Ok((answer, work)) => (answer.map_err(anyhow::Error::new), work),
                Err(error) => (Err(error.into()), Work::start()),
            },
            Err(error) => (Err(error), Work::start()),
        };
        let answer = answer
            .map_err(|error| describe(&error))
            .and_then(|value| serde_json::from_value(value).map_err(|error| error.to_string()))
            .map_err(|error| format!("/{name} failed: {error}"));
        deliver(tx, CommandEvent::Extension { session_id, answer }).await;
    });
    true
}

/// Run `/login` or `/logout` on the server, which knows every provider; false when it cannot.
pub fn run_account(app: &App, client: &Arc<Client>, name: &str, args: &str) -> bool {
    let mut commands = app.extension_commands.iter();
    commands.any(|command| command.name == name)
        && run(app, client, name.to_owned(), args.to_owned())
}

/// Act on the answer to a command run in `session_id`; one of a conversation left since is dropped.
pub fn apply(
    app: &mut App,
    client: &Arc<Client>,
    session_id: &str,
    answer: Result<Answer, String>,
) {
    if !app.is_conversation(session_id) || app.clearing.is_some() {
        tracing::info!(
            session_id,
            "dropped a command's answer: its session was left"
        );
        return;
    }
    let transcript = &mut app.view.transcript;
    let answer = match answer {
        Ok(answer) => answer,
        Err(message) => {
            let id = new_message_id();
            crate::transcript::local::add_command_error(transcript, &id, &message);
            return;
        }
    };
    if !answer.text.is_empty() {
        crate::transcript::local::add_command_result(transcript, &new_message_id(), &answer.text);
    }
    if let Some(prompt) = answer.prompt {
        crate::message_queue::enqueue_prompt(app, client, prompt);
        crate::message_queue::resume(app, client);
    }
    match answer.then.as_deref() {
        Some("reload") => super::simple::reload_config(app, client),
        Some("login") => super::login::run(app, client),
        Some("logout") => super::logout::run(app, client),
        Some(then) => {
            if let Some(provider) = then.strip_prefix("key:") {
                crate::provider_key::ask_for_account(app, provider);
            }
        }
        None => {}
    }
}
