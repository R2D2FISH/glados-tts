// GLADOS_VOICE=path/to/voice.bin compiles the voice (a WTB1 bundle, as webtts's) into the binary (cfg glados_voice)
fn main() {
    println!("cargo:rustc-check-cfg=cfg(glados_voice)");
    println!("cargo:rerun-if-env-changed=GLADOS_VOICE");
    if let Ok(p) = std::env::var("GLADOS_VOICE") {
        println!("cargo:rerun-if-changed={p}");
        println!("cargo:rustc-cfg=glados_voice");
    }
}
