// WEBTTS_VOICE=path/to/voice.bin compiles the voice into the module (cfg webtts_voice)
fn main() {
    println!("cargo:rustc-check-cfg=cfg(webtts_voice)");
    println!("cargo:rerun-if-env-changed=WEBTTS_VOICE");
    if let Ok(p) = std::env::var("WEBTTS_VOICE") {
        println!("cargo:rerun-if-changed={p}");
        println!("cargo:rustc-cfg=webtts_voice");
    }
}
