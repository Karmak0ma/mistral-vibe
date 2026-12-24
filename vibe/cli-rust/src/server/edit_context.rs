//! An edit's changes as whole lines with the unchanged lines around them.
//!
//! The server sends the replaced passages, which can start and end inside a line, and the file
//! as it was before the edit.

use super::effect_output::FileEditEffectOccurrence;

/// Unchanged lines shown on each side of a change.
const CONTEXT_LINES: usize = 3;

/// One replaced passage as a byte range of the file, and the text in its place.
struct Change<'a> {
    start: usize,
    end: usize,
    new: &'a str,
}

/// `occurrences` with context from `previous`, changes near each other as one. `None` when a
/// passage is not where it should be.
pub(crate) fn with_context(
    previous: &str,
    occurrences: &[FileEditEffectOccurrence],
) -> Option<Vec<FileEditEffectOccurrence>> {
    let previous = previous.trim_start_matches('\u{feff}');
    let mut starts = vec![0];
    starts.extend(previous.match_indices('\n').map(|(at, _)| at + 1));
    // The end of a file that ends with a line break is no line.
    if starts.len() > 1 && starts.last() == Some(&previous.len()) {
        starts.pop();
    }
    let changes = locate(previous, &starts, occurrences)?;
    let line_of = |at: usize| starts.partition_point(|&start| start <= at) - 1;
    let mut groups: Vec<(usize, usize, Vec<Change>)> = Vec::new();
    for change in changes {
        let last = line_of(change.end.saturating_sub(1).max(change.start));
        let from = line_of(change.start).saturating_sub(CONTEXT_LINES);
        let to = (last + CONTEXT_LINES + 1).min(starts.len());
        match groups.last_mut() {
            Some((_, end, group)) if from <= *end => {
                *end = to.max(*end);
                group.push(change);
            }
            _ => groups.push((from, to, vec![change])),
        }
    }
    // Lines the groups above added, less those they removed.
    let mut shift = 0i64;
    let lines = |text: &str| text.matches('\n').count() as i64;
    let mut shown = Vec::new();
    for (from, to, group) in groups {
        let (mut at, end) = (starts[from], *starts.get(to).unwrap_or(&previous.len()));
        let old = &previous[at..end];
        let mut new = String::new();
        for change in group {
            new.push_str(&previous[at..change.start]);
            new.push_str(change.new);
            at = change.end;
        }
        new.push_str(previous.get(at..end)?);
        shown.push(FileEditEffectOccurrence {
            start_line: u32::try_from(from + 1).ok(),
            new_start_line: u32::try_from(from as i64 + 1 + shift).ok(),
            old_text: old.to_owned(),
            new_text: new.clone(),
        });
        shift += lines(&new) - lines(old);
    }
    Some(shown)
}

/// Where each passage is: on the line the server names, after the passage before it.
fn locate<'a>(
    previous: &str,
    starts: &[usize],
    occurrences: &'a [FileEditEffectOccurrence],
) -> Option<Vec<Change<'a>>> {
    let mut after = 0;
    occurrences
        .iter()
        .map(|item| {
            let line = (item.start_line? as usize).checked_sub(1)?;
            let from = (*starts.get(line)?).max(after);
            let start = from + previous.get(from..)?.find(&item.old_text)?;
            let next = starts.get(line + 1).copied().unwrap_or(usize::MAX);
            if item.old_text.is_empty() || start >= next {
                return None;
            }
            after = start + item.old_text.len();
            Some(Change {
                start,
                end: after,
                new: &item.new_text,
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn change(line: u32, old: &str, new: &str) -> FileEditEffectOccurrence {
        FileEditEffectOccurrence {
            start_line: Some(line),
            new_start_line: None,
            old_text: old.into(),
            new_text: new.into(),
        }
    }

    fn file(lines: std::ops::RangeInclusive<u32>) -> String {
        lines.map(|line| format!("line {line} end\n")).collect()
    }

    #[test]
    fn a_part_of_a_line_becomes_whole_lines_with_context() {
        let shown = with_context(&file(1..=20), &[change(10, "10", "ten")]).unwrap();
        assert_eq!(shown.len(), 1);
        assert_eq!(shown[0].start_line, Some(7));
        assert_eq!(shown[0].old_text, file(7..=13));
        assert_eq!(shown[0].new_text, file(7..=13).replace("10", "ten"));
    }

    #[test]
    fn changes_near_each_other_are_one_and_the_others_keep_their_new_line_numbers() {
        let near = [change(2, "2", "two\nmore"), change(5, "5", "five")];
        let far = change(18, "18", "x");
        let shown = with_context(&file(1..=20), &[near[0].clone(), near[1].clone(), far]).unwrap();
        assert_eq!(shown.len(), 2);
        assert!(shown[0].new_text.contains("two\nmore end\n"));
        assert!(shown[0].new_text.contains("line five end"));
        assert_eq!(
            (shown[1].start_line, shown[1].new_start_line),
            (Some(15), Some(16))
        );
        // The last line is there, and no line after the end of the file.
        assert!(shown[1].old_text.ends_with("line 20 end\n"));
    }

    #[test]
    fn a_passage_that_is_not_there_gives_nothing() {
        assert!(with_context(&file(1..=20), &[change(3, "4", "x")]).is_none());
        assert!(with_context("", &[change(1, "a", "b")]).is_none());
    }
}
