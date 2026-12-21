//! Drop-in `penguind` (`crates/penguin-module-waddleai`) CLI command specification
//! and argument parser for OpenShell sandbox operations.
//!
//! Kept as pure data mirroring `penguin_sdk::{CommandSpec, FlagSpec, FlagType}`
//! so this crate carries zero `penguin-sdk` dependency.

use std::collections::HashMap;
use std::path::PathBuf;
use std::str::FromStr;

use serde::{Deserialize, Serialize};

use crate::sandbox::AgentKind;
use crate::OpenShellError;

/// Flag value type mirroring `penguin_sdk::FlagType`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum PenguindFlagType {
    Bool,
    String,
}

/// Declarative CLI flag specification mirroring `penguin_sdk::FlagSpec`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PenguindFlagSpec {
    pub name: String,
    pub flag_type: PenguindFlagType,
    pub description: String,
    pub required: bool,
}

/// Declarative CLI command specification mirroring `penguin_sdk::CommandSpec`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PenguindCommandSpec {
    pub name: String,
    pub description: String,
    pub flags: Vec<PenguindFlagSpec>,
    pub subcommands: Vec<PenguindCommandSpec>,
}

/// Parsed flags for `penguind waddleai sandbox ...` agent launches.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedLaunchFlags {
    pub agent: AgentKind,
    pub image: Option<PathBuf>,
    pub policy: Option<PathBuf>,
    pub workdir: Option<PathBuf>,
    pub gateway: Option<String>,
    pub keep: bool,
    pub dry_run: bool,
    pub json: bool,
    pub passthrough_args: Vec<String>,
}

/// Parsed command action dispatched by `penguind`'s WaddleAI module.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SandboxCommandAction {
    Launch(ParsedLaunchFlags),
    Sync { json: bool },
    Status { json: bool },
    OrcaOverrides { penguind_bin: String, json: bool },
}

fn flag(name: &str, flag_type: PenguindFlagType, description: &str) -> PenguindFlagSpec {
    PenguindFlagSpec {
        name: name.to_string(),
        flag_type,
        description: description.to_string(),
        required: false,
    }
}

/// Declare the `sandbox` command tree for `crates/penguin-module-waddleai`.
pub fn sandbox_command_spec() -> PenguindCommandSpec {
    PenguindCommandSpec {
        name: "sandbox".to_string(),
        description: "Launch coding agents inside a WaddleAI-managed OpenShell sandbox".to_string(),
        flags: vec![
            flag("claude", PenguindFlagType::Bool, "Launch Claude Code"),
            flag("codex", PenguindFlagType::Bool, "Launch OpenAI Codex CLI"),
            flag(
                "agy",
                PenguindFlagType::Bool,
                "Launch Antigravity CLI (agy)",
            ),
            flag("opencode", PenguindFlagType::Bool, "Launch OpenCode"),
            flag(
                "agent",
                PenguindFlagType::String,
                "Select agent by name (claude|codex|agy|antigravity|opencode)",
            ),
            flag(
                "image",
                PenguindFlagType::String,
                "Override sandbox rootfs image tarball path",
            ),
            flag(
                "policy",
                PenguindFlagType::String,
                "Override agent-policy.yaml path",
            ),
            flag(
                "workdir",
                PenguindFlagType::String,
                "Workspace directory to mount at /workspace/project",
            ),
            flag(
                "gateway",
                PenguindFlagType::String,
                "Override OpenShell gateway endpoint",
            ),
            flag(
                "keep",
                PenguindFlagType::Bool,
                "Keep the sandbox running after the agent exits",
            ),
            flag(
                "dry-run",
                PenguindFlagType::Bool,
                "Print the redacted launch plan without spawning openshell",
            ),
            flag("json", PenguindFlagType::Bool, "Emit JSON output"),
        ],
        subcommands: vec![
            PenguindCommandSpec {
                name: "sync".to_string(),
                description:
                    "Fetch the tenant OpenShell profile and materialize local config files"
                        .to_string(),
                flags: vec![flag("json", PenguindFlagType::Bool, "Emit JSON output")],
                subcommands: vec![],
            },
            PenguindCommandSpec {
                name: "status".to_string(),
                description: "Show local OpenShell profile and gateway health status".to_string(),
                flags: vec![flag("json", PenguindFlagType::Bool, "Emit JSON output")],
                subcommands: vec![],
            },
            PenguindCommandSpec {
                name: "orca-overrides".to_string(),
                description: "Print Orca agentCmdOverrides JSON targeting penguind".to_string(),
                flags: vec![
                    flag(
                        "penguind-bin",
                        PenguindFlagType::String,
                        "Path or name of the penguind binary (defaults to penguind)",
                    ),
                    flag("json", PenguindFlagType::Bool, "Emit JSON output"),
                ],
                subcommands: vec![],
            },
        ],
    }
}

/// Parse a `penguind` command invocation into a strongly typed [`SandboxCommandAction`].
///
/// Enforces mutual exclusivity across `--claude`, `--codex`, `--agy`, `--opencode`,
/// and `--agent` — fails loudly when zero or more than one agent is selected.
pub fn parse_sandbox_command(
    path: &[String],
    flags: &HashMap<String, String>,
    args: &[String],
) -> Result<SandboxCommandAction, OpenShellError> {
    let normalized: Vec<&str> = path.iter().map(String::as_str).collect();
    match normalized.as_slice() {
        [] | ["sandbox"] => {
            let agent = resolve_selected_agent(flags)?;
            Ok(SandboxCommandAction::Launch(ParsedLaunchFlags {
                agent,
                image: get_non_empty(flags, "image").map(PathBuf::from),
                policy: get_non_empty(flags, "policy").map(PathBuf::from),
                workdir: get_non_empty(flags, "workdir").map(PathBuf::from),
                gateway: get_non_empty(flags, "gateway").map(str::to_string),
                keep: parse_bool_flag(flags, "keep")?,
                dry_run: parse_bool_flag(flags, "dry-run")?,
                json: parse_bool_flag(flags, "json")?,
                passthrough_args: args.to_vec(),
            }))
        }
        ["sync"] | ["sandbox", "sync"] => Ok(SandboxCommandAction::Sync {
            json: parse_bool_flag(flags, "json")?,
        }),
        ["status"] | ["sandbox", "status"] => Ok(SandboxCommandAction::Status {
            json: parse_bool_flag(flags, "json")?,
        }),
        ["orca-overrides"] | ["sandbox", "orca-overrides"] => {
            let penguind_bin = get_non_empty(flags, "penguind-bin")
                .unwrap_or("penguind")
                .to_string();
            Ok(SandboxCommandAction::OrcaOverrides {
                penguind_bin,
                json: parse_bool_flag(flags, "json")?,
            })
        }
        other => Err(OpenShellError::InvalidArgs(format!(
            "unknown sandbox subcommand path: {}",
            other.join(" ")
        ))),
    }
}

fn resolve_selected_agent(flags: &HashMap<String, String>) -> Result<AgentKind, OpenShellError> {
    let mut selected = Vec::new();
    for (name, kind) in [
        ("claude", AgentKind::Claude),
        ("codex", AgentKind::Codex),
        ("agy", AgentKind::Agy),
        ("opencode", AgentKind::OpenCode),
    ] {
        if parse_bool_flag(flags, name)? {
            selected.push(kind);
        }
    }
    if let Some(raw_agent) = get_non_empty(flags, "agent") {
        selected.push(AgentKind::from_str(raw_agent)?);
    }

    match selected.as_slice() {
        [only] => Ok(*only),
        [] => Err(OpenShellError::InvalidArgs(
            "select exactly one agent via --claude, --codex, --agy, --opencode, or --agent"
                .to_string(),
        )),
        _ => Err(OpenShellError::InvalidArgs(
            "select only one agent flag (--claude, --codex, --agy, --opencode, or --agent)"
                .to_string(),
        )),
    }
}

fn get_non_empty<'a>(flags: &'a HashMap<String, String>, key: &str) -> Option<&'a str> {
    flags
        .get(key)
        .or_else(|| flags.get(&format!("--{key}")))
        .map(String::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

fn parse_bool_flag(flags: &HashMap<String, String>, key: &str) -> Result<bool, OpenShellError> {
    let Some(raw) = flags.get(key).or_else(|| flags.get(&format!("--{key}"))) else {
        return Ok(false);
    };
    match raw.trim().to_ascii_lowercase().as_str() {
        "" | "true" | "1" | "yes" => Ok(true),
        "false" | "0" | "no" => Ok(false),
        other => Err(OpenShellError::InvalidArgs(format!(
            "invalid boolean value '{other}' for flag --{key}"
        ))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn flags(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| ((*k).to_string(), (*v).to_string()))
            .collect()
    }

    #[test]
    fn command_spec_declares_expected_flags_and_subcommands() {
        let spec = sandbox_command_spec();
        assert_eq!(spec.name, "sandbox");
        let flag_names: Vec<&str> = spec.flags.iter().map(|f| f.name.as_str()).collect();
        for expected in [
            "claude", "codex", "agy", "opencode", "agent", "image", "policy", "workdir", "gateway",
            "keep", "dry-run", "json",
        ] {
            assert!(flag_names.contains(&expected), "missing flag {expected}");
        }
        let sub_names: Vec<&str> = spec.subcommands.iter().map(|s| s.name.as_str()).collect();
        assert_eq!(sub_names, vec!["sync", "status", "orca-overrides"]);
    }

    #[test]
    fn parse_launch_command_variants_and_mutual_exclusivity() {
        let action = parse_sandbox_command(
            &["sandbox".to_string()],
            &flags(&[
                ("claude", "true"),
                ("workdir", "/tmp/work"),
                ("keep", "1"),
                ("dry-run", ""),
                ("json", "yes"),
                ("gateway", "https://gw.example"),
            ]),
            &["--help".to_string()],
        )
        .unwrap();
        assert_eq!(
            action,
            SandboxCommandAction::Launch(ParsedLaunchFlags {
                agent: AgentKind::Claude,
                image: None,
                policy: None,
                workdir: Some(PathBuf::from("/tmp/work")),
                gateway: Some("https://gw.example".to_string()),
                keep: true,
                dry_run: true,
                json: true,
                passthrough_args: vec!["--help".to_string()],
            })
        );

        let via_agent =
            parse_sandbox_command(&[], &flags(&[("agent", "antigravity")]), &[]).unwrap();
        assert!(matches!(
            via_agent,
            SandboxCommandAction::Launch(ParsedLaunchFlags {
                agent: AgentKind::Agy,
                ..
            })
        ));

        // Zero agents fails loud.
        assert!(matches!(
            parse_sandbox_command(&[], &HashMap::new(), &[]),
            Err(OpenShellError::InvalidArgs(_))
        ));
        // Multiple agents fail loud.
        assert!(matches!(
            parse_sandbox_command(&[], &flags(&[("claude", "true"), ("codex", "true")]), &[]),
            Err(OpenShellError::InvalidArgs(_))
        ));
        assert!(matches!(
            parse_sandbox_command(&[], &flags(&[("agy", "true"), ("agent", "opencode")]), &[]),
            Err(OpenShellError::InvalidArgs(_))
        ));
    }

    #[test]
    fn parse_subcommands_and_error_cases() {
        assert_eq!(
            parse_sandbox_command(&["sync".to_string()], &flags(&[("json", "true")]), &[]).unwrap(),
            SandboxCommandAction::Sync { json: true }
        );
        assert_eq!(
            parse_sandbox_command(
                &["sandbox".to_string(), "status".to_string()],
                &flags(&[("--json", "false")]),
                &[]
            )
            .unwrap(),
            SandboxCommandAction::Status { json: false }
        );
        assert_eq!(
            parse_sandbox_command(
                &["orca-overrides".to_string()],
                &flags(&[("penguind-bin", "/opt/penguind")]),
                &[]
            )
            .unwrap(),
            SandboxCommandAction::OrcaOverrides {
                penguind_bin: "/opt/penguind".to_string(),
                json: false,
            }
        );
        assert_eq!(
            parse_sandbox_command(&["orca-overrides".to_string()], &HashMap::new(), &[]).unwrap(),
            SandboxCommandAction::OrcaOverrides {
                penguind_bin: "penguind".to_string(),
                json: false,
            }
        );
        assert!(matches!(
            parse_sandbox_command(&["bogus".to_string()], &HashMap::new(), &[]),
            Err(OpenShellError::InvalidArgs(_))
        ));
        assert!(matches!(
            parse_sandbox_command(&[], &flags(&[("claude", "maybe")]), &[]),
            Err(OpenShellError::InvalidArgs(_))
        ));
    }
}
