//! A screen of an extension: what the user does on it, in order, for the server.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::Rect;
use serde::Deserialize;
use serde_json::{json, Value};

use super::{Event, Row};
use crate::app::App;
use crate::server::{method, Client};

#[derive(Clone, Debug, Deserialize)]
pub struct Screen {
    pub(super) id: String,
    pub extension: String,
    pub title: String,
    pub rows: Vec<Row>,
}

/// Events kept while the server is busy with those before. A user does not type ahead this far.
const MAX_WAITING: usize = 256;

#[derive(Debug)]
struct Waiting {
    event: Value,
    kind: Kind,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    /// A key, a paste or a click: each counts.
    Input,
    /// One step of the mouse wheel, the first to go when there are too many.
    Wheel,
    /// A size, of which only the last counts.
    Size,
    Close,
}

/// The way from the user to the extension.
#[derive(Debug, Default)]
pub struct Input {
    /// Where the last frame drew rows, and of which screen.
    drawn: Option<(String, Rect)>,
    /// The screen the server knows the size of, and that size.
    told: Option<(String, (u16, u16))>,
    waiting: Vec<Waiting>,
    /// `waiting` was full of keys, so one was lost; the screen says so until the server answers.
    pub(super) lost: bool,
    /// Requests run side by side in the server, so one is under way at a time: keys keep their order.
    sending: bool,
}

/// The draw put the rows of the open screen in `area`.
pub fn drawn(app: &mut App, area: Rect) {
    let state = &mut app.extension_ui;
    let id = state.screen.as_ref().map(|screen| screen.id.clone());
    state.input.drawn = id.map(|id| (id, area));
}

/// Tell the server the room a screen got, after a frame that showed it first or in another size.
pub fn tell_size(app: &mut App, client: &Arc<Client>) {
    let input = &mut app.extension_ui.input;
    let Some((id, area)) = input.drawn.take() else {
        return;
    };
    let told = Some((id.clone(), (area.width, area.height)));
    if input.told != told {
        input.told = told;
        let size = json!({"kind": "resize", "width": area.width, "height": area.height});
        push(app, client, id, size, Kind::Size);
    }
    app.extension_ui.area = area;
}

pub fn handle_key(app: &mut App, client: &Arc<Client>, key: &KeyEvent) {
    let Some(name) = key_name(key) else {
        return;
    };
    let command = KeyModifiers::CONTROL | KeyModifiers::ALT;
    let text = match key.code {
        KeyCode::Char(_) if key.modifiers.intersects(command) => "",
        KeyCode::Char(' ') => " ",
        KeyCode::Char(_) => &name,
        _ => "",
    };
    let pressed = json!({"kind": "key", "name": name, "text": text});
    event(app, client, pressed, Kind::Input);
}

pub fn paste(app: &mut App, client: &Arc<Client>, text: &str) {
    event(
        app,
        client,
        json!({"kind": "key", "name": "paste", "text": text}),
        Kind::Input,
    );
}

pub fn mouse(app: &mut App, client: &Arc<Client>, mouse: MouseEvent) {
    let at = (mouse.column, mouse.row);
    let area = app.extension_ui.area;
    let mut wheel = |name| {
        event(
            app,
            client,
            json!({"kind": "key", "name": name}),
            Kind::Wheel,
        )
    };
    match mouse.kind {
        MouseEventKind::ScrollUp => wheel("up"),
        MouseEventKind::ScrollDown => wheel("down"),
        MouseEventKind::Up(MouseButton::Left)
            if crate::mouse::clicked(app, at) && area.contains(at.into()) =>
        {
            let (row, column) = (at.1 - area.y, at.0 - area.x);
            event(
                app,
                client,
                json!({"kind": "click", "row": row, "column": column}),
                Kind::Input,
            );
        }
        _ => {}
    }
}

/// Close the open screen at once: the extension may be the one that hangs.
pub fn close(app: &mut App, client: &Arc<Client>) {
    if let Some(screen) = app.extension_ui.screen.take() {
        app.extension_ui.closed.insert(screen.id.clone());
        push(
            app,
            client,
            screen.id,
            json!({"kind": "close"}),
            Kind::Close,
        );
    }
}

/// An event on the open screen, dropped before the extension has heard the size: that comes first.
fn event(app: &mut App, client: &Arc<Client>, event: Value, kind: Kind) {
    let state = &app.extension_ui;
    let id = state.screen.as_ref().map(|screen| screen.id.clone());
    let told = state.input.told.as_ref().map(|(id, _)| id);
    if let Some(id) = id.filter(|id| Some(id) == told) {
        push(app, client, id, event, kind);
    }
}

impl Input {
    /// Keep `new` in order. When full a wheel step makes room, else `new` is lost and the user told.
    fn wait(&mut self, new: Waiting) {
        let same = |old: &Waiting| old.event["screenId"] == new.event["screenId"];
        if new.kind == Kind::Size {
            self.waiting
                .retain(|old| old.kind != Kind::Size || !same(old));
        }
        if self.waiting.len() >= MAX_WAITING {
            let wheel = self.waiting.iter().position(|old| old.kind == Kind::Wheel);
            match (wheel, new.kind) {
                (Some(at), _) => drop(self.waiting.remove(at)),
                (None, Kind::Wheel) => return,
                (None, Kind::Input) => {
                    self.lost = true;
                    return;
                }
                (None, Kind::Size | Kind::Close) => {}
            }
        }
        self.waiting.push(new);
    }
}

fn push(app: &mut App, client: &Arc<Client>, id: String, mut event: Value, kind: Kind) {
    event["screenId"] = id.into();
    app.extension_ui.input.wait(Waiting { event, kind });
    if !app.extension_ui.input.sending {
        send(app, client);
    }
}

/// Send what is waiting, now that the server answered the events before.
pub(super) fn send(app: &mut App, client: &Arc<Client>) {
    let input = &mut app.extension_ui.input;
    input.lost = false;
    let waiting = std::mem::take(&mut input.waiting);
    let events: Vec<Value> = waiting.into_iter().map(|each| each.event).collect();
    let session_id = app.session.session_id.clone();
    let Some(session_id) = session_id.filter(|_| !events.is_empty()) else {
        app.extension_ui.input.sending = false;
        return;
    };
    app.extension_ui.input.sending = true;
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let params = json!({"sessionId": session_id, "events": events});
        if let Err(error) = client.request(method::EXTENSIONS_UI_INPUT, params).await {
            tracing::warn!(%error, "an extension's screen missed what the user did");
        }
        Event::InputTaken
    });
}

/// The name extensions know `key` by, such as `a`, `up`, `ctrl+alt+x` or `shift+tab`.
pub fn key_name(key: &KeyEvent) -> Option<String> {
    let mut shift = key.modifiers.contains(KeyModifiers::SHIFT);
    let name = match key.code {
        KeyCode::Char(' ') => "space".into(),
        KeyCode::Char(character) => {
            // A character with Shift is another character. Some terminals send both.
            let typed = match std::mem::take(&mut shift) {
                true => character.to_ascii_uppercase(),
                false => character,
            };
            typed.to_string()
        }
        KeyCode::F(number) => format!("f{number}"),
        KeyCode::BackTab => {
            shift = true;
            "tab".into()
        }
        KeyCode::Tab => "tab".into(),
        KeyCode::Enter => "enter".into(),
        KeyCode::Esc => "escape".into(),
        KeyCode::Backspace => "backspace".into(),
        KeyCode::Delete => "delete".into(),
        KeyCode::Insert => "insert".into(),
        KeyCode::Up => "up".into(),
        KeyCode::Down => "down".into(),
        KeyCode::Left => "left".into(),
        KeyCode::Right => "right".into(),
        KeyCode::Home => "home".into(),
        KeyCode::End => "end".into(),
        KeyCode::PageUp => "pageup".into(),
        KeyCode::PageDown => "pagedown".into(),
        _ => return None,
    };
    let known = KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SHIFT;
    if !known.contains(key.modifiers) {
        return None;
    }
    let prefix = |on: bool, text: &'static str| if on { text } else { "" };
    let ctrl = prefix(key.modifiers.contains(KeyModifiers::CONTROL), "ctrl+");
    let alt = prefix(key.modifiers.contains(KeyModifiers::ALT), "alt+");
    Some(format!("{ctrl}{alt}{}{name}", prefix(shift, "shift+")))
}
