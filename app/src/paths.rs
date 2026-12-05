//! Where the app looks for the engine, the tablet apk and the repository root.

use std::path::{Path, PathBuf};

fn exe_dir() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    if exe.is_symlink() {
        let target = std::fs::canonicalize(&exe).unwrap_or(exe);
        return target.parent().map(Path::to_path_buf);
    }
    exe.parent().map(Path::to_path_buf)
}

fn executable(at: PathBuf) -> Option<PathBuf> {
    at.is_file().then_some(at)
}

/// The folder holding `engine/Package.swift`, walking up from the executable.
pub fn repo_root() -> Option<PathBuf> {
    let mut at = exe_dir()?;
    loop {
        if at.join("engine").join("Package.swift").is_file() {
            return Some(at);
        }
        at = at.parent()?.to_path_buf();
    }
}

/// `$SIDETAB_ENGINE`, the app bundle's `MacOS` folder, then the repository's release build.
pub fn engine() -> Option<PathBuf> {
    if let Ok(raw) = std::env::var("SIDETAB_ENGINE")
        && let Some(found) = executable(PathBuf::from(raw))
    {
        return Some(found);
    }
    if let Some(dir) = exe_dir()
        && let Some(found) = executable(dir.join("sidetab-engine"))
    {
        return Some(found);
    }
    executable(repo_root()?.join("engine").join(".build").join("release").join("sidetab-engine"))
}

/// The bundled tablet apk: `Resources` inside the app bundle, then `dist/` in the repository.
pub fn apk() -> Option<PathBuf> {
    if let Some(dir) = exe_dir()
        && let Some(found) = executable(dir.join("..").join("Resources").join("sidetab.apk"))
    {
        return Some(found);
    }
    executable(repo_root()?.join("dist").join("sidetab.apk"))
}
