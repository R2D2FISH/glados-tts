fn main() {
    let dir = std::env::var("CARGO_MANIFEST_DIR").unwrap();
    println!("cargo:rustc-link-search={dir}");
    println!("cargo:rerun-if-changed=memory.x");
    println!("cargo:rerun-if-env-changed=PITCHSIM_DIR");
    if let Ok(d) = std::env::var("PITCHSIM_DIR") {
        println!("cargo:rerun-if-changed={d}/PSIM.BIN");
        println!("cargo:rerun-if-changed={d}/TUNEW.BIN");
    }
}
