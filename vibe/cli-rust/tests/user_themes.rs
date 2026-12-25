//! The user's own themes: what a file sets, what follows from it, and what is wrong with it.
//! One test, for the themes are of the whole process.

use ratatui::style::Color;
use vibe_rs::theme_picker;
use vibe_rs::ui::theme::{self, user};

#[test]
fn a_theme_file_changes_a_built_in_theme() {
    let home = tempfile::tempdir().expect("temp dir");
    let write = |name: &str, text: &str| {
        std::fs::write(home.path().join(format!("{name}.toml")), text).expect("write theme");
    };
    theme::prepare_active("dracula", "ansi-dark");
    assert_eq!(theme::blocks(), user::Blocks::default());

    write(
        "mine",
        "extends = \"dracula\"\n[colors]\nbackground = \"#f0f0f0\"\nforeground = \"#101010\"\n\
         [blocks]\nuser = \"#102030\"\ntool = \"#203040\"\ntool_error = \"#400000\"\n",
    );
    assert_eq!(user::load(home.path()), Vec::<String>::new());
    assert_eq!(theme_picker::options()[..2], ["auto", "mine"]);
    theme::set_active("mine");
    let first = theme::active_index();
    let active = theme::active();
    assert_eq!(active.background, Color::Rgb(0xF0, 0xF0, 0xF0));
    assert!(!active.dark, "a light background makes a light theme");
    assert_eq!(
        active.accent,
        theme::ALL[theme::resolve("dracula").unwrap()].accent
    );
    let blocks = theme::blocks();
    assert_eq!(blocks.user, Some(Color::Rgb(0x10, 0x20, 0x30)));
    assert_eq!(
        blocks.tool_running, blocks.tool,
        "a running call looks like a finished one"
    );
    assert_eq!(blocks.tool_error, Some(Color::Rgb(0x40, 0, 0)));
    assert_eq!(blocks.assistant, None);

    // The same file is the same theme; an edited one is another, or cached rows would stay.
    user::load(home.path());
    assert_eq!(theme::resolve("mine"), Some(first));
    write("mine", "[blocks]\nuser = \"#ffffff\"\n");
    user::load(home.path());
    assert_ne!(theme::resolve("mine"), Some(first));
    theme::set_active("mine");
    assert_eq!(
        theme::active().background,
        Color::Reset,
        "it extends `auto` now"
    );

    // One wrong setting costs only itself, and a file that is no theme costs no other.
    write(
        "mine",
        "[colors]\nbackground = \"#000000\"\nprimary = \"red\"\n[blocks]\nusr = \"#ffffff\"\ntool = \"#ffffff\"\n",
    );
    write("dracula", "");
    write("broken", "extends = ");
    write("lost", "extends = \"no-such-theme\"");
    let problems = user::load(home.path()).join("\n");
    for expected in [
        "Theme dracula did not load",
        "Theme broken did not load",
        "no-such-theme is none",
        "`colors.background` needs `extends`",
        "`colors.primary` must be a color",
        "`blocks.usr` is not a color",
    ] {
        assert!(problems.contains(expected), "{expected}: {problems}");
    }
    assert_eq!(user::names(), ["mine"]);
    theme::set_active("mine");
    assert_eq!(theme::blocks().tool, Some(Color::Rgb(0xFF, 0xFF, 0xFF)));
}
