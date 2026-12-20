use crate::protocol::Project;
use serde::{Deserialize, Serialize};
use std::fs;
use std::io;
use std::os::windows::fs::MetadataExt;
use std::path::{Path, PathBuf};

#[derive(Clone, Serialize)]
pub struct Entry {
    pub key: PathBuf,
    pub name: String,
    #[serde(skip)]
    pub revision: Option<u64>,
}

#[derive(Clone, Serialize)]
pub struct Library {
    pub root: PathBuf,
    pub projects: Vec<Entry>,
    pub unreadable: usize,
}

impl Library {
    pub fn scan(root: &Path) -> Result<Self, String> {
        let root = dunce::canonicalize(root).map_err(|_| "项目目录不存在或无法访问。")?;
        let mut pending = vec![root.clone()];
        let mut library = Self {
            root,
            projects: Vec::new(),
            unreadable: 0,
        };
        while let Some(path) = pending.pop() {
            let directory = match fs::read_dir(&path) {
                Ok(directory) => directory,
                Err(_) if path == library.root => return Err("无法读取所选项目目录。".into()),
                Err(_) => {
                    library.unreadable += 1;
                    continue;
                }
            };
            for entry in directory {
                let Ok(entry) = entry else {
                    library.unreadable += 1;
                    continue;
                };
                let Ok(meta) = entry.metadata() else {
                    library.unreadable += 1;
                    continue;
                };
                // Windows junctions can point back to an ancestor or outside the chosen root.
                const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
                if meta.is_dir() {
                    if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT == 0 {
                        pending.push(entry.path());
                    }
                } else if entry.file_name().eq_ignore_ascii_case("project.yaml") {
                    let file = entry.path();
                    let Ok(resolved) = dunce::canonicalize(&file) else {
                        library.unreadable += 1;
                        continue;
                    };
                    if !resolved.starts_with(&library.root) || !resolved.is_file() {
                        continue;
                    }
                    let key = file
                        .strip_prefix(&library.root)
                        .expect("entry under root")
                        .to_owned();
                    // Keep malformed projects individually selectable for diagnostics.
                    let (name, revision) = match Project::selected(&resolved, Some(&library.root)) {
                        Ok(project) => (project.name, Some(project.revision)),
                        Err(_) => (
                            file.parent()
                                .and_then(Path::file_name)
                                .unwrap_or_default()
                                .to_string_lossy()
                                .into_owned(),
                            None,
                        ),
                    };
                    library.projects.push(Entry {
                        key,
                        name,
                        revision,
                    });
                }
            }
        }
        library.projects.sort_by(|a, b| a.key.cmp(&b.key));
        Ok(library)
    }

    pub fn contains(&self, key: &Path) -> bool {
        self.projects.iter().any(|entry| entry.key == key)
    }
}

#[derive(Serialize, Deserialize)]
pub struct Remembered {
    pub root: PathBuf,
    pub selected: Option<PathBuf>,
}

impl Remembered {
    pub fn read(path: &Path) -> io::Result<Option<Self>> {
        match fs::read(path) {
            Ok(bytes) => Ok(Some(serde_json::from_slice(&bytes)?)),
            Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(e) => Err(e),
        }
    }

    pub fn save(&self, path: &Path) -> io::Result<()> {
        fs::create_dir_all(path.parent().expect("settings parent"))?;
        // Each window is a separate process. Readers only see complete selections.
        let temp = path.with_extension(format!("{}.tmp", std::process::id()));
        fs::write(&temp, serde_json::to_vec(self)?)?;
        if let Err(error) = fs::rename(&temp, path) {
            let _ = fs::remove_file(temp);
            return Err(error);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn discovers_nested_projects_and_accepts_windows_utf8_without_rewriting_yaml() {
        let unique = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root =
            std::env::temp_dir().join(format!("localizer-library-{}-{unique}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let nested = root.join("组").join("游戏");
        fs::create_dir_all(&nested).unwrap();
        let config = nested.join("project.yaml");
        let text = "\u{feff}# Windows editor\r\nproject: {id: other-game, name: 第二个游戏}\r\n";
        fs::write(&config, text).unwrap();
        fs::write(root.join("project.yaml"), "project: {id: first}\n").unwrap();
        fs::write(nested.join("unrelated.yaml"), "ignored").unwrap();
        fs::create_dir(root.join("broken")).unwrap();
        fs::write(root.join("broken/project.yaml"), "project: [").unwrap();
        let library = Library::scan(&root).unwrap();
        assert_eq!(library.projects.len(), 3);
        let key = config.strip_prefix(&root).unwrap();
        assert!(library.contains(key));
        assert!(!library.contains(Path::new("../outside/project.yaml")));
        let project = Project::selected(&config, Some(&library.root)).unwrap();
        assert_eq!(
            (project.id.as_str(), project.name.as_str()),
            ("other-game", "第二个游戏")
        );
        assert_eq!(fs::read(&config).unwrap(), text.as_bytes());

        let path = root.join("settings/project-library.json");
        let mut saved = Remembered {
            root: library.root.clone(),
            selected: None,
        };
        saved.save(&path).unwrap();
        saved.selected = Some(key.into());
        saved.save(&path).unwrap();
        assert_eq!(
            Remembered::read(&path).unwrap().unwrap().selected,
            saved.selected
        );
        fs::remove_dir_all(root).unwrap();
    }
}
