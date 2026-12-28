//! Single credential-owning process. Only socket names and the public mirror
//! binding cross the process boundary into the reader and its helpers.
mod ipc;
mod oauth;
#[cfg(feature = "reader")]
mod prompt;
mod store;
mod streams;

use crate::protocol::*;
use anyhow::{Context, Result, bail, ensure};
use clap::{Args, Subcommand};
use oauth::{Access, LOGIN};
use reqwest::Client;
use serde_json::json;
use std::io::Read;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use store::{Profile, Store};
use tokio::sync::{Mutex, OwnedMutexGuard};

#[derive(Args)]
pub struct Login {
    /// Origin of the installation, for example https://assistant.example.org
    origin: String,
    #[arg(long, default_value = "default")]
    profile: String,
    /// Confirm replacing an existing profile's server or owner.
    #[arg(long)]
    replace: bool,
    /// Print the authorization URL instead of launching the system browser.
    #[arg(long)]
    no_browser: bool,
}
#[derive(Subcommand)]
pub enum Auth {
    /// Local sign-in screen. An open reader can only renew its own binding.
    #[cfg(feature = "reader")]
    #[command(hide = true)]
    Prompt {
        #[arg(long, default_value = "default")]
        profile: String,
        #[arg(long)]
        binding: Option<String>,
    },
    /// Show local login state without revealing or rotating tokens.
    Status {
        #[arg(long, default_value = "default")]
        profile: String,
        #[arg(long)]
        json: bool,
    },
}
#[derive(Args)]
pub struct Logout {
    #[arg(long, default_value = "default")]
    profile: String,
}
#[derive(Args)]
pub struct Transport {
    #[arg(long)]
    home: PathBuf,
    #[arg(long, default_value = "default")]
    profile: String,
    #[arg(long)]
    memory_only: Option<String>,
    #[arg(long)]
    no_browser: bool,
    /// Return a distinct startup status when the launcher should offer login.
    #[arg(long, conflicts_with = "memory_only")]
    interactive: bool,
}
pub enum Command {
    Login(Login),
    Auth(Auth),
    Logout(Logout),
    Transport(Transport),
}

// Keep secret material out of crash dumps even if the invoking terminal enables them.
pub fn run(action: Command) -> Result<ExitCode> {
    use rustix::process::{Resource, Rlimit, setrlimit};
    setrlimit(
        Resource::Core,
        Rlimit {
            current: Some(0),
            maximum: Some(0),
        },
    )?;
    tls();
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?
        .block_on(async {
            let client = http().build()?;
            match action {
                #[cfg(feature = "reader")]
                Command::Auth(Auth::Prompt { profile, binding }) => {
                    return prompt::run(&client, &Store::new(&profile)?, binding.as_deref()).await;
                }
                Command::Auth(Auth::Status { profile, json }) => {
                    status(&Store::new(&profile)?, json)
                }
                Command::Login(args) => login(&client, args).await,
                Command::Logout(args) => logout(&client, &Store::new(&args.profile)?).await,
                Command::Transport(args) => {
                    let interactive = args.interactive.then(|| args.profile.clone());
                    if let Err(error) = transport(client, args).await {
                        // Only request a browser when the profile really needs it.
                        if let Some(name) = interactive {
                            let store = Store::new(&name)?;
                            if store
                                .read()?
                                .is_none_or(|p| !p.active() || (p.rotating && store.interrupted()))
                            {
                                return Ok(ExitCode::from(78));
                            }
                        }
                        return Err(error);
                    }
                    Ok(())
                }
            }?;
            Ok(ExitCode::SUCCESS)
        })
}

async fn transport(client: Client, args: Transport) -> Result<()> {
    // stdin is a private pipe with one writer in the launcher. Parent exit
    // also closes it after a crash. Never wait on terminal input.
    let (done, mut end) = tokio::sync::oneshot::channel();
    std::thread::spawn(move || {
        let _ = std::io::stdin().read(&mut [0u8; 1]);
        let _ = done.send(());
    });
    let (home, mut session) = tokio::select! {
        _ = &mut end => return Ok(()),
        ready = prepare(client, args) => ready?,
    };
    let result = tokio::select! {
        _ = end => Ok(()),
        result = async {
            session.access().await?;
            ipc::listen(&home, &mut session).await
        } => result,
    };
    // Socket workers are gone. Only a started rotation can still hold the
    // credential lock. Allow its 12s exchange and 12s keyring write to finish.
    if session.store.is_some() {
        let _ = tokio::time::timeout(
            std::time::Duration::from_secs(25),
            session.credentials.lock(),
        )
        .await;
        return result;
    }
    // A temporary login has no keyring item. Revoke it on an orderly exit.
    let close = async {
        let refresh = session.credentials.lock().await.memory.take();
        match refresh {
            Some(value) => oauth::revoke(&session.http, &session.profile, &value).await,
            None => false,
        }
    };
    if !tokio::time::timeout(std::time::Duration::from_millis(3300), close)
        .await
        .unwrap_or(false)
    {
        eprintln!("Temporary login closed. Issuer revocation could not be confirmed.");
    }
    result
}

fn status(store: &Store, as_json: bool) -> Result<()> {
    let profile = store.read()?;
    let Some(p) = profile else {
        if as_json {
            println!("{}", json!({"profile":store.name,"signed_in":false}));
        } else {
            println!("{}   No login configured", store.name);
        }
        return Ok(());
    };
    let active = p.active() && !(p.rotating && store.interrupted());
    let files = store.file_folder(&p)?;
    if as_json {
        println!(
            "{}",
            json!({"profile":store.name,"signed_in":active,"origin":p.origin,
            "issuer":p.meta.issuer,"login_until":p.login_until,"expires":p.expires,"root":p.root(),"files":files,"installation":p.installation})
        );
    } else {
        let expiry =
            chrono::DateTime::from_timestamp(p.expires as i64, 0).context("Invalid expiry")?;
        let until = chrono::DateTime::from_timestamp(p.login_until as i64, 0)
            .context("Invalid login deadline")?;
        println!(
            "{}   {}   {}\nIssuer   {}\nLogin deadline   {until}\nLast access expiry   {expiry}\nFiles   ~/mrassistant-artifacts/{}/",
            store.name,
            p.origin,
            if active {
                "Stored login"
            } else if p.signed_in {
                "Sign in again"
            } else {
                "Signed out"
            },
            p.meta.issuer,
            files
        );
    }
    Ok(())
}

async fn login(client: &Client, args: Login) -> Result<()> {
    let site = origin(&args.origin)?;
    let store = Store::new(&args.profile)?;
    let old = store.read()?;
    let (meta, endpoints) = oauth::discover(client, &site).await?;
    if let Some(p) = &old {
        ensure!(
            args.replace || (p.origin == site && p.meta == meta && p.endpoints == endpoints),
            "Profile is already bound to another gateway or issuer. Use --replace to confirm."
        );
    }
    let (next, _, refresh) = oauth::sign_in(
        client,
        &site,
        oauth::Browser::Cli(args.no_browser),
        meta,
        endpoints,
    )
    .await?;
    save_login(client, &store, old.as_ref(), args.replace, next, refresh).await?;
    println!("Signed in to {site}   ·   profile {}", store.name);
    Ok(())
}

async fn save_login(
    client: &Client,
    store: &Store,
    old: Option<&Profile>,
    replace: bool,
    next: Profile,
    refresh: String,
) -> Result<()> {
    let lock = match store.lock().await {
        Ok(lock) => lock,
        Err(error) => {
            oauth::revoke(client, &next, &refresh).await;
            return Err(error);
        }
    };
    let current = store.read()?;
    if current.as_ref().map(|p| (p.epoch, p.signed_in)) != old.map(|p| (p.epoch, p.signed_in))
        || (!replace && current.as_ref().is_some_and(|p| !p.compatible(&next)))
    {
        oauth::revoke(client, &next, &refresh).await;
        bail!(
            "Account, installation or login changed. Check the profile and use --replace to confirm."
        );
    }
    let vault = next.credential();
    if let Err(err) = vault.put(&refresh).await.and_then(|_| lock.write(&next)) {
        let _ = vault.clear().await;
        oauth::revoke(client, &next, &refresh).await;
        return Err(err);
    }
    if let Some(prior) = current.filter(|p| p.signed_in) {
        let key = prior.credential();
        if let Ok(value) = key.get().await {
            oauth::revoke(client, &prior, &value).await;
        }
        if key.clear().await.is_err() {
            eprintln!("Check your keychain for a previous mrassistant login.");
        }
    }
    Ok(())
}

async fn logout(client: &Client, store: &Store) -> Result<()> {
    let lock = store.lock().await?;
    let Some(mut p) = store.read()? else {
        println!("Signed out.");
        return Ok(());
    };
    let was_active = p.signed_in;
    p.signed_in = false;
    p.rotating = false;
    lock.write(&p)?;
    let key = p.credential();
    let value = key.get().await.ok();
    let cleared = key.clear().await.is_ok();
    drop(lock);
    if let Some(token) = &value {
        if !oauth::revoke(client, &p, token).await {
            eprintln!("Local logout complete. Could not confirm issuer revocation.");
        }
    } else if was_active {
        eprintln!("Local logout complete. Issuer revocation could not be attempted.");
    }
    ensure!(
        cleared || (!was_active && value.is_none()),
        "Profile disabled. Unlock the keychain and run logout again to clear the stored credential."
    );
    println!("Signed out. Existing access tokens expire within ten minutes.");
    Ok(())
}

struct Session {
    http: Client,
    profile: Profile,
    store: Option<Store>,
    credentials: Arc<Mutex<Credentials>>,
    // At most a few one-use tickets are outstanding. Keying by ticket avoids
    // confusing two simultaneous opens across an access token rotation.
    attaches: std::sync::Mutex<std::collections::BTreeMap<uuid::Uuid, (u64, String)>>,
}
struct Credentials {
    access: Option<Access>,
    memory: Option<String>,
    // A gateway outage after successful rotation must never spend another
    // refresh credential with every reader poll. Only retry GET capabilities.
    pending: Option<(oauth::Tokens, u64)>,
}
impl Session {
    fn current(&self) -> bool {
        self.profile.active()
            && self.store.as_ref().is_none_or(|store| {
                store.read().ok().flatten().is_some_and(|p| {
                    p.active() && p.epoch == self.profile.epoch && self.profile.compatible(&p)
                })
            })
    }

    async fn access(&self) -> Result<(String, Capabilities)> {
        let mut credentials = self.credentials.clone().lock_owned().await;
        ensure!(self.current(), LOGIN);
        if let Some(c) = &credentials.access
            && c.rotate > now()
        {
            return Ok((c.token.clone(), c.caps.clone()));
        }
        if credentials
            .pending
            .as_ref()
            .is_none_or(|(_, until)| *until <= now() + 1)
        {
            credentials = self.renew(credentials).await?;
        }
        let (tokens, _) = credentials.pending.as_ref().context(LOGIN)?;
        let access = oauth::verify(&self.http, &self.profile, tokens).await?;
        credentials.pending = None;
        ensure!(self.current(), LOGIN);
        let result = (access.token.clone(), access.caps.clone());
        credentials.access = Some(access);
        Ok(result)
    }

    async fn renew(
        &self,
        mut credentials: OwnedMutexGuard<Credentials>,
    ) -> Result<OwnedMutexGuard<Credentials>> {
        let (mut profile, lock, refresh) = if let Some(store) = &self.store {
            let lock = store.lock().await?;
            // Only read the current grant under the profile lock. A second
            // reader might have used it or changed the login while we waited.
            let p = store.read()?.context(LOGIN)?;
            ensure!(
                p.active()
                    && !p.rotating
                    && p.epoch == self.profile.epoch
                    && self.profile.compatible(&p),
                LOGIN
            );
            let refresh = p.credential().get().await?;
            (p, Some(lock), refresh)
        } else {
            (
                self.profile.clone(),
                None,
                credentials.memory.take().context(LOGIN)?,
            )
        };
        // A reader timeout or closed stream may drop access() at any await.
        // Only the single-use exchange and its local commit can outlive
        // that caller. Both locks stay held until the result is recorded.
        let client = self.http.clone();
        tokio::spawn(async move {
            if let Some(lock) = &lock {
                profile.rotating = true;
                lock.write(&profile)?;
            }
            let tokens = match oauth::rotate(&client, &profile, &refresh).await {
                Ok(tokens) => tokens,
                Err(error) if error.is::<oauth::NotConnected>() => {
                    // The issuer could not have consumed this grant.
                    if let Some(lock) = &lock {
                        profile.rotating = false;
                        lock.write(&profile)?;
                    } else {
                        credentials.memory = Some(refresh);
                    }
                    return Err(error);
                }
                // Never replay a rejected or possibly consumed credential.
                Err(_) => bail!(LOGIN),
            };
            let until = now() + tokens.expires_in;
            if let Some(lock) = &lock {
                profile.credential().put(&tokens.refresh_token).await?;
                profile.expires = until;
                profile.rotating = false;
                lock.write(&profile)?;
            } else {
                credentials.memory = Some(tokens.refresh_token.clone());
            }
            credentials.pending = Some((tokens, until));
            Ok(credentials)
        })
        .await
        .context("Login renewal interrupted")?
    }

    fn remember(&self, id: uuid::Uuid, expires: u64, token: String) -> Result<()> {
        let mut tickets = self.attaches.lock().unwrap();
        tickets.retain(|_, (end, _)| *end > now());
        ensure!(tickets.len() < 16, "Too many pending terminal connections");
        tickets.insert(id, (expires.min(now() + 30), token));
        Ok(())
    }

    fn take_ticket(&self, id: uuid::Uuid) -> Result<String> {
        ensure!(self.current(), LOGIN);
        let (end, token) = self
            .attaches
            .lock()
            .unwrap()
            .remove(&id)
            .context("Open the session again")?;
        ensure!(end > now(), "Open the session again");
        Ok(token)
    }

    async fn request(
        &self,
        method: reqwest::Method,
        path: &str,
    ) -> Result<reqwest::RequestBuilder> {
        let (token, _) = self.access().await?;
        Ok(self.authorized(method, path, &token))
    }

    fn authorized(
        &self,
        method: reqwest::Method,
        path: &str,
        token: &str,
    ) -> reqwest::RequestBuilder {
        self.http
            .request(method, format!("{}{path}", self.profile.origin))
            .header(PREFIX, "1")
            .header(BINDING, &self.profile.installation)
            .bearer_auth(token)
    }
}

async fn prepare(client: Client, args: Transport) -> Result<(PathBuf, Arc<Session>)> {
    store::private(&args.home)?;
    let (profile, store, credentials) = if let Some(site) = args.memory_only {
        let site = origin(&site)?;
        let (meta, endpoints) = oauth::discover(&client, &site).await?;
        let (profile, access, refresh) = oauth::sign_in(
            &client,
            &site,
            oauth::Browser::Cli(args.no_browser),
            meta,
            endpoints,
        )
        .await?;
        (
            profile,
            None,
            Credentials {
                access: Some(access),
                memory: Some(refresh),
                pending: None,
            },
        )
    } else {
        let store = Store::new(&args.profile)?;
        let p = store
            .read()?
            .context("No HTTPS profile. Run mrassistant login https://your-gateway.")?;
        ensure!(p.active(), LOGIN);
        (
            p,
            Some(store),
            Credentials {
                access: None,
                memory: None,
                pending: None,
            },
        )
    };
    let session = Arc::new(Session {
        http: client,
        profile,
        store,
        attaches: Default::default(),
        credentials: Arc::new(Mutex::new(credentials)),
    });
    Ok((args.home, session))
}
