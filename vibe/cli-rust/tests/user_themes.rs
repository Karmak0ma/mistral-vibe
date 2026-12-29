//! The user's own themes: what a file sets, what follows from it, and what is wrong with it.
//! One test, for the themes are of the whole process.

use ratatui::style::{Color, Modifier, Style};
use vibe_rs::theme_picker;
use vibe_rs::ui::highlight;
use vibe_rs::ui::theme::{self, own, user};

fn bold(style: Style) -> bool {
    style.add_modifier.contains(Modifier::BOLD)
}

#[test]
fn a_theme_file_changes_a_built_in_theme() {
    let home = tempfile::tempdir().expect("temp dir");
    let write = |name: &str, text: &str| {
        std::fs::write(home.path().join(format!("{name}.toml")), text).expect("write theme");
    };
    theme::prepare_active("dracula", "ansi-dark");
    assert_eq!(theme::blocks(), own::Blocks::default());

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

    // Text has the exact color of the file, and without one what follows from the palette.
    assert_eq!(theme::own().markdown, own::Markdown::default());
    write(
        "mine",
        "extends = \"dracula\"\n[colors]\nmuted = \"#010101\"\nprompt = \"#050505\"\nprompt_mark = false\n[markdown]\nheading = \"#020202\"\ncode_bold = false\nquote_italic = true\n\
         [syntax]\nkeyword = \"#030303\"\n[blocks]\ntool_title = \"#040404\"\nthinking_italic = true\n",
    );
    assert_eq!(user::load(home.path()), Vec::<String>::new());
    theme::set_active("mine");
    let gray = |value| Color::Rgb(value, value, value);
    assert_eq!(theme::muted(), gray(1));
    for level in 1..=4 {
        assert_eq!(theme::md_heading(level).fg, Some(gray(2)));
    }
    assert_eq!(theme::own().syntax.keyword, Some(gray(3)));
    assert_eq!(theme::effect_verb(), gray(4));
    assert!(theme::own().thinking_italic);
    assert_eq!(theme::prompt(), gray(5));
    assert_eq!(theme::prompt_mark(), "  ");
    assert!(!bold(theme::md_code_inline_style()));
    assert!(theme::md_quote().add_modifier.contains(Modifier::ITALIC));
    let code = highlight::block("a or b", "python").expect("highlighted");
    let word = code[0].iter().find(|span| span.content == "or");
    assert_eq!(word.and_then(|span| span.style.fg), Some(gray(3)));
    let link = theme::md_link();
    theme::set_active("dracula");
    assert_eq!(theme::prompt_mark(), "> ");
    assert_eq!(
        theme::md_link(),
        link,
        "a color left out is the built-in one"
    );
    assert_eq!(theme::own(), own::Own::default());
    assert_eq!(theme::prompt(), theme::ORANGE);
    assert!(bold(theme::md_code_inline_style()));
    assert_eq!(theme::md_quote(), theme::muted_style());

    // One wrong setting costs only itself, and a file that is no theme costs no other.
    write(
        "mine",
        "[colors]\nbackground = \"#000000\"\nprimary = \"red\"\n[blocks]\nusr = \"#ffffff\"\nthinking_italic = 1\ntool = \"#ffffff\"\n",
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
        "`blocks.thinking_italic` must be true or false",
    ] {
        assert!(problems.contains(expected), "{expected}: {problems}");
    }
    assert_eq!(user::names(), ["mine"]);
    theme::set_active("mine");
    assert_eq!(theme::blocks().tool, Some(Color::Rgb(0xFF, 0xFF, 0xFF)));
}
