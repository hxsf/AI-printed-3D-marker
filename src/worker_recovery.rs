//! STEP admission and queuing commit together. Only the Worker's journal
//! can reconcile an interrupted claim, so API startup must not reset jobs.
use crate::store::{Error, Result, Store};
use std::fs::{File, OpenOptions};

impl Store {
    /// Keep this handle alive while serving the dedicated single-worker data directory.
    pub fn start_single_worker(&self) -> Result<File> {
        let owner = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(self.root().join("agent-supervisor.lock"))?;
        owner.try_lock().map_err(|error| {
            Error::new(
                503,
                "agent_manager_lock",
                format!("Cannot lock API data directory: {error}"),
            )
        })?;
        Ok(owner)
    }
}
