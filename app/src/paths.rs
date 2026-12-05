//! Where the app looks for the engine, its data directory, the tablet apk and the repository root.

use std::path::{Path, PathBuf};

/// The host OS a path rule applies to, so both rule sets can be checked from either platform.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Os {
    Mac,
    Windows,
}

pub const THIS_OS: Os = if cfg!(target_os = "windows") { Os::Windows } else { Os::Mac };

impl Os {
    pub fn is_windows(self) -> bool {
        self == Os::Windows
    }

    fn engine_name(self) -> &'static str {
        match self {
            Os::Mac => "sidetab-engine",
            Os::Windows => "sidetab-engine.exe",
        }
    }

    /// The heading over the computer's own name.
    pub fn computer_label(self) -> &'static str {
        match self {
            Os::Mac => "This Mac's name",
            Os::Windows => "This PC's name",
        }
    }
}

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

fn first_file(candidates: &[PathBuf]) -> Option<PathBuf> {
    candidates.iter().find(|at| at.is_file()).cloned()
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

/// The folder the engine keeps `identity.key` and `trusted.json` in, and where the app's own
/// settings live: `~/Library/Application Support/Sidetab` on macOS, `%APPDATA%\Sidetab` on
/// Windows.
pub fn data_dir_for(os: Os, home: Option<&Path>, appdata: Option<&Path>) -> Option<PathBuf> {
    match os {
        Os::Mac => home.map(|home| home.join("Library").join("Application Support").join("Sidetab")),
        Os::Windows => appdata.map(|appdata| appdata.join("Sidetab")),
    }
}

pub fn data_dir() -> Option<PathBuf> {
    let home = dirs::home_dir();
    let appdata = std::env::var_os("APPDATA").map(PathBuf::from);
    data_dir_for(THIS_OS, home.as_deref(), appdata.as_deref())
}

/// `$SIDETAB_ENGINE`, the folder holding the app, then the repository's release build.
pub fn engine_candidates(
    os: Os,
    env: Option<PathBuf>,
    beside_exe: Option<&Path>,
    repo: Option<&Path>,
) -> Vec<PathBuf> {
    let name = os.engine_name();
    let mut candidates: Vec<PathBuf> = env.into_iter().collect();
    if let Some(dir) = beside_exe {
        candidates.push(dir.join(name));
    }
    if let Some(repo) = repo {
        candidates.push(match os {
            Os::Mac => repo.join("engine").join(".build").join("release").join(name),
            Os::Windows => repo.join("windows").join("target").join("release").join(name),
        });
    }
    candidates
}

pub fn engine() -> Option<PathBuf> {
    let env = std::env::var_os("SIDETAB_ENGINE").map(PathBuf::from);
    let beside_exe = exe_dir();
    let repo = repo_root();
    first_file(&engine_candidates(THIS_OS, env, beside_exe.as_deref(), repo.as_deref()))
}

/// The bundled tablet apk: beside the executable (the Windows zip), `Resources` inside the app
/// bundle, then `dist/` in the repository.
pub fn apk() -> Option<PathBuf> {
    if let Some(dir) = exe_dir() {
        if let Some(found) = executable(dir.join("sidetab.apk")) {
            return Some(found);
        }
        if let Some(found) = executable(dir.join("..").join("Resources").join("sidetab.apk")) {
            return Some(found);
        }
    }
    executable(repo_root()?.join("dist").join("sidetab.apk"))
}

/// Where adb is looked for on a Windows PC. `$ADB`, the two SDK variables and the standard SDK
/// folder come first; the rest are PATH entries.
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_data_directory_follows_each_platform() {
        let home = Path::new("/Users/ada");
        let appdata = Path::new(r"C:\Users\ada\AppData\Roaming");
        assert_eq!(
            data_dir_for(Os::Mac, Some(home), Some(appdata)),
            Some(PathBuf::from("/Users/ada/Library/Application Support/Sidetab"))
        );
        assert_eq!(
            data_dir_for(Os::Windows, Some(home), Some(appdata)),
            Some(PathBuf::from(r"C:\Users\ada\AppData\Roaming").join("Sidetab")),
            "Windows keeps it under %APPDATA%"
        );
        assert_eq!(data_dir_for(Os::Windows, Some(home), None), None, "no %APPDATA%, no guess");
    }

    #[test]
    fn the_engine_is_looked_for_in_the_platform_folders() {
        let repo = Path::new("/repo");
        let dir = Path::new(r"C:\Apps\Sidetab");
        let mac = engine_candidates(Os::Mac, None, Some(dir), Some(repo));
        assert_eq!(
            mac,
            vec![
                dir.join("sidetab-engine"),
                repo.join("engine").join(".build").join("release").join("sidetab-engine"),
            ]
        );
        let windows = engine_candidates(Os::Windows, None, Some(dir), Some(repo));
        assert_eq!(
            windows,
            vec![
                dir.join("sidetab-engine.exe"),
                repo.join("windows").join("target").join("release").join("sidetab-engine.exe"),
            ]
        );
        let env = engine_candidates(Os::Windows, Some(PathBuf::from(r"C:\custom\engine.exe")), Some(dir), None);
        assert_eq!(env[0], PathBuf::from(r"C:\custom\engine.exe"), "$SIDETAB_ENGINE wins");
    }
}
