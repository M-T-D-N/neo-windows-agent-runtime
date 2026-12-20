//! One-shot compatibility test peer. Only used on a fresh test pipe.
use anyhow::{Result, ensure};
use neo_protocol::{
    VERSION, frame,
    local::{Config, verify_peer},
};
use serde_json::{Value, json};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::windows::named_pipe::ServerOptions,
};
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let cfg = Config::parse()?;
    ensure!(cfg.test_pipe(), "test pipe required");
    let mut server = ServerOptions::new()
        .first_pipe_instance(true)
        .create(&cfg.pipe)?;
    println!("ready");
    tokio::time::timeout(std::time::Duration::from_secs(12),async {
        server.connect().await?;
        let pid=verify_peer(&server,true,"neo-shim.exe")?;
        let len=server.read_u32_le().await? as usize;
        ensure!(len<=4096,"invalid hello");
        let mut payload=vec![0;len];
        server.read_exact(&mut payload).await?;
        let hello:Value=serde_json::from_slice(&payload)?;
        ensure!(hello["shim_pid"]==pid && hello["state"]==cfg.state_id(),"wrong peer");
        let shared=hello["shared_host"]==true;
        let ack=json!({"protocol_ver":if shared {VERSION}else{VERSION+1},"pid":std::process::id(),"state":cfg.state_id(),"version":"2.0.0","shared_host":false});
        server.write_all(&frame(&ack)?).await?;
        ensure!(server.read(&mut [0]).await?==0,"request sent despite incompatibility");
        anyhow::Ok(())
    }).await??;
    Ok(())
}
