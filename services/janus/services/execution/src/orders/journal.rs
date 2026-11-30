//! Local write-ahead safety journal for the single-owner paper session.
//!
//! QuestDB TCP writes have no commit acknowledgment and cannot arbitrate
//! concurrent submissions. Keep this file on persistent storage. Until account
//! recovery exists, a nonempty journal blocks restart rather than resetting the
//! paper account and trading against a different book.

use crate::error::{ExecutionError, Result, StorageError};
use crate::types::Order;
use std::fs::{File, OpenOptions};
use std::io::Write;
use std::path::Path;

pub(super) struct IntentJournal {
    file: File,
    blocked: bool,
}

impl IntentJournal {
    pub fn open(path: &Path) -> Result<Self> {
        let parent = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        std::fs::create_dir_all(parent).map_err(storage_error)?;
        let file = OpenOptions::new()
            .create(true)
            .append(true)
            .read(true)
            .open(path)
            .map_err(storage_error)?;
        file.try_lock().map_err(|e| {
            ExecutionError::Config(format!(
                "execution journal already owned or cannot be locked: {e}"
            ))
        })?;
        if file.metadata().map_err(storage_error)?.len() != 0 {
            return Err(ExecutionError::Config(
                "execution journal contains prior intents: account recovery is not implemented; reconcile the old session before explicitly selecting a new paper-session journal".into(),
            ));
        }
        file.sync_all().map_err(storage_error)?;
        File::open(parent)
            .and_then(|f| f.sync_all())
            .map_err(storage_error)?;
        Ok(Self {
            file,
            blocked: false,
        })
    }

    pub fn record(&mut self, order: &Order) -> Result<()> {
        self.ensure_ready()?;
        // On any partial write, fail closed for the rest of this session too.
        self.blocked = true;
        let mut bytes =
            serde_json::to_vec(order).map_err(|e| ExecutionError::Serialization(e.to_string()))?;
        bytes.push(b'\n');
        self.file.write_all(&bytes).map_err(storage_error)?;
        self.file.sync_all().map_err(storage_error)?;
        self.blocked = false;
        Ok(())
    }

    pub fn block(&mut self) {
        self.blocked = true;
    }

    pub fn complete(&mut self) {
        self.blocked = false;
    }

    pub fn ensure_ready(&self) -> Result<()> {
        if self.blocked {
            return Err(ExecutionError::InvalidOrderState(
                "execution session requires reconciliation".into(),
            ));
        }
        Ok(())
    }
}

fn storage_error(error: std::io::Error) -> ExecutionError {
    ExecutionError::Storage(StorageError::Write(format!("intent journal: {error}")))
}
