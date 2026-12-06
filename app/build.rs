//! Windows: embeds the app icon and version info (windows/sidetab.rc) in sidetab.exe, so
//! Explorer, the Start menu shortcut and the taskbar show Sidetab's icon. Nothing elsewhere.

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    #[cfg(windows)]
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        println!("cargo:rerun-if-changed=windows/sidetab.rc");
        println!("cargo:rerun-if-changed=windows/sidetab.ico");
        embed_resource::compile("windows/sidetab.rc", embed_resource::NONE)
            .manifest_optional()
            .expect("compile windows/sidetab.rc (needs rc.exe from the Windows SDK)");
    }
}
