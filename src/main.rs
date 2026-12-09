mod api;
mod db;
mod mcp;
mod vault;

use anyhow::Result;
use clap::{Parser, Subcommand};
use db::{Database, NewTask};
use std::path::PathBuf;
use vault::Vault;

#[derive(Parser)]
#[command(name = "vertis", version, about = "Vertis — Personal system runtime powering Verus (central database) for Zora")]
struct Cli {
    /// Root directory containing `data/` and `vault/` (defaults to current working directory)
    #[arg(long, global = true)]
    root: Option<PathBuf>,

    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Run the HTTP server (embedded dashboard + REST API + Streamable HTTP MCP at /mcp)
    Serve {
        #[arg(long, default_value = "127.0.0.1:7331")]
        bind: String,
    },
    /// Run the Stdio MCP server (for Antigravity / local AI agents)
    Mcp,
    /// Re-index all Markdown files in `vault/` into SQLite FTS5
    Reindex,
    /// Seed Zora with initial projects, tasks, and vault notes (idempotent if tasks already exist)
    Seed {
        #[arg(long)]
        force: bool,
    },
}

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    let root = match cli.root {
        Some(r) => r,
        None => std::env::current_dir()?,
    };

    // Always log to stderr so stdout stays 100% clean for Stdio MCP JSON-RPC
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "vertis=info".into()),
        )
        .init();

    let db = Database::open(&root.join("data").join("verus.db"))?;
    let vault = Vault::new(root.join("vault"))?;

    // Sync vault into FTS5 on startup
    let notes = vault.scan_all()?;
    db.reindex_all(&notes)?;

    match cli.command {
        Commands::Serve { bind } => {
            let state = api::AppState { db, vault };
            let app = api::router(state);
            let listener = tokio::net::TcpListener::bind(&bind).await?;
            tracing::info!("Vertis listening on http://{bind} (Verus DB ready | MCP: http://{bind}/mcp)");
            axum::serve(listener, app).await?;
        }
        Commands::Mcp => {
            mcp::run_stdio(db, vault).await?;
        }
        Commands::Reindex => {
            let notes = vault.scan_all()?;
            let n = db.reindex_all(&notes)?;
            eprintln!("Indexed {n} markdown notes into SQLite FTS5.");
        }
        Commands::Seed { force } => {
            seed_initial_data(&db, &vault, force)?;
        }
    }

    Ok(())
}

fn seed_initial_data(db: &Database, vault: &Vault, force: bool) -> Result<()> {
    if !force && db.task_count()? > 0 {
        eprintln!("Database already has tasks; skipping seed (use --force to re-seed).");
        return Ok(());
    }

    // Demo Projects
    db.upsert_project(
        "vertis",
        "Vertis System & Verus Core",
        Some("active"),
        Some("admin"),
        Some("Zora (AI wrapper) + Vertis (local-first runtime/server) + Verus (central SQLite + Markdown database)."),
    )?;
    db.upsert_project(
        "deep-work",
        "Core Engineering & Revenue",
        Some("active"),
        Some("money"),
        Some("High-leverage product build and client outreach."),
    )?;
    db.upsert_project(
        "research",
        "Systems & ML Research",
        Some("active"),
        Some("knowledge"),
        Some("Deep technical reading and architecture experiments."),
    )?;

    let tasks = vec![
        NewTask {
            title: "Ship priority #1 milestone".into(),
            priority: Some(1),
            project_slug: Some("deep-work".into()),
            pillar: Some("money".into()),
            time_budget_min: Some(60),
            notes: Some("Break into focused time-boxed sprints and ship.".into()),
            ..Default::default()
        },
        NewTask {
            title: "Daily full-body mobility + strength workout".into(),
            priority: Some(2),
            pillar: Some("body".into()),
            time_budget_min: Some(45),
            ..Default::default()
        },
        NewTask {
            title: "Architecture deep reading".into(),
            priority: Some(2),
            project_slug: Some("research".into()),
            pillar: Some("knowledge".into()),
            time_budget_min: Some(45),
            ..Default::default()
        },
        NewTask {
            title: "Weekly system maintenance & inbox zero".into(),
            priority: Some(3),
            project_slug: Some("vertis".into()),
            pillar: Some("admin".into()),
            time_budget_min: Some(20),
            ..Default::default()
        },
    ];

    for t in tasks {
        db.add_task(t)?;
    }

    // Vault Markdown notes
    let n1 = vault.write_note(
        "system/pillars-and-rules.md",
        "# Five Daily Life Pillars & Rules\n\n## Five Daily Pillars\n1. **Money** — Do something every day that builds revenue or career leverage.\n2. **Body** — Daily physical training, mobility, and 7h+ sleep recovery.\n3. **Soul** — Creative/passion focus.\n4. **Knowledge** — Deliberate reading and technical thinking.\n5. **Network** — Intentional time with people who matter.\n",
    )?;
    let n2 = vault.write_note(
        "knowledge/fitness-routine.md",
        "# Fitness Routine Notes\n\n- Pair daily mobility stretches with strength or outdoor runs in dry daylight windows.\n- Track soreness and rate exercises to adapt sets automatically.\n",
    )?;

    db.index_note(&n1)?;
    db.index_note(&n2)?;

    eprintln!("Seeded Zora with initial projects, tasks, and vault notes.");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mcp::{handle_request, JsonRpcRequest};
    use serde_json::json;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn temp_root(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        std::env::temp_dir().join(format!("zora_test_{tag}_{nanos}"))
    }

    #[test]
    fn test_tasks_timers_and_checkin() -> Result<()> {
        let root = temp_root("db");
        let db = Database::open(&root.join("data").join("zora.db"))?;
        let proj = db.upsert_project("p1", "Project One", None, Some("money"), Some("Summary"))?;
        assert_eq!(proj.slug, "p1");

        let t1 = db.add_task(NewTask {
            title: "Ship MVP".into(),
            priority: Some(1),
            project_slug: Some("p1".into()),
            pillar: Some("money".into()),
            time_budget_min: Some(45),
            ..Default::default()
        })?;
        assert_eq!(t1.status, "todo");
        assert_eq!(t1.project_slug.as_deref(), Some("p1"));

        // Start timer on t1 -> status moves to doing
        let (prev, active1) = db.start_timer(Some(t1.id), None, None, None)?;
        assert!(prev.is_none());
        assert!(active1.ended_at.is_none());

        // Start second timer -> auto-stops first
        let (prev2, active2) = db.start_timer(None, Some("Quick admin".into()), Some("admin".into()), None)?;
        assert!(prev2.is_some());
        assert!(prev2.unwrap().ended_at.is_some());
        assert_eq!(active2.label, "Quick admin");

        let stopped = db.stop_timer(Some("Done".into()))?;
        assert!(stopped.is_some());

        let completed = db.complete_task(t1.id)?;
        assert_eq!(completed.status, "done");

        let mut pillars = std::collections::HashMap::new();
        pillars.insert("money".to_string(), true);
        let checkin = db.log_daily_checkin(Some("2026-12-07".into()), Some(7.5), Some(pillars), Some("Good day".into()))?;
        assert_eq!(checkin.sleep_hours, Some(7.5));
        assert_eq!(checkin.pillars.get("money"), Some(&true));

        let _ = std::fs::remove_dir_all(&root);
        Ok(())
    }

    #[test]
    fn test_vault_safety_and_fts_search() -> Result<()> {
        let root = temp_root("vault");
        let db = Database::open(&root.join("data").join("zora.db"))?;
        let vault = Vault::new(root.join("vault"))?;

        // Path traversal must be rejected
        assert!(vault.resolve_safe("../secret.md").is_err());
        assert!(vault.resolve_safe("projects/../../evil.md").is_err());

        let note = vault.write_note("knowledge/hls4ml.md", "# HLS for ML\nQuantization and FPGA latency notes.")?;
        db.index_note(&note)?;

        let hits = db.search_notes("FPGA latency", 5)?;
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].path, "knowledge/hls4ml.md");

        let _ = std::fs::remove_dir_all(&root);
        Ok(())
    }

    #[test]
    fn test_mcp_roundtrip() -> Result<()> {
        let root = temp_root("mcp");
        let db = Database::open(&root.join("data").join("zora.db"))?;
        let vault = Vault::new(root.join("vault"))?;

        let init = handle_request(
            &db,
            &vault,
            JsonRpcRequest {
                jsonrpc: Some("2.0".into()),
                id: Some(json!(1)),
                method: "initialize".into(),
                params: json!({}),
            },
        )
        .unwrap();
        assert_eq!(init.result.unwrap()["serverInfo"]["name"], "vertis");

        let tools = handle_request(
            &db,
            &vault,
            JsonRpcRequest {
                jsonrpc: Some("2.0".into()),
                id: Some(json!(2)),
                method: "tools/list".into(),
                params: json!({}),
            },
        )
        .unwrap();
        assert!(tools.result.unwrap()["tools"].as_array().unwrap().len() >= 12);

        let add = handle_request(
            &db,
            &vault,
            JsonRpcRequest {
                jsonrpc: Some("2.0".into()),
                id: Some(json!(3)),
                method: "tools/call".into(),
                params: json!({
                    "name": "add_task",
                    "arguments": { "title": "Test MCP task", "priority": 1, "pillar": "knowledge" }
                }),
            },
        )
        .unwrap();
        assert!(add.error.is_none());

        let today = handle_request(
            &db,
            &vault,
            JsonRpcRequest {
                jsonrpc: Some("2.0".into()),
                id: Some(json!(4)),
                method: "tools/call".into(),
                params: json!({ "name": "get_today", "arguments": {} }),
            },
        )
        .unwrap();
        let text = today.result.unwrap()["content"][0]["text"].as_str().unwrap().to_string();
        assert!(text.contains("Test MCP task"));

        let _ = std::fs::remove_dir_all(&root);
        Ok(())
    }
}
