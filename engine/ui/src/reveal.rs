//! When each character of a line's display text appears: in step with the speech, aligned at the pauses. Tokens are
//! StyleTTS2 ids with durations in teacher hops (25 ms); pause tokens (; : , . ! ? em dash, ellipsis) split the line
//! into spoken chunks, and when the display text has as many pause marks, chunk k's characters spread over spoken
//! chunk k (the mark itself shows as its pause starts); otherwise over the whole line.
pub const HOP_MS: u32 = 25;

fn pause_tok(t: u16) -> bool {
    matches!(t, 1..=6 | 9 | 10)
}

/// a pause mark in the display text at i: ; : ! ? always, , and . only before a space, a quote or the end, "--"
fn pause_char(s: &[u8], i: usize) -> bool {
    let next = s.get(i + 1).copied().unwrap_or(b' ');
    match s[i] {
        b';' | b':' | b'!' | b'?' => true,
        b',' | b'.' => matches!(next, b' ' | b'"' | b'\'' | b')') && !(s[i] == b'.' && next == b'.'),
        // an em dash: shown as "--" (or a spaced '-')
        b'-' => (next == b' ' && i > 0 && s[i - 1] == b' ') || (next == b'-' && (i == 0 || s[i - 1] != b'-')),
        _ => false,
    }
}

/// times[i] (ms from the line's start) for each byte of `text`; returns the line's spoken length in ms
pub fn schedule(text: &[u8], tok: &[u16], dur: &[u32], times: &mut [u32]) -> u32 {
    // spoken chunks: (start, end) ms, ending where a pause token starts
    let mut chunks = [(0u32, 0u32); 64];
    let (mut nc, mut t, mut start, mut open) = (0, 0u32, 0u32, false);
    for (k, &id) in tok.iter().enumerate() {
        let d = dur.get(k).copied().unwrap_or(0) * HOP_MS;
        if pause_tok(id) {
            if open && nc < chunks.len() {
                chunks[nc] = (start, t);
                nc += 1;
            }
            open = false;
        } else if id != 0 && id != 16 && !open {
            start = t;
            open = true;
        }
        t += d;
    }
    if open && nc < chunks.len() {
        chunks[nc] = (start, t);
        nc += 1;
    }
    let total = t;
    // the display text's chunks: (first byte, last byte inclusive of its mark)
    let mut marks = [0usize; 64];
    let mut nm = 0;
    for i in 0..text.len() {
        if pause_char(text, i) && nm < marks.len() {
            marks[nm] = i;
            nm += 1;
        }
    }
    let trailing = text.len() > 0 && nm > 0 && text[marks[nm - 1] + 1..].iter().all(|&c| !c.is_ascii_alphanumeric());
    let text_chunks = nm + !trailing as usize;
    let spread = |a: usize, b: usize, t0: u32, t1: u32, times: &mut [u32]| {
        let n = (b - a).max(1) as u32;
        for i in a..b {
            times[i] = t0 + (t1 - t0) * (i - a) as u32 / n;
        }
    };
    if nc == 0 {
        times[..text.len()].fill(0);
        return total;
    }
    if text_chunks == nc {
        let mut a = 0;
        for k in 0..nc {
            let b = if k < nm { marks[k] + 1 } else { text.len() };
            let (t0, t1) = chunks[k];
            spread(a, b, t0, t1, times);
            if k < nm {
                times[marks[k]] = t1;
            }
            a = b;
        }
        if a < text.len() {
            let e = chunks[nc - 1].1;
            times[a..].fill(e);
        }
    } else {
        spread(0, text.len(), chunks[0].0, chunks[nc - 1].1, times);
    }
    total
}
