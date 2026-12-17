use std::path::PathBuf;

/// Compiles `proto/waddleai/assistant/v1/assistant.proto` into Tonic gRPC client
/// and server bindings under `waddleai.assistant.v1`.
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let manifest_dir = PathBuf::from(std::env::var("CARGO_MANIFEST_DIR")?);
    let proto_root = manifest_dir.join("../../../proto");
    let proto_file = proto_root.join("waddleai/assistant/v1/assistant.proto");

    println!("cargo:rerun-if-changed={}", proto_file.display());
    println!("cargo:rerun-if-changed={}", proto_root.display());

    tonic_prost_build::configure()
        .build_server(true)
        .build_client(true)
        .compile_protos(&[proto_file], &[proto_root])?;

    Ok(())
}
