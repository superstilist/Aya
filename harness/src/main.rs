use aya_harness::config::HarnessConfig;
use aya_harness::run;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    tracing_subscriber::fmt::init();
    let config = HarnessConfig::from_env();
    run(config).await
}
