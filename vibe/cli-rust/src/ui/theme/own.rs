//! The colors only a user's theme has. `None` keeps what Vibe's own themes show.

use ratatui::style::Color;

/// A struct of optional colors that a theme file sets by the names of the fields.
macro_rules! colors {
    ($(#[$doc:meta])* $name:ident { $($(#[$about:meta])* $field:ident),* $(,)? }) => {
        $(#[$doc])*
        #[derive(Clone, Copy, Debug, Default, PartialEq)]
        pub struct $name {
            $($(#[$about])* pub $field: Option<Color>,)*
        }

        impl $name {
            /// Whether `name` is one of its colors, now set to `color`.
            pub(super) fn set(&mut self, name: &str, color: Color) -> bool {
                match name {
                    $(stringify!($field) => self.$field = Some(color),)*
                    _ => return false,
                }
                true
            }
        }
    };
}

colors! {
    /// The backgrounds that tell the blocks of a conversation apart, and the text on them.
    Blocks {
        user,
        user_text,
        assistant,
        thinking,
        thinking_text,
        /// A tool call that ended well; the two below fall back to it.
        tool,
        tool_running,
        tool_error,
        /// What a call did (`Read`, `[bash]`), and what it did it to.
        tool_title,
        tool_detail,
    }
}

colors! {
    /// Text and lines of the whole screen that otherwise follow from the palette.
    Screen {
        muted,
        /// The lines above and below the input box.
        input_border,
    }
}

colors! {
    /// The parts of an answer.
    Markdown {
        heading,
        strong,
        code,
        link,
        list,
        table_header,
        fence,
    }
}

colors! {
    /// The tokens of highlighted code.
    Syntax {
        comment,
        keyword,
        function,
        class,
        builtin,
        string,
        number,
        constant,
        variable,
        operator,
        decorator,
        tag,
        attribute,
    }
}

/// All of them, of one theme.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Own {
    pub blocks: Blocks,
    pub thinking_italic: bool,
    pub screen: Screen,
    pub markdown: Markdown,
    pub syntax: Syntax,
}
