//! Which words of a changed line changed, to mark them.

use std::ops::Range;

use super::super::difflib::{get_opcodes, Opcode, Tag};

/// Lines with less of the shorter one in common are two lines and not one that changed.
const MIN_COMMON: f32 = 0.4;
/// Pairs of lines compared at most in one change. A larger one is a rewrite.
const MAX_PAIRS: usize = 1_000;
/// Pairs of words compared at most in one change; past it only the two ends of its lines are.
const MAX_WORD_PAIRS: usize = 300_000;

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
        let line = |row: usize| Line::new(&rows[row].1);
        let old_lines: Vec<Line> = removed.clone().map(line).collect();
        let new_lines: Vec<Line> = added.clone().map(line).collect();
        let words = |lines: &[Line]| lines.iter().map(|line| line.tokens.len()).sum::<usize>();
        let whole = words(&old_lines).saturating_mul(words(&new_lines)) <= MAX_WORD_PAIRS;
        // Both keep their order: a line pairs with the most similar one after the last pair.
        let mut from = added.start;
        for (old, old_line) in removed.zip(&old_lines) {
            let mut best: Option<(usize, Compared)> = None;
            for new in from..added.end {
                let new_line = &new_lines[new - added.start];
                let Some(compared) = compare(old_line, new_line, whole) else {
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

/// A line and its words.
struct Line<'a> {
    text: &'a str,
    tokens: Vec<&'a str>,
}

impl<'a> Line<'a> {
    fn new(text: &'a str) -> Self {
        Self {
            text,
            tokens: tokens(text),
        }
    }
}

/// `None` when the lines are not versions of one. Not `whole`, one change is all between their ends.
fn compare(old: &Line, new: &Line, whole: bool) -> Option<Compared> {
    let (a, b) = (&old.tokens, &new.tokens);
    let codes = match whole {
        true => get_opcodes(a, b),
        false => ends(a, b).into(),
    };
    let (mut in_old, mut in_new) = (Ranges::new(), Ranges::new());
    let mut common = 0;
    // The codes cover both lines from start to end.
    let (mut old_end, mut new_end) = (0, 0);
    for code in codes {
        let (old_start, new_start) = (old_end, new_end);
        old_end += bytes(&a[code.i1..code.i2]);
        new_end += bytes(&b[code.j1..code.j2]);
        if code.tag == Tag::Equal {
            common += old.text[old_start..old_end].trim().len();
            continue;
        }
        push(&mut in_old, old.text, old_start..old_end);
        push(&mut in_new, new.text, new_start..new_end);
    }
    let (one, other) = (old.text.trim().len(), new.text.trim().len());
    (common > 0 && common as f32 >= MIN_COMMON * one.min(other) as f32).then(|| Compared {
        in_old,
        in_new,
        alike: common as f32 / one.max(other) as f32,
    })
}

/// What the two have in common at their start and at their end, and one change between.
fn ends(a: &[&str], b: &[&str]) -> [Opcode; 3] {
    let same = |(one, other): &(&&str, &&str)| one == other;
    let start = a.iter().zip(b).take_while(same).count();
    let (rest_a, rest_b) = (a[start..].iter().rev(), b[start..].iter().rev());
    let end = rest_a.zip(rest_b).take_while(same).count();
    let (i, j) = (a.len() - end, b.len() - end);
    let code = |tag, (i1, i2), (j1, j2)| Opcode {
        tag,
        i1,
        i2,
        j1,
        j2,
    };
    [
        code(Tag::Equal, (0, start), (0, start)),
        code(Tag::Replace, (start, i), (start, j)),
        code(Tag::Equal, (i, a.len()), (j, b.len())),
    ]
}

fn bytes(tokens: &[&str]) -> usize {
    tokens.iter().map(|token| token.len()).sum()
}

/// Add `range` without `line`'s indentation, joined to the last one when only spaces are between them.
fn push(ranges: &mut Ranges, line: &str, range: Range<usize>) {
    let indentation = line.len() - line.trim_start().len();
    let range = range.start.max(indentation)..range.end;
    match ranges.last_mut() {
        _ if range.is_empty() => {}
        Some(last) if line[last.end..range.start].trim().is_empty() => last.end = range.end,
        _ => ranges.push(range),
    }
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
mod tests;
