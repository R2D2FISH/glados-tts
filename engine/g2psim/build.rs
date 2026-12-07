fn main() {
    let dir = std::env::var("CARGO_MANIFEST_DIR").unwrap();
    println!("cargo:rustc-link-search={dir}");
    println!("cargo:rerun-if-changed=memory.x");
    println!("cargo:rerun-if-env-changed=G2PSIM_DIR");
    if let Ok(d) = std::env::var("G2PSIM_DIR") {
        println!("cargo:rerun-if-changed={d}/G2P.BIN");
        println!("cargo:rerun-if-changed={d}/TEXT.TXT");
    }
}
