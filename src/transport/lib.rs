//! Network components of mrassistant. The mail worker does not need any of them.
#[cfg(feature = "desktop")]
pub mod desktop;
#[cfg(feature = "transport")]
mod protocol;
#[cfg(any(feature = "reader", feature = "transport"))]
pub mod reader;
#[cfg(feature = "gateway")]
pub mod server;
