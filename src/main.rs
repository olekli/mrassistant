#[cfg(feature = "reader")]
mod contexts;
#[cfg(feature = "reader")]
mod mail;
#[cfg(feature = "reader")]
mod pdf;
#[cfg(feature = "prototype-server")]
mod poll;
#[cfg(feature = "reader")]
mod prototype;
#[cfg(feature = "prototype-server")]
mod sandbox_wire;
#[cfg(feature = "reader")]
mod triage_decision;

use anyhow::Result;
use clap::{Parser, Subcommand};
use std::process::ExitCode;

#[derive(Parser)]
#[command(version, about = "Mail, tasks and isolated context sessions")]
struct Cli {
    #[command(subcommand)]
    command: Action,
}

#[derive(Subcommand)]
enum Action {
    /// Serve one private transfer endpoint without loading mail or provider credentials.
    #[cfg(feature = "prototype-server")]
    #[command(hide = true)]
    FileRuntime {
        #[arg(long)]
        root: std::path::PathBuf,
        #[arg(long)]
        socket: std::path::PathBuf,
        #[arg(long)]
        publisher: bool,
    },
    /// Sign in to a private HTTPS installation using the system browser.
    #[cfg(feature = "desktop")]
    Login(mrassistant_transport::desktop::Login),
    /// Show the desktop login status.
    #[cfg(feature = "desktop")]
    #[command(subcommand)]
    Auth(mrassistant_transport::desktop::Auth),
    /// Close desktop access and revoke the stored login.
    #[cfg(feature = "desktop")]
    Logout(mrassistant_transport::desktop::Logout),
    #[cfg(feature = "desktop")]
    #[command(hide = true)]
    DesktopTransport(mrassistant_transport::desktop::Transport),
    /// Open the mail, task and interactive session workspace.
    #[cfg(feature = "reader")]
    #[command(disable_help_flag = true)]
    App {
        #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
        args: Vec<std::ffi::OsString>,
    },
    /// Run the mail review client or local pilot tools.
    #[cfg(feature = "reader")]
    #[command(hide = true)]
    Prototype(Box<prototype::Options>),
}

fn main() -> Result<ExitCode> {
    let cli = Cli::parse();
    #[cfg(feature = "desktop")]
    let transport = mrassistant_transport::desktop::run;
    match cli.command {
        #[cfg(feature = "prototype-server")]
        Action::FileRuntime {
            root,
            socket,
            publisher,
        } => {
            use std::os::unix::process::CommandExt;
            let source = if publisher {
                concat!(
                    include_str!("transfer_registry.py"),
                    "\n",
                    include_str!("export_publisher.py")
                )
            } else {
                concat!(
                    "__name__ = 'mra_gateway_files'\n",
                    include_str!("transfer_registry.py"),
                    "\n",
                    include_str!("file_transfer.py"),
                    "\n",
                    include_str!("artifact_stream.py"),
                    "\n",
                    include_str!("gateway_files.py")
                )
            };
            anyhow::ensure!(
                root.is_absolute()
                    && root.is_dir()
                    && socket.is_absolute()
                    && std::env::var_os("MRASSISTANT_TRANSFER_SOCKET")
                        .is_some_and(|s| std::path::Path::new(&s).is_absolute()),
                "File runtime requires a dedicated root, listener and transfer registry"
            );
            let err = std::process::Command::new("python3")
                .args(["-IB", "-c", source])
                .arg(root)
                .arg(socket)
                .exec();
            anyhow::bail!("Cannot start file endpoint: {err}")
        }
        #[cfg(feature = "desktop")]
        Action::Login(args) => transport(mrassistant_transport::desktop::Command::Login(args)),
        #[cfg(feature = "desktop")]
        Action::Logout(args) => transport(mrassistant_transport::desktop::Command::Logout(args)),
        #[cfg(feature = "desktop")]
        Action::Auth(args) => transport(mrassistant_transport::desktop::Command::Auth(args)),
        #[cfg(feature = "desktop")]
        Action::DesktopTransport(args) => {
            transport(mrassistant_transport::desktop::Command::Transport(args))
        }
        #[cfg(feature = "reader")]
        Action::App { args } => prototype::app(args),
        #[cfg(feature = "reader")]
        Action::Prototype(options) => prototype::run(*options).map(|()| ExitCode::SUCCESS),
    }
}
