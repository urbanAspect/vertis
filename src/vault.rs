use anyhow::{bail, Context, Result};
use chrono::Utc;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Component, Path, PathBuf};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NoteEntry {
    pub path: String,
    pub title: String,
    pub body: String,
    pub updated_at: String,
}

#[derive(Debug, Clone)]
pub struct Vault {
    root: PathBuf,
}

impl Vault {
    pub fn new(root: PathBuf) -> Result<Self> {
        fs::create_dir_all(root.join("projects"))?;
        fs::create_dir_all(root.join("knowledge"))?;
        fs::create_dir_all(root.join("system"))?;
        Ok(Self { root })
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    /// Resolve a relative vault path safely, rejecting any traversal outside `vault/`.
    pub fn resolve_safe(&self, rel_path: &str) -> Result<(String, PathBuf)> {
        let trimmed = rel_path.trim().trim_start_matches('/').trim_start_matches('\\');
        if trimmed.is_empty() {
            bail!("Note path cannot be empty");
        }
        let mut normalized_parts = Vec::new();
        for comp in Path::new(trimmed).components() {
            match comp {
                Component::Normal(os) => {
                    let s = os.to_string_lossy().to_string();
                    normalized_parts.push(s);
                }
                Component::CurDir => {}
                Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                    bail!("Invalid note path (path traversal rejected): {rel_path}");
                }
            }
        }
        if normalized_parts.is_empty() {
            bail!("Invalid note path: {rel_path}");
        }
        let mut rel = normalized_parts.join("/");
        if !rel.ends_with(".md") {
            rel.push_str(".md");
        }
        let full = self.root.join(&rel);
        Ok((rel, full))
    }

    pub fn read_note(&self, rel_path: &str) -> Result<NoteEntry> {
        let (rel, full) = self.resolve_safe(rel_path)?;
        let body = fs::read_to_string(&full)
            .with_context(|| format!("Failed to read note: {rel}"))?;
        let title = extract_title(&rel, &body);
        let updated_at = file_modified_iso(&full);
        Ok(NoteEntry {
            path: rel,
            title,
            body,
            updated_at,
        })
    }

    pub fn write_note(&self, rel_path: &str, content: &str) -> Result<NoteEntry> {
        let (rel, full) = self.resolve_safe(rel_path)?;
        if let Some(parent) = full.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(&full, content)
            .with_context(|| format!("Failed to write note: {rel}"))?;
        let title = extract_title(&rel, content);
        let updated_at = Utc::now().to_rfc3339();
        Ok(NoteEntry {
            path: rel,
            title,
            body: content.to_string(),
            updated_at,
        })
    }

    pub fn scan_all(&self) -> Result<Vec<NoteEntry>> {
        let mut out = Vec::new();
        self.scan_dir(&self.root, "", &mut out)?;
        out.sort_by(|a, b| a.path.cmp(&b.path));
        Ok(out)
    }

    fn scan_dir(&self, dir: &Path, prefix: &str, out: &mut Vec<NoteEntry>) -> Result<()> {
        if !dir.exists() {
            return Ok(());
        }
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            let path = entry.path();
            let name = entry.file_name().to_string_lossy().to_string();
            let rel = if prefix.is_empty() {
                name.clone()
            } else {
                format!("{prefix}/{name}")
            };
            if path.is_dir() {
                if !name.starts_with('.') {
                    self.scan_dir(&path, &rel, out)?;
                }
            } else if path.extension().and_then(|e| e.to_str()) == Some("md") {
                if let Ok(body) = fs::read_to_string(&path) {
                    let title = extract_title(&rel, &body);
                    let updated_at = file_modified_iso(&path);
                    out.push(NoteEntry {
                        path: rel,
                        title,
                        body,
                        updated_at,
                    });
                }
            }
        }
        Ok(())
    }
}

fn extract_title(rel_path: &str, body: &str) -> String {
    for line in body.lines() {
        let trimmed = line.trim();
        if let Some(heading) = trimmed.strip_prefix("# ") {
            let h = heading.trim();
            if !h.is_empty() {
                return h.to_string();
            }
        }
    }
    Path::new(rel_path)
        .file_stem()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| rel_path.to_string())
}

fn file_modified_iso(path: &Path) -> String {
    fs::metadata(path)
        .and_then(|m| m.modified())
        .map(|st| chrono::DateTime::<Utc>::from(st).to_rfc3339())
        .unwrap_or_else(|_| Utc::now().to_rfc3339())
}
