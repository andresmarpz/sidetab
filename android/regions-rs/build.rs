fn main() {
    // NDK 27 defaults to 4 KiB alignment, which prevents loading on 16 KiB devices.
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("android") {
        println!("cargo:rustc-cdylib-link-arg=-Wl,-z,max-page-size=16384");
    }
}
