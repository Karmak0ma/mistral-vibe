//! Which characters of a changed line get the stronger tint.

use ratatui::text::Span;

use super::mark;
use crate::ui::transcript::diff::{expand, words};

/// The marked texts of a removed line and the one in its place.
fn marked(old: &str, new: &str) -> [Vec<String>; 2] {
    let rows = [('-', old.to_owned()), ('+', new.to_owned())];
    let marks = words::changed(&rows);
    [0, 1].map(|index| {
        let (prefix, code) = &rows[index];
        let plain = vec![Span::raw(expand(code))];
        let spans = mark(plain, code, &marks[index], *prefix);
        let text: String = spans.iter().map(|span| span.content.as_ref()).collect();
        assert_eq!(text, expand(code), "no character is lost");
        let strong = spans.iter().filter(|span| span.style != Default::default());
        strong.map(|span| span.content.to_string()).collect()
    })
}

#[test]
fn tabs_and_wide_characters_do_not_shift_a_mark() {
    let marks = marked("\tlet 名前 = old;", "\tlet 名前 = new;");
    assert_eq!(marks, [["old"], ["new"]]);
}

/// A joiner alone has no cell: a mark there took the next character and shifted all after it.
#[test]
fn a_change_without_a_cell_takes_no_other_character() {
    let marks = marked("call(a, b, one)", "call(\u{200b}a, b, two)");
    assert_eq!(marks, [["one"], ["two"]]);
}

#[test]
fn a_changed_accent_marks_its_whole_letter() {
    let [_, new] = marked("say(cafe + milk, one)", "say(cafe\u{301} + milk, two)");
    assert_eq!(new, ["e\u{301}", "two"]);
}
