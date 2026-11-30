//! Order Management Module
//!
//! This module provides comprehensive order management functionality including:
//! - Order lifecycle tracking
//! - Pre-trade validation
//! - Order state machine
//! - Partial fill handling
//! - QuestDB persistence
//!
//! # Example
//!
//! ```ignore
//! use janus_execution::orders::OrderManager;
//! use janus_execution::types::Order;
//!
//! # async fn example() -> Result<(), Box<dyn std::error::Error>> {
//! let manager = OrderManager::new("questdb_host:9009".to_string()).await?;
//!
//! // Submit an order
//! let order_id = manager.submit_order(order).await?;
//!
//! // Track order status
//! let status = manager.get_order(&order_id).await?;
//! # Ok(())
//! # }
//! ```

pub mod history;
mod journal;
pub mod tracking;
pub mod validation;

use crate::error::{ExecutionError, Result};
use crate::exchanges::router::ExchangeRouter;
use crate::kill_switch_guard::OrderGate;
use crate::positions::{Position, PositionTracker};
use crate::types::{Fill, Order, OrderStatusEnum};
use parking_lot::RwLock;
use rust_decimal::Decimal;
use std::collections::HashMap;
use std::sync::Arc;
use tracing::{debug, error, info, warn};

pub use history::OrderHistory;
pub use tracking::{OrderStateTransition, OrderTracker};
pub use validation::{OrderValidator, ValidationConfig, ValidationResult};

/// Main order manager coordinating all order operations
pub struct OrderManager {
    /// Order tracking system
    tracker: Arc<OrderTracker>,

    /// Pre-trade validation
    validator: Arc<OrderValidator>,

    /// Order history persistence
    history: Arc<OrderHistory>,

    /// Exchange router for order execution
    exchange_router: Option<Arc<ExchangeRouter>>,

    /// Position tracker for P&L and position management
    position_tracker: Arc<PositionTracker>,

    /// Active orders cache
    active_orders: Arc<RwLock<HashMap<String, Order>>>,

    /// Completed orders cache (recent)
    completed_orders: Arc<RwLock<HashMap<String, Order>>>,

    /// Maximum completed orders to keep in memory
    max_completed_cache: usize,

    /// Kill switch guard — blocks ALL order submission when active.
    /// This is defense-in-depth: even if the brain pipeline's kill switch
    /// fires, the execution service independently refuses orders.
    order_gate: Option<Arc<dyn OrderGate>>,

    /// Original intents, retained even after completed orders leave the cache.
    client_order_index: RwLock<HashMap<String, Order>>,
    /// Serializes submission, fills and cancellation; holds the session lease.
    journal: tokio::sync::Mutex<journal::IntentJournal>,
}

impl OrderManager {
    /// Create a new order manager
    pub async fn new(questdb_host: String) -> Result<Self> {
        Self::with_config(questdb_host, ValidationConfig::default()).await
    }

    /// Create with custom validation config
    pub async fn with_config(
        questdb_host: String,
        validation_config: ValidationConfig,
    ) -> Result<Self> {
        let path = std::env::var_os("EXECUTION_JOURNAL_PATH").ok_or_else(|| {
            ExecutionError::Config(
                "EXECUTION_JOURNAL_PATH must name a persistent, single-owner paper-session journal"
                    .into(),
            )
        })?;
        Self::with_journal(questdb_host, validation_config, std::path::Path::new(&path)).await
    }

    /// Start an isolated session. Existing intents require reconciliation, not
    /// an automatic reset of the account. The journal is locked for our lifetime.
    pub async fn with_journal(
        questdb_host: String,
        validation_config: ValidationConfig,
        path: &std::path::Path,
    ) -> Result<Self> {
        let tracker = Arc::new(OrderTracker::new());
        let validator = Arc::new(OrderValidator::new(validation_config));
        let history = Arc::new(OrderHistory::new(&questdb_host).await?);
        let journal = journal::IntentJournal::open(path)?;

        Ok(Self {
            tracker,
            validator,
            history,
            exchange_router: None,
            position_tracker: Arc::new(PositionTracker::new()),
            active_orders: Arc::new(RwLock::new(HashMap::new())),
            completed_orders: Arc::new(RwLock::new(HashMap::new())),
            max_completed_cache: 1000,
            order_gate: None,
            client_order_index: RwLock::new(HashMap::new()),
            journal: tokio::sync::Mutex::new(journal),
        })
    }

    /// Set the exchange router
    pub fn set_exchange_router(&mut self, router: Arc<ExchangeRouter>) {
        self.exchange_router = Some(router);
    }

    /// Set the kill switch order gate.
    ///
    /// When set, every call to `submit_order` will check this gate
    /// **before** any validation or exchange interaction. If the gate
    /// reports blocked, the order is immediately rejected with
    /// `ExecutionError::KillSwitchActive`.
    pub fn set_order_gate(&mut self, gate: Arc<dyn OrderGate>) {
        self.order_gate = Some(gate);
    }

    /// Submit a new order
    pub async fn submit_order(&self, mut order: Order) -> Result<String> {
        let mut journal = self.journal.lock().await;
        // ── Kill switch guard (defense-in-depth) ───────────────────────
        // Runs BEFORE validation, BEFORE any exchange I/O — a single atomic
        // load, negligible latency. Extracted to `evaluate_order_gate` so the
        // invariant is unit-tested without QuestDB/Redis.
        evaluate_order_gate(self.order_gate.as_ref(), &order)?;
        journal.ensure_ready()?;

        info!(
            order_id = %order.id,
            symbol = %order.symbol,
            side = ?order.side,
            quantity = %order.quantity,
            "Submitting order"
        );

        let client_id = order
            .client_order_id
            .as_deref()
            .filter(|id| !id.trim().is_empty())
            .ok_or_else(|| ExecutionError::Validation("client_order_id is required".into()))?;
        if let Some(original) = self.client_order_index.read().get(client_id) {
            if original.symbol != order.symbol
                || original.exchange != order.exchange
                || original.side != order.side
                || original.order_type != order.order_type
                || original.quantity != order.quantity
                || original.price != order.price
                || original.stop_price != order.stop_price
                || original.reduce_only != order.reduce_only
                || original.time_in_force != order.time_in_force
                || original.strategy != order.strategy
                || original.signal_id != order.signal_id
                || original.metadata != order.metadata
            {
                return Err(ExecutionError::Validation(
                    "client_order_id reused for a different intent".into(),
                ));
            }
            let current = self.get_order(&original.id)?;
            return match current.status {
                OrderStatusEnum::Submitted
                | OrderStatusEnum::PartiallyFilled
                | OrderStatusEnum::Filled => Ok(current.id),
                _ => Err(ExecutionError::InvalidOrderState(format!(
                    "original order is {:?}; do not resubmit",
                    current.status
                ))),
            };
        }

        let router = self
            .exchange_router
            .as_ref()
            .ok_or_else(|| ExecutionError::NoBackend("no execution backend configured".into()))?;
        // Never silently route an explicit venue to another venue.
        router.get_exchange(&order.exchange).await?;
        if order.reduce_only && (order.exchange != "paper" || router.paper().await.is_none()) {
            return Err(ExecutionError::Validation(
                "reduce-only requires a backend with native enforcement; only paper is qualified"
                    .into(),
            ));
        }

        // Pre-trade validation
        let validation_result = self.validator.validate_order(&order).await?;
        if !validation_result.is_valid {
            error!(
                order_id = %order.id,
                reasons = ?validation_result.rejection_reasons,
                "Order validation failed"
            );
            self.tracker.add_order(&order)?;
            order.status = OrderStatusEnum::Rejected;
            self.tracker.transition(
                &order.id,
                OrderStatusEnum::New,
                OrderStatusEnum::Rejected,
                Some(validation_result.rejection_reasons.join("; ")),
            )?;

            // Persist rejection
            self.history.record_order(&order).await?;

            return Err(ExecutionError::Validation(format!(
                "Order validation failed: {}",
                validation_result.rejection_reasons.join(", ")
            )));
        }

        // ── Reduce-only enforcement ─────────────────────────────────────
        // A reduce-only order may only shrink an existing opposite position;
        // it must never open or increase exposure, and must never cross
        // through zero into the opposite direction. Enforced here against
        // the tracked position, before any venue sees the order.
        if order.reduce_only {
            let position = self
                .position_tracker
                .get_position(&order.exchange, order.symbol.clone())
                .await;
            validate_reduce_only_order(position.size, &order)?;
        }

        // Track order
        self.tracker.add_order(&order)?;

        journal.record(&order)?;
        // Keep the session blocked across every await until the outcome is
        // accounted for. Dropping a cancelled submission must not reopen it.
        journal.block();
        self.client_order_index
            .write()
            .insert(client_id.to_string(), order.clone());

        // Add to active orders
        {
            let mut active = self.active_orders.write();
            active.insert(order.id.clone(), order.clone());
        }

        // ── Persist the intent BEFORE any exchange I/O ──────────────────
        // If the process dies between venue acceptance and acknowledgment,
        // the persisted intent is what recovery (and duplicate detection)
        // finds. A persistence failure must fail closed: submitting with no
        // recovery identity is how duplicate orders happen.
        if let Err(e) = self.history.record_order(&order).await {
            error!(
                order_id = %order.id,
                error = %e,
                "Failed to persist order intent before submission — refusing to submit (fail-closed)"
            );
            order.status = OrderStatusEnum::Rejected;
            self.tracker.transition(
                &order.id,
                OrderStatusEnum::New,
                OrderStatusEnum::Rejected,
                Some(format!("Intent persistence failed: {e}")),
            )?;
            self.move_to_completed(&order);
            return Err(e);
        }

        // The backend was checked before claiming the intent.
        match router.place_order(&order).await {
            Ok((_exchange_name, exchange_order_id)) => {
                order.exchange_order_id = Some(exchange_order_id.clone());
                order.status = OrderStatusEnum::Submitted;

                self.tracker.transition(
                    &order.id,
                    OrderStatusEnum::New,
                    OrderStatusEnum::Submitted,
                    Some(format!("Exchange order ID: {}", exchange_order_id)),
                )?;

                // Update active orders
                {
                    let mut active = self.active_orders.write();
                    active.insert(order.id.clone(), order.clone());
                }

                info!(
                    order_id = %order.id,
                    exchange_order_id = %exchange_order_id,
                    "Order submitted to exchange"
                );

                // ── Paper backend: inject the simulated fill ────────
                // The paper venue fills market orders at placement time;
                // routing that fill through `handle_fill` (positions,
                // history, state transitions) is what makes a paper run
                // exercise the same lifecycle as a live one.
                // Persist Submitted before a synchronous fill writes Filled.
                if let Err(e) = self.history.record_order(&order).await {
                    journal.block();
                    return Err(e);
                }
                if let Some(paper) = router.paper().await
                    && let Some(fill) = paper.take_fill(&exchange_order_id)
                {
                    if let Err(e) = self.handle_fill_inner(&order.id, fill).await {
                        journal.block();
                        return Err(e);
                    }
                }
            }
            Err(e) => {
                error!(
                    order_id = %order.id,
                    error = %e,
                    "Failed to submit order to exchange"
                );
                order.status = OrderStatusEnum::Rejected;
                self.tracker.transition(
                    &order.id,
                    OrderStatusEnum::New,
                    OrderStatusEnum::Rejected,
                    Some(format!("Exchange error: {}", e)),
                )?;

                // Move to completed
                self.move_to_completed(&order);
                self.history.record_order(&order).await?;
                // The qualified paper venue rejects atomically, before
                // mutating its account. Other venue failures can be ambiguous.
                if order.exchange == "paper" && router.paper().await.is_some() {
                    journal.complete();
                }
                return Err(e);
            }
        }

        journal.complete();
        Ok(order.id.clone())
    }

    /// Cancel an order
    pub async fn cancel_order(&self, order_id: &str) -> Result<()> {
        let mut journal = self.journal.lock().await;
        info!(order_id = %order_id, "Cancelling order");

        // Get order from active orders
        let order = {
            let active = self.active_orders.read();
            active
                .get(order_id)
                .ok_or_else(|| ExecutionError::OrderNotFound(order_id.to_string()))?
                .clone()
        };

        // Check if order can be cancelled
        if !order.is_active() {
            warn!(
                order_id = %order_id,
                status = ?order.status,
                "Cannot cancel order in terminal state"
            );
            return Err(ExecutionError::InvalidOrderState(format!(
                "Order {} is not active (status: {:?})",
                order_id, order.status
            )));
        }

        // Cancellation or a dropped future must not reopen a session whose
        // venue outcome is unknown. Cancels remain available when blocked.
        let was_ready = journal.ensure_ready().is_ok();
        journal.block();
        // Transition to pending cancel
        self.tracker.transition(
            order_id,
            order.status,
            OrderStatusEnum::PendingCancel,
            Some("Cancel requested".to_string()),
        )?;

        // Cancel on exchange if router is available
        if let Some(router) = &self.exchange_router {
            if let Some(exchange_order_id) = &order.exchange_order_id {
                router
                    .cancel_order(&order.exchange, exchange_order_id)
                    .await?;
            }
        }

        // Transition to cancelled
        let mut cancelled_order = order.clone();
        cancelled_order.status = OrderStatusEnum::Cancelled;

        self.tracker.transition(
            order_id,
            OrderStatusEnum::PendingCancel,
            OrderStatusEnum::Cancelled,
            Some("Order cancelled".to_string()),
        )?;

        // Move to completed
        self.move_to_completed(&cancelled_order);

        // Persist
        self.history.record_order(&cancelled_order).await?;

        info!(order_id = %order_id, "Order cancelled successfully");

        if was_ready {
            journal.complete();
        }
        Ok(())
    }

    /// Handle a fill for an order
    pub async fn handle_fill(&self, order_id: &str, fill: Fill) -> Result<()> {
        let mut journal = self.journal.lock().await;
        let was_ready = journal.ensure_ready().is_ok();
        journal.block();
        let result = self.handle_fill_inner(order_id, fill).await;
        if was_ready && result.is_ok() {
            journal.complete();
        }
        result
    }

    async fn handle_fill_inner(&self, order_id: &str, fill: Fill) -> Result<()> {
        info!(
            order_id = %order_id,
            fill_id = %fill.id,
            quantity = %fill.quantity,
            price = %fill.price,
            "Processing fill"
        );

        let mut order = self.get_order(order_id)?;
        if let Some(existing) = order.fills.iter().find(|existing| existing.id == fill.id) {
            if existing.order_id == fill.order_id
                && existing.side == fill.side
                && existing.quantity == fill.quantity
                && existing.price == fill.price
                && existing.fee == fill.fee
                && existing.fee_currency == fill.fee_currency
            {
                return Ok(());
            }
            return Err(ExecutionError::Validation(
                "fill ID reused with different contents".into(),
            ));
        }

        if fill.order_id != order.id
            || fill.side != order.side
            || fill.quantity <= Decimal::ZERO
            || fill.price <= Decimal::ZERO
            || fill.quantity > order.remaining_quantity
        {
            return Err(ExecutionError::Validation(
                "fill does not match the order or remaining quantity".into(),
            ));
        }
        let old_status = order.status;

        // Add fill to order
        order.add_fill(fill.clone());

        // Update position tracker
        self.position_tracker
            .apply_fill(
                &order.exchange,
                order.symbol.clone(),
                order.side,
                fill.quantity,
                fill.price,
            )
            .await?;

        // Determine new status
        let new_status = order.status;

        // Track state transition
        if old_status != new_status {
            self.tracker.transition(
                order_id,
                old_status,
                new_status,
                Some(format!("Fill: {} @ {}", fill.quantity, fill.price)),
            )?;
        }

        // Update active orders or move to completed
        if order.is_terminal() {
            self.move_to_completed(&order);
            info!(
                order_id = %order_id,
                status = ?order.status,
                "Order completed"
            );
        } else {
            let mut active = self.active_orders.write();
            active.insert(order_id.to_string(), order.clone());
        }

        // Persist order and fill
        self.history.record_order(&order).await?;
        self.history.record_fill(&fill).await?;

        Ok(())
    }

    /// Get order by ID
    pub fn get_order(&self, order_id: &str) -> Result<Order> {
        // Check active orders first
        {
            let active = self.active_orders.read();
            if let Some(order) = active.get(order_id) {
                return Ok(order.clone());
            }
        }

        // Check completed orders
        {
            let completed = self.completed_orders.read();
            if let Some(order) = completed.get(order_id) {
                return Ok(order.clone());
            }
        }

        Err(ExecutionError::OrderNotFound(order_id.to_string()))
    }

    /// Get all active orders
    pub fn get_active_orders(&self) -> Vec<Order> {
        let active = self.active_orders.read();
        active.values().cloned().collect()
    }

    /// Get all positions across all exchanges
    pub async fn get_all_positions(&self) -> Vec<Position> {
        self.position_tracker.get_all_positions().await
    }

    /// Query actual venue collateral, never infer cash from position notional.
    pub async fn get_balance(&self, exchange: &str) -> Result<crate::exchanges::Balance> {
        let router = self
            .exchange_router
            .as_ref()
            .ok_or_else(|| ExecutionError::NoBackend("no execution backend configured".into()))?;
        router.get_exchange(exchange).await?.get_balance().await
    }

    /// Get positions for a specific exchange
    pub async fn get_positions_by_exchange(&self, exchange: &str) -> Vec<Position> {
        self.position_tracker
            .get_positions_by_exchange(exchange)
            .await
    }

    /// Get position for a specific symbol on an exchange
    pub async fn get_position(&self, exchange: &str, symbol: &str) -> Position {
        self.position_tracker
            .get_position(exchange, symbol.to_string())
            .await
    }

    /// Update mark price for position P&L calculation
    pub async fn update_mark_price(
        &self,
        exchange: &str,
        symbol: &str,
        mark_price: Decimal,
    ) -> Result<()> {
        self.position_tracker
            .update_mark_price(exchange, symbol.to_string(), mark_price)
            .await
            .map_err(|e| ExecutionError::Internal(e.to_string()))
    }

    /// Get position statistics
    pub async fn get_position_stats(&self) -> crate::positions::PositionStats {
        self.position_tracker.get_stats().await
    }

    /// Get order history for a symbol
    pub async fn get_order_history(&self, symbol: &str, limit: usize) -> Result<Vec<Order>> {
        self.history.get_orders_by_symbol(symbol, limit).await
    }

    /// Get order state history
    pub fn get_order_state_history(&self, order_id: &str) -> Result<Vec<OrderStateTransition>> {
        self.tracker.get_state_history(order_id)
    }

    /// Get statistics
    pub fn get_statistics(&self) -> OrderStatistics {
        let active = self.active_orders.read();
        let completed = self.completed_orders.read();

        OrderStatistics {
            active_orders: active.len(),
            completed_orders: completed.len(),
            total_orders_tracked: self.tracker.total_orders(),
        }
    }

    /// Move order from active to completed cache
    fn move_to_completed(&self, order: &Order) {
        // Remove from active
        {
            let mut active = self.active_orders.write();
            active.remove(&order.id);
        }

        // Add to completed
        {
            let mut completed = self.completed_orders.write();

            // Evict oldest if cache is full
            if completed.len() >= self.max_completed_cache {
                // Simple eviction: remove first entry
                if let Some(key) = completed.keys().next().cloned() {
                    completed.remove(&key);
                }
            }

            completed.insert(order.id.clone(), order.clone());
        }
    }

    /// Reconcile orders with exchange
    /// This is useful for recovering from crashes or network issues
    pub async fn reconcile_orders(&self) -> Result<usize> {
        info!("Starting order reconciliation");

        let mut reconciled = 0;
        let mut fills_processed = 0;

        if let Some(router) = &self.exchange_router {
            let active_orders = self.get_active_orders();

            for order in active_orders {
                if let Some(exchange_order_id) = &order.exchange_order_id {
                    match router
                        .get_order_status(&order.exchange, exchange_order_id)
                        .await
                    {
                        Ok(status_response) => {
                            // Check if status changed or there are new fills
                            let status_changed = status_response.status != order.status;
                            let has_new_fills =
                                status_response.filled_quantity > order.filled_quantity;

                            if status_changed || has_new_fills {
                                debug!(
                                    order_id = %order.id,
                                    old_status = ?order.status,
                                    new_status = ?status_response.status,
                                    old_filled = %order.filled_quantity,
                                    new_filled = %status_response.filled_quantity,
                                    "Reconciling order"
                                );

                                // Process any fills from the exchange response
                                for fill in &status_response.fills {
                                    // Check if we've already processed this fill
                                    let fill_already_processed =
                                        order.fills.iter().any(|f| f.id == fill.id);

                                    if !fill_already_processed {
                                        info!(
                                            order_id = %order.id,
                                            fill_id = %fill.id,
                                            quantity = %fill.quantity,
                                            price = %fill.price,
                                            "Processing missed fill during reconciliation"
                                        );

                                        // Handle the fill through the normal flow
                                        match self.handle_fill(&order.id, fill.clone()).await {
                                            Err(e) => {
                                                warn!(
                                                    order_id = %order.id,
                                                    fill_id = %fill.id,
                                                    error = %e,
                                                    "Failed to process fill during reconciliation"
                                                );
                                            }
                                            _ => {
                                                fills_processed += 1;
                                            }
                                        }
                                    }
                                }

                                // If no fills but status changed, update the order directly
                                if status_response.fills.is_empty() && status_changed {
                                    let mut active = self.active_orders.write();
                                    if let Some(mut_order) = active.get_mut(&order.id) {
                                        let old_status = mut_order.status;
                                        mut_order.status = status_response.status;
                                        mut_order.updated_at = chrono::Utc::now();

                                        // Track state transition
                                        if let Err(e) = self.tracker.transition(
                                            &order.id,
                                            old_status,
                                            status_response.status,
                                            Some("Reconciled from exchange".to_string()),
                                        ) {
                                            warn!(
                                                order_id = %order.id,
                                                error = %e,
                                                "Failed to track reconciliation transition"
                                            );
                                        }

                                        // Move to completed if terminal
                                        if mut_order.is_terminal() {
                                            let completed_order = mut_order.clone();
                                            drop(active);
                                            self.move_to_completed(&completed_order);
                                        }
                                    }
                                }

                                reconciled += 1;
                            }
                        }
                        Err(e) => {
                            warn!(
                                order_id = %order.id,
                                exchange_order_id = %exchange_order_id,
                                error = %e,
                                "Failed to reconcile order"
                            );
                        }
                    }
                }
            }
        }

        info!(
            reconciled_orders = reconciled,
            fills_processed = fills_processed,
            "Order reconciliation complete"
        );

        Ok(reconciled)
    }
}

/// Order management statistics
#[derive(Debug, Clone)]
pub struct OrderStatistics {
    pub active_orders: usize,
    pub completed_orders: usize,
    pub total_orders_tracked: usize,
}

/// Enforce a reduce-only order against the tracked position size.
///
/// Rules (pure function, no I/O):
/// - a reduce-only order with no opposing position is rejected;
/// - the order must trade on the side that closes the position;
/// - the quantity may not exceed the absolute position size, so the
///   order can never cross through zero into the opposite direction.
///
/// Returns the effective quantity (order quantity, since anything larger
/// is rejected outright).
pub(crate) fn validate_reduce_only_order(position_size: Decimal, order: &Order) -> Result<()> {
    if position_size.is_zero() {
        return Err(ExecutionError::Validation(format!(
            "reduce-only order rejected: no open position on {} / {}",
            order.exchange, order.symbol
        )));
    }

    // Positive size = long → close with a Sell; negative = short → Buy.
    let closing_side = if position_size.is_sign_positive() {
        crate::types::OrderSide::Sell
    } else {
        crate::types::OrderSide::Buy
    };

    if order.side != closing_side {
        return Err(ExecutionError::Validation(format!(
            "reduce-only order rejected: side {side} would not reduce the {direction} position \
             on {} / {}",
            order.exchange,
            order.symbol,
            side = order.side,
            direction = if position_size.is_sign_positive() {
                "long"
            } else {
                "short"
            },
        )));
    }

    let abs_position = position_size.abs();
    if order.quantity > abs_position {
        return Err(ExecutionError::Validation(format!(
            "reduce-only order rejected: quantity {qty} exceeds position size {pos} on {} / {}; \
             reducing may never open the opposite side",
            order.exchange,
            order.symbol,
            qty = order.quantity,
            pos = abs_position,
        )));
    }

    Ok(())
}

/// Evaluate the kill-switch order gate for an order.
///
/// Returns `Err(ExecutionError::KillSwitchActive)` when a gate is configured
/// and reports blocked. This is the execution service's defense-in-depth
/// guard — [`OrderManager::submit_order`] calls it before validation and any
/// exchange I/O, so a blocked gate rejects the order outright. Kept as a pure
/// fn (no I/O) so the safety invariant is unit-testable without QuestDB/Redis.
fn evaluate_order_gate(gate: Option<&Arc<dyn OrderGate>>, order: &Order) -> Result<()> {
    if let Some(gate) = gate {
        if gate.is_blocked() {
            error!(
                order_id = %order.id,
                symbol = %order.symbol,
                side = ?order.side,
                "🚨 ORDER BLOCKED BY KILL SWITCH"
            );
            return Err(ExecutionError::KillSwitchActive(
                gate.block_reason().to_string(),
            ));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    // A disposable TCP sink exercises the actual ILP writes, without claiming
    // to test a QuestDB commit acknowledgment (the TCP protocol has none).
    async fn session() -> (
        OrderManager,
        Arc<crate::exchanges::paper::PaperExchange>,
        std::path::PathBuf,
        tokio::task::JoinHandle<()>,
    ) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let host = listener.local_addr().unwrap().to_string();
        let sink = tokio::spawn(async move {
            while let Ok((mut stream, _)) = listener.accept().await {
                tokio::spawn(async move {
                    let _ = tokio::io::copy(&mut stream, &mut tokio::io::sink()).await;
                });
            }
        });
        let path = std::env::temp_dir().join(format!("janus-journal-{}", uuid::Uuid::new_v4()));
        let config = ValidationConfig {
            min_order_interval_ms: 0,
            ..ValidationConfig::default()
        };
        let mut manager = OrderManager::with_journal(host, config, &path)
            .await
            .unwrap();
        let paper = Arc::new(crate::exchanges::paper::PaperExchange::new(
            Default::default(),
        ));
        let mut router = ExchangeRouter::new();
        router.add_paper_exchange("paper", paper.clone()).await;
        manager.set_exchange_router(Arc::new(router));
        (manager, paper, path, sink)
    }

    #[tokio::test]
    async fn test_order_lifecycle() {
        use crate::exchanges::Exchange;
        use fks_proto::execution::{
            GetAccountRequest, SubmitSignalRequest, execution_service_server::ExecutionService,
        };
        use tonic::Request;
        let (manager, paper, path, sink) = session().await;
        assert!(
            journal::IntentJournal::open(&path).is_err(),
            "even an empty session has exactly one owner"
        );
        let manager = Arc::new(manager);
        let service = crate::api::grpc::ExecutionServiceImpl::new(manager.clone());
        let account = service
            .get_account(Request::new(GetAccountRequest::default()))
            .await
            .unwrap()
            .into_inner();
        assert_eq!(account.balance, 100_000.0);
        let mut order = gate_test_order();
        order.exchange = "paper".into();
        order.order_type = crate::types::OrderTypeEnum::Market;
        order.client_order_id = Some("lifecycle-intent".into());
        order.price = Some(Decimal::from(100));
        let request = SubmitSignalRequest {
            signal_id: order.signal_id.clone(),
            symbol: order.symbol.clone(),
            exchange: "paper".into(),
            side: fks_proto::common::Side::Buy as i32,
            order_type: fks_proto::common::OrderType::Market as i32,
            quantity: 1.0,
            price: Some(100.0),
            client_order_id: order.client_order_id.clone(),
            ..Default::default()
        };
        // Retry through the public service: each attempt creates a different
        // internal order ID, but both must return the single venue fill.
        let (first, second) = tokio::join!(
            service.submit_signal(Request::new(request.clone())),
            service.submit_signal(Request::new(request))
        );
        let first = first.unwrap().into_inner();
        let second = second.unwrap().into_inner();
        let id = first.internal_order_id;
        assert_eq!(second.internal_order_id, id);
        assert_eq!(first.order_id, second.order_id);
        assert_eq!(
            first.status,
            fks_proto::execution::OrderStatus::Filled as i32
        );
        let filled = manager.get_order(&id).unwrap();
        assert_eq!(filled.status, OrderStatusEnum::Filled);
        assert!(
            filled
                .exchange_order_id
                .as_ref()
                .unwrap()
                .starts_with("paper-")
        );
        assert_eq!(filled.fills.len(), 1);
        let account = service
            .get_account(Request::new(GetAccountRequest::default()))
            .await
            .unwrap()
            .into_inner();
        assert!((account.balance - 99_999.899_98).abs() < 1e-8);
        manager
            .handle_fill(&id, filled.fills[0].clone())
            .await
            .unwrap();
        assert_eq!(
            manager.get_position("paper", "BTCUSD").await.size,
            Decimal::ONE
        );
        assert_eq!(
            paper.get_positions(None).await.unwrap()[0].quantity,
            Decimal::ONE
        );
        let recorded: Order =
            serde_json::from_str(std::fs::read_to_string(&path).unwrap().trim()).unwrap();
        assert_eq!(recorded.client_order_id, order.client_order_id);
        let mut conflict = order.clone();
        conflict.price = Some(Decimal::from(110));
        assert!(manager.submit_order(conflict).await.is_err());
        assert!(
            journal::IntentJournal::open(&path).is_err(),
            "second owner must not acquire the session"
        );
        let mut close = order;
        close.id = uuid::Uuid::new_v4().to_string();
        close.client_order_id = Some("close-intent".into());
        close.side = crate::types::OrderSide::Sell;
        close.reduce_only = true;
        manager.submit_order(close).await.unwrap();
        assert_eq!(
            manager.get_position("paper", "BTCUSD").await.size,
            Decimal::ZERO
        );
        assert!(paper.get_positions(None).await.unwrap().is_empty());
        let mut resting = gate_test_order();
        resting.id = uuid::Uuid::new_v4().to_string();
        resting.exchange = "paper".into();
        resting.client_order_id = Some("cancel-intent".into());
        let resting_id = manager.submit_order(resting.clone()).await.unwrap();
        manager.cancel_order(&resting_id).await.unwrap();
        assert_eq!(
            manager.get_order(&resting_id).unwrap().status,
            OrderStatusEnum::Cancelled
        );
        assert!(
            manager.submit_order(resting.clone()).await.is_err(),
            "cancelled intent cannot be resurrected"
        );
        resting.id = uuid::Uuid::new_v4().to_string();
        resting.client_order_id = Some("new-limit-intent".into());
        manager.submit_order(resting).await.unwrap();
        drop(service);
        drop(manager);
        assert!(
            journal::IntentJournal::open(&path).is_err(),
            "restart must not silently reset an account with prior intents"
        );
        std::fs::remove_file(path).unwrap();
        sink.abort();
    }

    #[tokio::test]
    async fn submission_refuses_missing_backend_and_rejected_retry() {
        let (mut manager, _paper, path, sink) = session().await;
        let mut order = gate_test_order();
        order.exchange = "paper".into();
        order.client_order_id = Some("rejected-intent".into());
        let router = manager.exchange_router.take();
        assert!(matches!(
            manager.submit_order(order.clone()).await,
            Err(ExecutionError::NoBackend(_))
        ));
        assert_eq!(std::fs::metadata(&path).unwrap().len(), 0);
        manager.exchange_router = router;
        order.order_type = crate::types::OrderTypeEnum::StopMarket;
        order.stop_price = Some(Decimal::from(50000));
        assert!(manager.submit_order(order.clone()).await.is_err());
        assert!(manager.submit_order(order).await.is_err());
        drop(manager);
        std::fs::remove_file(path).unwrap();
        sink.abort();
    }

    #[tokio::test]
    async fn audit_failure_prevents_venue_submission() {
        use crate::exchanges::Exchange;
        let (manager, paper, path, sink) = session().await;
        sink.abort();
        let _ = sink.await; // close the listener before attempting persistence
        let mut order = gate_test_order();
        order.exchange = "paper".into();
        order.client_order_id = Some("audit-failure".into());
        order.order_type = crate::types::OrderTypeEnum::Market;
        order.price = Some(Decimal::from(100));
        assert!(matches!(
            manager.submit_order(order.clone()).await,
            Err(ExecutionError::Storage(_))
        ));
        assert!(manager.submit_order(order).await.is_err());
        assert!(paper.get_positions(None).await.unwrap().is_empty());
        assert_eq!(
            paper.get_balance().await.unwrap().total,
            Decimal::from(100_000)
        );
        assert!(std::fs::metadata(&path).unwrap().len() > 0);
        drop(manager);
        std::fs::remove_file(path).unwrap();
    }

    fn gate_test_order() -> Order {
        Order {
            id: "gate-test-1".to_string(),
            exchange_order_id: None,
            client_order_id: None,
            signal_id: "sig-1".to_string(),
            symbol: "BTCUSD".to_string(),
            exchange: "bybit".to_string(),
            side: crate::types::OrderSide::Buy,
            order_type: crate::types::OrderTypeEnum::Limit,
            quantity: Decimal::from(1),
            filled_quantity: Decimal::ZERO,
            remaining_quantity: Decimal::from(1),
            price: Some(Decimal::from(50000)),
            stop_price: None,
            average_fill_price: None,
            time_in_force: crate::types::TimeInForceEnum::Gtc,
            strategy: crate::types::ExecutionStrategyEnum::Immediate,
            status: OrderStatusEnum::New,
            fills: Vec::new(),
            created_at: chrono::Utc::now(),
            updated_at: chrono::Utc::now(),
            reduce_only: false,
            metadata: HashMap::new(),
        }
    }

    // Reduce-only enforcement: a reduce-only order may only shrink an
    // existing opposite position. Each rejection path below is a way an
    // unguarded reduce-only order could open or flip exposure.
    fn reduce_only_order(side: crate::types::OrderSide, quantity: Decimal) -> Order {
        let mut order = gate_test_order();
        order.side = side;
        order.quantity = quantity;
        order.reduce_only = true;
        order
    }

    #[test]
    fn reduce_only_rejected_with_no_position() {
        let err = validate_reduce_only_order(
            Decimal::ZERO,
            &reduce_only_order(crate::types::OrderSide::Sell, Decimal::ONE),
        )
        .expect_err("reduce-only with no position must be rejected");
        assert!(matches!(err, ExecutionError::Validation(_)));
    }

    #[test]
    fn reduce_only_rejected_on_wrong_side() {
        // Long position (positive size): closing side is Sell, so a Buy is rejected.
        let err = validate_reduce_only_order(
            Decimal::from(2),
            &reduce_only_order(crate::types::OrderSide::Buy, Decimal::ONE),
        )
        .expect_err("reduce-only buy against a long must be rejected");
        assert!(matches!(err, ExecutionError::Validation(_)));
    }

    #[test]
    fn reduce_only_rejected_when_larger_than_position() {
        // Selling more than the long holds would flip into a short.
        let err = validate_reduce_only_order(
            Decimal::from(2),
            &reduce_only_order(crate::types::OrderSide::Sell, Decimal::from(3)),
        )
        .expect_err("reduce-only larger than the position must be rejected");
        assert!(matches!(err, ExecutionError::Validation(_)));
    }

    #[test]
    fn reduce_only_allows_exact_reduction() {
        // Exact-size Sell closes the long without crossing zero.
        validate_reduce_only_order(
            Decimal::from(2),
            &reduce_only_order(crate::types::OrderSide::Sell, Decimal::from(2)),
        )
        .expect("exact reduce must be allowed");

        // Short position (negative size) closes with a Buy.
        validate_reduce_only_order(
            Decimal::from(-5),
            &reduce_only_order(crate::types::OrderSide::Buy, Decimal::from(5)),
        )
        .expect("exact short reduction must be allowed");
    }

    // The single most safety-critical invariant in the execution service: a
    // blocked kill-switch gate must reject an order outright, before any
    // validation or exchange I/O. Exercised with the in-memory AtomicOrderGate
    // (no Redis / QuestDB needed).
    #[test]
    fn blocked_gate_rejects_order() {
        let gate: Arc<dyn OrderGate> =
            Arc::new(crate::kill_switch_guard::AtomicOrderGate::new(true));
        let err = evaluate_order_gate(Some(&gate), &gate_test_order())
            .expect_err("a blocked gate must reject the order");
        assert!(matches!(err, ExecutionError::KillSwitchActive(_)));
    }

    #[test]
    fn open_gate_allows_order() {
        let gate: Arc<dyn OrderGate> =
            Arc::new(crate::kill_switch_guard::AtomicOrderGate::new(false));
        assert!(evaluate_order_gate(Some(&gate), &gate_test_order()).is_ok());
    }

    #[test]
    fn absent_gate_allows_order() {
        // No gate configured ⇒ no block. The gate is defense-in-depth, so its
        // absence must not itself reject orders.
        assert!(evaluate_order_gate(None, &gate_test_order()).is_ok());
    }
}
