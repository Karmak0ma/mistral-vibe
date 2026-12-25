//! The user's own themes: `<vibe home>/themes/<name>.toml`, each a built-in theme with some colors changed.

use std::path::Path;
use std::sync::RwLock;

use ratatui::style::Color;
use toml_edit::{DocumentMut, Item};

use super::color_system::rgb_from_hex;
use super::registry::{resolve_built_in, Theme, ALL, AUTO_NAME};
use super::{blend, channels};

/// The colors that tell the blocks of a conversation apart. `None` paints nothing, as in every
/// built-in theme: those stay as upstream has them.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Blocks {
    pub user: Option<Color>,
    pub user_text: Option<Color>,
    pub assistant: Option<Color>,
    pub thinking: Option<Color>,
    pub thinking_text: Option<Color>,
    /// A tool call that ended well; the two below fall back to it.
    pub tool: Option<Color>,
    pub tool_running: Option<Color>,
    pub tool_error: Option<Color>,
}

#[derive(Clone, Copy, PartialEq)]
pub(super) struct UserTheme {
    pub theme: Theme,
    pub blocks: Blocks,
}

/// Every version read so far, which no reload takes away: an index stays the key of what was
/// drawn in it, so rows cached before an edit of the file are never shown after it.
#[derive(Default)]
struct Loaded {
    versions: Vec<&'static UserTheme>,
    /// Those the files hold now, by position in `versions`.
    current: Vec<usize>,
}

static LOADED: RwLock<Loaded> = RwLock::new(Loaded {
    versions: Vec::new(),
    current: Vec::new(),
});

fn loaded() -> std::sync::RwLockReadGuard<'static, Loaded> {
    LOADED
        .read()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

pub(super) fn get(position: usize) -> Option<&'static UserTheme> {
    loaded().versions.get(position).copied()
}

pub(super) fn position_of(name: &str) -> Option<usize> {
    let loaded = loaded();
    let named = |&&at: &&usize| loaded.versions[at].theme.name == name;
    loaded.current.iter().find(named).copied()
}

/// The names of the user's themes, sorted.
pub fn names() -> Vec<&'static str> {
    let loaded = loaded();
    let name = |&at: &usize| loaded.versions[at].theme.name;
    loaded.current.iter().map(name).collect()
}

/// Read the theme files of `directory` anew. Returns what is wrong with them, for the user to read.
pub fn load(directory: &Path) -> Vec<String> {
    let mut problems = Vec::new();
    let mut files: Vec<_> = std::fs::read_dir(directory)
        .into_iter()
        .flatten()
        .filter_map(|entry| Some(entry.ok()?.path()))
        .filter(|path| {
            path.extension()
                .is_some_and(|extension| extension == "toml")
        })
        .collect();
    files.sort();
    let mut themes = Vec::new();
    for file in files {
        let Some(name) = file.file_stem().and_then(|stem| stem.to_str()) else {
            continue;
        };
        let read = std::fs::read_to_string(&file)
            .map_err(|error| error.to_string())
            .and_then(|text| parse(name, &text));
        match read {
            Ok((theme, wrong)) => {
                themes.push(theme);
                problems.extend(wrong.iter().map(|text| format!("Theme {name}: {text}")));
            }
            Err(error) => problems.push(format!("Theme {name} did not load: {error}")),
        }
    }
    let mut loaded = LOADED
        .write()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    loaded.current = themes
        .into_iter()
        .map(|theme| {
            let known = loaded.versions.iter().position(|known| **known == theme);
            known.unwrap_or_else(|| {
                // Leaked, like the built-in ones are static: one per edit of a file by hand.
                loaded.versions.push(Box::leak(Box::new(theme)));
                loaded.versions.len() - 1
            })
        })
        .collect();
    problems
}

/// The theme `text` describes, and the settings in it that are left out for being wrong.
fn parse(name: &str, text: &str) -> Result<(UserTheme, Vec<String>), String> {
    if name == AUTO_NAME || ALL.iter().any(|theme| theme.name == name) {
        return Err("Vibe has a theme of this name; rename the file".to_owned());
    }
    let document: DocumentMut = text
        .parse()
        .map_err(|error: toml_edit::TomlError| error.message().to_owned())?;
    let base = match document.get("extends") {
        None => AUTO_NAME,
        Some(item) => item
            .as_str()
            .ok_or("`extends` must be the name of a theme")?,
    };
    let base = resolve_built_in(base)
        .ok_or_else(|| format!("`extends` must be a theme of Vibe, and {base} is none"))?;
    let base = &ALL[base];
    let mut theme = Theme {
        name: known_name(name),
        ..*base
    };
    let mut blocks = Blocks::default();
    let mut wrong = Vec::new();
    let mut named = Vec::new();
    for (key, item) in document.iter() {
        let table = match (key, item) {
            ("extends", _) => continue,
            ("colors" | "blocks", Item::Table(table)) => table as &dyn toml_edit::TableLike,
            ("colors" | "blocks", Item::Value(toml_edit::Value::InlineTable(table))) => table,
            _ => {
                wrong.push(format!("`{key}` is not a setting of a theme"));
                continue;
            }
        };
        for (color, item) in table.iter() {
            let Some(value) = item.as_str().and_then(rgb_from_hex) else {
                wrong.push(format!("`{key}.{color}` must be a color like \"#1d2f3a\""));
                continue;
            };
            let known = match key {
                "colors" => set_color(&mut theme, color, value),
                _ => set_block(&mut blocks, color, value),
            };
            match known {
                true => named.push(color.to_owned()),
                false => wrong.push(format!("`{key}.{color}` is not a color of a theme")),
            }
        }
    }
    let has = |color: &str| named.iter().any(|name| name == color);
    if has("background") && base.background == Color::Reset {
        // Its other colors are the terminal's own, whose values nobody knows here to blend.
        theme.background = base.background;
        wrong.push(format!(
            "`colors.background` needs `extends` to name a theme with a background of its own, not {}",
            base.name
        ));
    }
    derive(&mut theme, &has);
    blocks.tool_running = blocks.tool_running.or(blocks.tool);
    blocks.tool_error = blocks.tool_error.or(blocks.tool);
    Ok((UserTheme { theme, blocks }, wrong))
}

/// `name` for good, without another copy at each reload.
fn known_name(name: &str) -> &'static str {
    let loaded = loaded();
    let mut known = loaded.versions.iter().map(|version| version.theme.name);
    known
        .find(|known| *known == name)
        .unwrap_or_else(|| Box::leak(name.to_owned().into_boxed_str()))
}

fn set_color(theme: &mut Theme, name: &str, color: Color) -> bool {
    let field = match name {
        "background" => &mut theme.background,
        "foreground" => &mut theme.foreground,
        "primary" => &mut theme.primary,
        "accent" => &mut theme.accent,
        "secondary" => &mut theme.secondary,
        "warning" => &mut theme.warning,
        "error" => &mut theme.error,
        "success" => &mut theme.success,
        "surface" => &mut theme.surface,
        "border" => &mut theme.popup_border,
        "selection" => &mut theme.selection_bg,
        "scrollbar" => &mut theme.scrollbar,
        _ => return false,
    };
    *field = color;
    true
}

fn set_block(blocks: &mut Blocks, name: &str, color: Color) -> bool {
    let field = match name {
        "user" => &mut blocks.user,
        "user_text" => &mut blocks.user_text,
        "assistant" => &mut blocks.assistant,
        "thinking" => &mut blocks.thinking,
        "thinking_text" => &mut blocks.thinking_text,
        "tool" => &mut blocks.tool,
        "tool_running" => &mut blocks.tool_running,
        "tool_error" => &mut blocks.tool_error,
        _ => return false,
    };
    *field = Some(color);
    true
}

/// The colors of a theme that follow from the ones the file has, so that a changed background or
/// primary does not leave borders and cursors in the colors of the base theme.
fn derive(theme: &mut Theme, has: &dyn Fn(&str) -> bool) {
    if let Some([red, green, blue]) = channels(theme.background).filter(|_| has("background")) {
        let luma = 0.299 * f32::from(red) + 0.587 * f32::from(green) + 0.114 * f32::from(blue);
        theme.dark = luma < 128.0;
    }
    let ansi = theme.background == Color::Reset;
    let contrast = match theme.dark {
        true => Color::Rgb(0xFF, 0xFF, 0xFF),
        false => Color::Rgb(0, 0, 0),
    };
    let tint = |color| {
        if ansi {
            color
        } else {
            blend(contrast, color, 0.66)
        }
    };
    if has("success") {
        theme.text_success = tint(theme.success);
    }
    if has("error") {
        theme.text_error = tint(theme.error);
    }
    if has("primary") {
        theme.block_cursor_bg = theme.primary;
    }
    if has("selection") {
        theme.input_selection_bg = theme.selection_bg;
    }
    if ansi || !["background", "foreground", "primary"].into_iter().any(has) {
        return;
    }
    let (background, foreground) = (theme.background, theme.foreground);
    let own = |name: &str, given: Color, derived: Color| if has(name) { given } else { derived };
    theme.surface = own("surface", theme.surface, blend(background, contrast, 0.07));
    theme.popup_border = own(
        "border",
        theme.popup_border,
        blend(background, foreground, 0.6),
    );
    theme.scrollbar = own(
        "scrollbar",
        theme.scrollbar,
        blend(background, foreground, 0.4),
    );
    let selection = blend(background, theme.primary, 0.45);
    theme.selection_bg = own("selection", theme.selection_bg, selection);
    theme.input_selection_bg = theme.selection_bg;
    theme.block_cursor_fg = background;
    theme.input_cursor_bg = foreground;
    theme.panel_lighten_1 = blend(background, contrast, 0.2);
}
