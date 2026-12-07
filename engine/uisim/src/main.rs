//! The demo's screen on the host, for previewing: the `ui` crate's Screen driven through a script of spoken lines,
//! frames (320x240 RGB565, 30 fps) to stdout for ffmpeg, the mixed audio (s16 mono, 24 kHz) to a file.
//! glados-tts tools/k210/ui_preview.py writes the script (the host student's audio and durations, the device G2P's
//! tokens and display text) and runs this.
//!
//!     uisim SCRIPT AUDIO.raw | ffmpeg -f rawvideo -pix_fmt rgb565le -s 320x240 -r 30 -i - ...
//!
//! SCRIPT lines (tab-separated): "B text" boot-log line, "T title", "P" paragraph break,
//! "L preset pcm_path display_text tokens(,) durations(,)".
use std::io::Write;
use ui::{reveal, Mode, Screen, H, W};

const FPS: u32 = 30;
const SR: u32 = 24000;

struct Line {
    preset: String,
    pcm: Vec<i16>,
    text: Vec<u8>,
    tok: Vec<u16>,
    dur: Vec<u32>,
    para: bool,
}

fn main() {
    let a: Vec<String> = std::env::args().collect();
    let script = std::fs::read_to_string(&a[1]).expect("script");
    let (mut boot, mut lines, mut title, mut para) = (vec![], vec![], String::new(), false);
    for l in script.lines() {
        let f: Vec<&str> = l.split('\t').collect();
        match f[0] {
            "B" => boot.push(f[1].to_string()),
            "T" => title = f[1].to_string(),
            "P" => para = true,
            "L" => {
                let pcm = std::fs::read(f[2]).expect("pcm").chunks(2).map(|b| i16::from_le_bytes([b[0], b[1]])).collect();
                let nums = |s: &str| s.split(',').filter(|x| !x.is_empty()).map(|x| x.parse().unwrap()).collect::<Vec<u32>>();
                lines.push(Line { preset: f[1].into(), pcm, text: f[3].as_bytes().to_vec(), tok: nums(f[4]).iter().map(|&x| x as u16).collect(),
                                  dur: nums(f[5]), para });
                para = false;
            }
            _ => {}
        }
    }
    // the timeline: (ms) boot log, the big logo, then the lines back to back
    let mut sc = Screen::new();
    let mut audio: Vec<i16> = vec![];
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    let mut frame = vec![0u16; W * H];
    let mut fno = 0u32;
    let mut emit = |sc: &Screen, until_ms: u32, fno: &mut u32| {
        while *fno * 1000 / FPS < until_ms {
            sc.render(0, H, &mut frame);
            let bytes: Vec<u8> = frame.iter().flat_map(|p| p.to_le_bytes()).collect();
            out.write_all(&bytes).unwrap();
            *fno += 1;
        }
    };
    let mut t = 400;
    emit(&sc, t, &mut fno);
    for (k, b) in boot.iter().enumerate() {
        sc.log(b.as_bytes());
        t += 90 + (k as u32 * 37) % 120;
        emit(&sc, t, &mut fno);
    }
    t += 600;
    emit(&sc, t, &mut fno);
    sc.mode = Mode::Logo;
    for r in 1..=20 {
        sc.logo_rows = r;
        t += 70;
        emit(&sc, t, &mut fno);
    }
    t += 1500;
    emit(&sc, t, &mut fno);
    sc.mode = Mode::Main;
    sc.set_status(0, b"APERTURE SCIENCE");
    sc.set_status(1, b"K210 TTS, 390 MHz");
    sc.set_status(3, title.as_bytes());
    audio.resize((t * SR / 1000) as usize, 0);
    let mut times = vec![0u32; 4096];
    for (n, l) in lines.iter().enumerate() {
        // idle: cursor blinking before the line
        let start = t + 350;
        while fno * 1000 / FPS < start {
            sc.cursor = (fno * 1000 / FPS / 500) % 2 == 0;
            emit(&sc, (fno + 1) * 1000 / FPS, &mut fno);
        }
        t = start;
        sc.set_status(5, format!("voice: {}", l.preset).as_bytes());
        sc.set_status(6, format!("line {}", n + 1).as_bytes());
        if l.para {
            sc.paragraph();
        } else {
            sc.sentence_gap();
        }
        reveal::schedule(&l.text, &l.tok, &l.dur, &mut times);
        let len_ms = l.pcm.len() as u32 * 1000 / SR;
        audio.resize((t * SR / 1000) as usize, 0);
        audio.extend_from_slice(&l.pcm);
        let mut shown = 0;
        sc.cursor = true;
        while fno * 1000 / FPS < t + len_ms {
            let now = fno * 1000 / FPS - t;
            while shown < l.text.len() && times[shown] <= now {
                sc.type_char(&l.text, shown);
                shown += 1;
            }
            emit(&sc, (fno + 1) * 1000 / FPS, &mut fno);
        }
        while shown < l.text.len() {
            sc.type_char(&l.text, shown);
            shown += 1;
        }
        t += len_ms;
    }
    let end = t + 2500;
    while fno * 1000 / FPS < end {
        sc.cursor = (fno * 1000 / FPS / 500) % 2 == 0;
        emit(&sc, (fno + 1) * 1000 / FPS, &mut fno);
    }
    audio.resize((end * SR / 1000) as usize, 0);
    std::fs::write(&a[2], audio.iter().flat_map(|s| s.to_le_bytes()).collect::<Vec<u8>>()).unwrap();
}
