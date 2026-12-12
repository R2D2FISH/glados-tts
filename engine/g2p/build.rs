use std::path::{Path, PathBuf};
use std::process::Command;

/// espeak-ng 1.52.0's text -> phoneme core (ESPEAK_SRC, default ../../third_party/espeak-ng) with c/'s freestanding libc and
/// frontend, compiled by clang for the firmware's target into libg2p.a: lp64f for the K210 target
/// (tools/riscv64gc-k210-none-elf.json), lp64d for the stock riscv64gc-unknown-none-elf.
fn g2p(dir: &Path) {
    let here = dir.join("c");
    let src = std::env::var("ESPEAK_SRC").map(PathBuf::from).unwrap_or_else(|_| dir.join("../../third_party/espeak-ng")).join("src");
    let out = PathBuf::from(std::env::var("OUT_DIR").unwrap());
    let list = std::fs::read_to_string(here.join("sources.sh")).unwrap();
    let names = |var: &str| -> Vec<String> {
        let l = list.lines().find(|l| l.starts_with(&format!("{var}="))).unwrap();
        l.split('"').nth(1).unwrap().split_whitespace().map(String::from).collect()
    };
    let mut files: Vec<PathBuf> = names("ESPEAK_CORE").iter().map(|f| src.join(format!("libespeak-ng/{f}.c"))).collect();
    files.extend(names("UCD").iter().map(|f| src.join(format!("ucd-tools/src/{f}.c"))));
    files.extend(["libc", "stubs", "g2p", "frontend", "re", "normalize", "split"].iter().map(|f| here.join(format!("{f}.c"))));
    let target = std::env::var("TARGET").unwrap();
    let abi = if target.contains("k210") { "-mabi=lp64f" } else { "-mabi=lp64d" };
    // webtts (the browser build): the same sources for wasm32, or for the host for its native check
    let flags: Vec<&str> = if target.starts_with("wasm32") {
        vec!["--target=wasm32-unknown-unknown", "-O2"]
    } else if target.starts_with("riscv64") {
        vec!["--target=riscv64-unknown-elf", "-march=rv64gc", abi, "-mcmodel=medany", "-Os", "-g"]
    } else {
        // a hosted target (webtts's native check, the Apple-silicon build): clang for that target, which may not be
        // the build machine's (Apple's clang takes the Rust triples too)
        let mut f = vec!["-O2", "-fPIC", Box::leak(format!("--target={target}").into_boxed_str()), "-include",
             Box::leak(here.join("hosted.h").to_string_lossy().into_owned().into_boxed_str())];
        // Apple: the same minimum macOS as the Rust code and the app (else clang takes the SDK's, and the linker warns)
        if target.ends_with("apple-darwin") {
            println!("cargo:rerun-if-env-changed=MACOSX_DEPLOYMENT_TARGET");
            let v = std::env::var("MACOSX_DEPLOYMENT_TARGET").unwrap_or_else(|_| "13.0".into());
            f.push(Box::leak(format!("-mmacosx-version-min={v}").into_boxed_str()));
        }
        f
    };
    let mut objs = vec![];
    for f in &files {
        let o = out.join(format!("{}.o", f.file_stem().unwrap().to_str().unwrap()));
        let ok = Command::new("clang")
            .args(&flags)
            .args(["-ffunction-sections", "-fdata-sections", "-ffreestanding", "-fno-builtin", "-fno-stack-protector",
                   "-nostdlibinc", "-w", "-c"])
            .arg("-I").arg(here.join("include")).arg("-I").arg(&here)
            .arg("-I").arg(src.join("libespeak-ng")).arg("-I").arg(src.join("include")).arg("-I").arg(src.join("ucd-tools/src/include"))
            .arg(f).arg("-o").arg(&o)
            .status().expect("clang").success();
        assert!(ok, "clang failed on {}", f.display());
        objs.push(o);
        println!("cargo:rerun-if-changed={}", f.display());
    }
    let lib = out.join("libg2p.a");
    let _ = std::fs::remove_file(&lib);
    // Xcode has no llvm-ar; its ar makes the same archive
    let ar = if Command::new("llvm-ar").arg("--version").output().is_ok() { "llvm-ar" } else { "ar" };
    assert!(Command::new(ar).arg("crs").arg(&lib).args(&objs).status().expect("ar").success());
    println!("cargo:rustc-link-search={}", out.display());
    println!("cargo:rustc-link-lib=static=g2p");
    println!("cargo:rerun-if-changed={}", here.join("include/libc.h").display());
    println!("cargo:rerun-if-changed={}", here.join("sources.sh").display());
}

fn main() {
    g2p(&PathBuf::from(std::env::var("CARGO_MANIFEST_DIR").unwrap()));
}
