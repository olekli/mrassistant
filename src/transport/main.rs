use anyhow::Result;
use clap::{Parser, Subcommand};
use mrassistant_transport::server;
use std::path::PathBuf;

#[derive(Parser)]
#[command(about = "Private mrassistant reader gateway")]
struct Cli {
    #[command(subcommand)]
    command: Mode,
}
#[derive(Subcommand)]
enum Mode {
    /// Serve the authenticated HTTPS and WebSocket API.
    Serve { config: PathBuf },
    /// Bridge one mutually authenticated endpoint to one restricted Unix socket.
    Bridge { config: PathBuf },
    /// Query the loopback health listener for a Kubernetes probe.
    Probe {
        #[arg(long)]
        live: bool,
        #[arg(long, conflicts_with = "live")]
        socket: Option<PathBuf>,
        #[arg(long,default_value_t=server::default_probe())]
        port: u16,
    },
}

#[tokio::main(worker_threads = 2)]
async fn main() -> Result<()> {
    // PID 1 in the gateway and each Unix bridge. Stop accepting requests
    // promptly so database sidecars have time for a clean shutdown.
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    tokio::select! {
        _ = term.recv() => Ok(()),
        result = run(Cli::parse().command) => result,
    }
}

async fn run(mode: Mode) -> Result<()> {
    match mode {
        Mode::Serve { config } => server::start(&config, false).await,
        Mode::Bridge { config } => server::start(&config, true).await,
        Mode::Probe {
            socket: Some(socket),
            ..
        } => {
            use std::os::unix::fs::{FileTypeExt, MetadataExt};
            let info = socket.symlink_metadata()?;
            anyhow::ensure!(
                info.file_type().is_socket()
                    && info.uid() == rustix::process::geteuid().as_raw()
                    && info.mode() & 0o077 == 0,
                "Backend socket unavailable"
            );
            Ok(())
        }
        Mode::Probe { live, port, .. } => server::probe(live, port).await,
    }
}
