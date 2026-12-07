//! The voice: a WTB1 bundle (webtts's card files), compiled in, a file, or a directory.
use std::collections::HashMap;

/// (name, F0Net cluster): the board's five voices
pub const PRESETS: [(&str, usize); 5] = [("sarcasm", 0), ("deadpan", 1), ("announcer", 2), ("taunt", 4), ("rant", 5)];

#[cfg(glados_voice)]
static EMBED: &[u8] = include_bytes!(env!("GLADOS_VOICE"));
#[cfg(not(glados_voice))]
static EMBED: &[u8] = &[];

pub type Files = HashMap<String, &'static [u8]>;

fn u32_at(b: &[u8], o: usize) -> usize {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap()) as usize
}

/// A 'WTB1' bundle (webtts's): count, then per file name length, name, size, bytes.
pub fn unbundle(b: &'static [u8]) -> Result<Files, String> {
    if b.len() < 8 || &b[..4] != b"WTB1" {
        return Err("not a WTB1 voice bundle".into());
    }
    let mut files = Files::new();
    let mut o = 8;
    for _ in 0..u32_at(b, 4) {
        let nl = u32_at(b, o);
        let name = String::from_utf8_lossy(&b[o + 4..o + 4 + nl]).into_owned();
        o += 4 + nl;
        let sz = u32_at(b, o);
        files.insert(name, webtts::leak(&b[o + 4..o + 4 + sz])); // aligned copies: the parsers cast into them
        o = (o + 4 + sz).div_ceil(8) * 8;
    }
    Ok(files)
}

pub fn load_voice(path: Option<&str>) -> Result<Files, String> {
    let path = match path {
        Some(p) => std::path::PathBuf::from(p),
        None if !EMBED.is_empty() => return unbundle(EMBED),
        None => {
            let beside = std::env::current_exe().map_err(|e| e.to_string())?.with_file_name("voice.bin");
            if beside.exists() { beside } else { std::path::PathBuf::from("voice.bin") }
        }
    };
    let files = if path.is_dir() {
        let mut f = Files::new();
        for e in std::fs::read_dir(&path).map_err(|e| format!("{}: {e}", path.display()))? {
            let e = e.map_err(|e| e.to_string())?;
            if e.file_type().map_err(|e| e.to_string())?.is_file() {
                let b = std::fs::read(e.path()).map_err(|e| e.to_string())?;
                f.insert(e.file_name().to_string_lossy().into_owned(), webtts::leak(&b));
            }
        }
        f
    } else {
        let b = std::fs::read(&path).map_err(|e| format!("{}: {e}", path.display()))?;
        unbundle(Box::leak(b.into_boxed_slice()))?
    };
    for need in ["G2P.BIN", "WDEC.BIN", "HEAD8.BIN", "PHONW.BIN", "TUNEG.BIN", "DECQ.BIN"] {
        if !files.contains_key(need) {
            return Err(format!("{}: no {need} (a native voice: tts_export + web_export)", path.display()));
        }
    }
    Ok(files)
}

