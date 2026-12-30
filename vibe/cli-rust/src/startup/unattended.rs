//! `VIBE_EXIT_ON_FAILURE`: a terminal nobody watches must not wait on an error.

use crate::app::{App, Status};

pub fn enabled() -> bool {
    std::env::var_os("VIBE_EXIT_ON_FAILURE").is_some_and(|value| !value.is_empty())
}

/// Why the session never started, or lost its server.
pub fn failure(app: &App) -> Option<String> {
    (app.session.status == Status::Failed).then(|| {
        let error = app.session.startup_error.as_deref();
        format!("Vibe failed: {}", error.unwrap_or("unknown error"))
    })
}
