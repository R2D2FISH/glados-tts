//! The Wyoming wire format (rhasspy/wyoming event.py): one JSON header line {type, version, data_length?,
//! payload_length?}, then data_length bytes of JSON data, then payload_length bytes of payload. Readers also accept
//! the older inline "data" in the header (merged under the data segment, as upstream does).
use serde_json::{json, Map, Value};
use std::io::{self, BufRead, Read, Write};

pub const VERSION: &str = "1.8.0";
const MAX_HEADER: u64 = 1 << 20;
const MAX_SEGMENT: usize = 16 << 20;

pub struct Event {
    pub ty: String,
    pub data: Map<String, Value>,
    #[allow(dead_code)] // no event a TTS server receives carries one, but it must be read past
    pub payload: Vec<u8>,
}

fn bad(msg: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, msg.to_string())
}

/// The next event, or None at end of stream.
pub fn read_event<R: BufRead>(r: &mut R) -> io::Result<Option<Event>> {
    let mut line = Vec::new();
    loop {
        line.clear();
        let n = r.by_ref().take(MAX_HEADER).read_until(b'\n', &mut line)?;
        if n == 0 {
            return Ok(None);
        }
        if line.last() != Some(&b'\n') && n as u64 >= MAX_HEADER {
            return Err(bad("header line too long"));
        }
        if !line.iter().all(u8::is_ascii_whitespace) {
            break;
        }
    }
    let mut h: Map<String, Value> = match serde_json::from_slice(&line) {
        Ok(Value::Object(m)) => m,
        _ => return Err(bad("header is not a JSON object")),
    };
    let ty = h.get("type").and_then(Value::as_str).ok_or_else(|| bad("header has no type"))?.to_string();
    let mut data = match h.remove("data") {
        Some(Value::Object(m)) => m,
        _ => Map::new(),
    };
    let len = |k: &str| -> io::Result<usize> {
        let n = h.get(k).and_then(Value::as_u64).unwrap_or(0) as usize;
        if n > MAX_SEGMENT {
            return Err(bad("segment too long"));
        }
        Ok(n)
    };
    let (dl, pl) = (len("data_length")?, len("payload_length")?);
    if dl > 0 {
        let mut b = vec![0u8; dl];
        r.read_exact(&mut b)?;
        match serde_json::from_slice(&b) {
            Ok(Value::Object(m)) => data.extend(m),
            _ => return Err(bad("data is not a JSON object")),
        }
    }
    let mut payload = vec![0u8; pl];
    r.read_exact(&mut payload)?;
    Ok(Some(Event { ty, data, payload }))
}

/// One event as bytes (written with a single write_all by the caller).
pub fn encode(ty: &str, data: &Value, payload: &[u8]) -> Vec<u8> {
    let data_bytes = match data {
        Value::Object(m) if !m.is_empty() => serde_json::to_vec(data).unwrap(),
        _ => vec![],
    };
    let mut h = json!({ "type": ty, "version": VERSION });
    if !data_bytes.is_empty() {
        h["data_length"] = data_bytes.len().into();
    }
    if !payload.is_empty() {
        h["payload_length"] = payload.len().into();
    }
    let mut out = serde_json::to_vec(&h).unwrap();
    out.push(b'\n');
    out.extend_from_slice(&data_bytes);
    out.extend_from_slice(payload);
    out
}

pub fn write_event<W: Write>(w: &mut W, ty: &str, data: &Value, payload: &[u8]) -> io::Result<()> {
    w.write_all(&encode(ty, data, payload))
}
