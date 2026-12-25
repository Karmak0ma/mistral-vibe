//! Which words of a changed line are marked, and that long lines stay cheap.

use super::*;

fn marked(rows: &[(char, &str)]) -> Vec<Vec<String>> {
    let rows: Vec<_> = rows
        .iter()
        .map(|(p, text)| (*p, text.to_string()))
        .collect();
    let marks = changed(&rows);
    let texts = |(row, ranges): (&(char, String), Vec<Range<usize>>)| {
        ranges.into_iter().map(|r| row.1[r].to_owned()).collect()
    };
    rows.iter().zip(marks).map(texts).collect()
}

#[test]
fn only_the_words_that_changed_are_marked() {
    let rows = [
        ('-', "let total = sum(a);"),
        ('+', "let total = sum(b, c);"),
    ];
    assert_eq!(marked(&rows), [vec!["a"], vec!["b, c"]]);
}

#[test]
fn a_line_finds_its_new_version_behind_an_added_one() {
    let rows = [
        ('-', "return load(path)"),
        ('+', "# é: checked"),
        ('+', "return load(path, 1)"),
    ];
    let none = Vec::<String>::new();
    assert_eq!(marked(&rows), [none.clone(), none, vec![", 1".into()]]);
}

#[test]
fn a_line_pairs_with_the_most_similar_one_and_its_indentation_has_no_mark() {
    let rows = [
        ('-', "    return load(open(path))"),
        ('+', "    with open(path) as file:"),
        ('+', "        return load(file)"),
    ];
    let marks = [vec!["open(path", ")"], vec![], vec!["file"]];
    assert_eq!(marked(&rows), marks);
    let rows = [('-', "step_4 = 4"), ('+', "step_four = 4 + offset")];
    assert_eq!(marked(&rows), [vec!["4"], vec!["four", " + offset"]]);
}

#[test]
fn two_different_lines_have_no_marks() {
    let rows = [('-', "import json"), ('+', "def main(): pass")];
    assert!(marked(&rows).iter().all(Vec::is_empty));
}

/// Past the limit only the ends are compared: one change is all that lies between them.
#[test]
fn a_very_long_line_marks_from_its_first_change_to_its_last() {
    let words: Vec<String> = (0..2_000).map(|index| format!("w{index}")).collect();
    let old = words.join(" ");
    let new = old.replace("w7 ", "x7 ").replace("w9 ", "x9 ");
    assert_eq!(
        marked(&[('-', &old), ('+', &new)]),
        [["w7 w8 w9"], ["x7 w8 x9"]]
    );
}

/// 31 long lines by as many held the event thread: all of them together count towards the limit.
#[test]
fn many_long_lines_together_reach_the_limit() {
    let line = |row: usize, two: [&str; 2]| {
        let words = |from: usize| (from..from + 25).map(move |word| format!("r{row}w{word}, "));
        let [first, last]: [String; 2] = [words(0).collect(), words(25).collect()];
        format!("{first}{} middle {} {last}", two[0], two[1])
    };
    let side = |prefix, two| (0..31).map(move |row| (prefix, line(row, two)));
    let rows: Vec<_> = side('-', ["a", "b"]).chain(side('+', ["c", "d"])).collect();
    let rows: Vec<_> = rows.iter().map(|(p, text)| (*p, text.as_str())).collect();
    let marks = marked(&rows);
    assert!(marks[..31].iter().all(|marks| marks == &["a middle b"]));
    assert!(marks[31..].iter().all(|marks| marks == &["c middle d"]));
    // Two of the same lines alone are compared word by word.
    assert_eq!(marked(&[rows[0], rows[31]]), [["a", "b"], ["c", "d"]]);
}
