//! Penguin Foundation v0.8 Container 3 (`wasm-host`): isolated `wasmtime`
//! execution host communicating exclusively over UDS-A with `broker`.
//!
//! Security invariants (Foundation §2, P5, D11, D39, D57):
//! - Zero network sockets, zero secrets/tokens, zero DB access.
//! - Zero WASI sockets or filesystem preopens.
//! - Fuel metering + epoch interruption + `StoreLimits` memory caps on every run.
//! - Fresh `Store` per Class A (`BundleClass::App`) invocation.
//! - Separate UDS-A socket paths and `SO_PEERCRED` peer UID verification for Class S vs Class A.

#![forbid(unsafe_code)]

pub mod engine;
pub mod server;

pub use engine::{WasmExecutionResult, WasmHostEngine, WasmHostError};
pub use server::{WasmHostConfig, WasmHostServer};
