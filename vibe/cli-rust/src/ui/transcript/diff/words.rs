//! Which words of a changed line changed, to mark them.

use std::ops::Range;

use super::super::difflib::{get_opcodes, Tag};

/// Lines with less of the shorter one in common are two lines and not one that changed: marks all
/// over them would say nothing.
const MIN_COMMON: f32 = 0.4;
/// Pairs of lines compared at most in one change. A larger one is a rewrite.
const MAX_PAIRS: usize = 1_000;

/// The changed byte ranges of each of a hunk's `rows`, which are `(prefix, text)`.
pub(super) fn changed(rows: &[(char, String)]) -> Vec<Vec<Range<usize>>> {
    let mut marks = vec![Vec::new(); rows.len()];
    let run = |from: usize, prefix: char| {
        let same = rows[from..].iter().take_while(|row| row.0 == prefix);
        from..from + same.count()
    };
    let mut at = 0;
    while at < rows.len() {
        let removed = run(at, '-');
        let added = run(removed.end, '+');
        at = added.end.max(at + 1);
        if removed.len() * added.len() > MAX_PAIRS {
            continue;
        }
        // Both keep their order: a line pairs with the most similar one after the last pair.
        let mut from = added.start;
        for old in removed {
            let mut best: Option<(usize, Compared)> = None;
            for new in from..added.end {
                let Some(compared) = compare(&rows[old].1, &rows[new].1) else {
                    continue;
                };
                if best
                    .as_ref()
                    .is_none_or(|(_, best)| compared.alike > best.alike)
                {
                    best = Some((new, compared));
                }
            }
            if let Some((new, compared)) = best {
                (marks[old], marks[new]) = (compared.in_old, compared.in_new);
                from = new + 1;
            }
        }
    }
    marks
}

type Ranges = Vec<Range<usize>>;

/// The parts of two versions of a line that differ.
struct Compared {
    in_old: Ranges,
    in_new: Ranges,
    /// How much of the longer one they share.
    alike: f32,
}

/// `None` when the lines are not versions of one.
fn compare(old: &str, new: &str) -> Option<Compared> {
    let (a, b) = (tokens(old), tokens(new));
    let (mut in_old, mut in_new) = (Ranges::new(), Ranges::new());
    let mut common = 0;
    for code in get_opcodes(&a, &b) {
        let (start, end) = (offset(&a, code.i1), offset(&a, code.i2));
        if code.tag == Tag::Equal {
            common += old[start..end].trim().len();
            continue;
        }
        push(&mut in_old, old, start..end);
        push(&mut in_new, new, offset(&b, code.j1)..offset(&b, code.j2));
    }
    let (one, other) = (old.trim().len(), new.trim().len());
    (common > 0 && common as f32 >= MIN_COMMON * one.min(other) as f32).then(|| Compared {
        in_old,
        in_new,
        alike: common as f32 / one.max(other) as f32,
    })
}

/// Add `range`, joined to the last one when only spaces of `line` are between them. Without the
/// indentation: the eye sees that it moved.
fn push(ranges: &mut Ranges, line: &str, range: Range<usize>) {
    let indentation = line.len() - line.trim_start().len();
    let range = range.start.max(indentation)..range.end;
    match ranges.last_mut() {
        _ if range.is_empty() => {}
        Some(last) if line[last.end..range.start].trim().is_empty() => last.end = range.end,
        _ => ranges.push(range),
    }
}

fn offset(tokens: &[&str], index: usize) -> usize {
    tokens[..index].iter().map(|token| token.len()).sum()
}

/// Words, runs of spaces, and every other character by itself.
fn tokens(line: &str) -> Vec<&str> {
    let class = |c: char| match c {
        _ if c.is_alphanumeric() => 1,
        _ if c.is_whitespace() => 2,
        _ => 0,
    };
    let mut tokens = Vec::new();
    let mut start = 0;
    let mut previous = None;
    for (at, c) in line.char_indices() {
        let class = class(c);
        if previous.is_some_and(|previous| previous != class || class == 0) {
            tokens.push(&line[start..at]);
            start = at;
        }
        previous = Some(class);
    }
    if start < line.len() {
        tokens.push(&line[start..]);
    }
    tokens
}

#[cfg(test)]
mod tests {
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
}
