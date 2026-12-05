#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod app;
mod client;
mod config;
mod graph_render;
mod harness_client;
mod markdown;
mod storage;
mod theme;

use std::cell::RefCell;
use std::rc::Rc;
use std::time::Duration;

use slint::{ComponentHandle, Timer, TimerMode};

use crate::app::{sync_ui, wire_callbacks, AppState};
use crate::theme::now_unix;

slint::include_modules!();

fn main() -> Result<(), slint::PlatformError> {
    let win = MainWindow::new()?;
    let state = Rc::new(RefCell::new(AppState::new()));

    {
        let mut s = state.borrow_mut();
        s.refresh_status_and_permissions();
        s.load_working_and_state();
        s.refresh_harness();
    }

    wire_callbacks(&win, state.clone());

    let poll_timer = Timer::default();
    let w_weak = win.as_weak();
    let st_poll = state.clone();
    poll_timer.start(TimerMode::Repeated, Duration::from_millis(40), move || {
        let Some(win) = w_weak.upgrade() else {
            return;
        };
        let mut s = st_poll.borrow_mut();

        // Sync session filter input live from Slint property
        let ui_filter = win.get_session_filter().to_string();
        let filter_changed = ui_filter != s.session_filter;
        if filter_changed {
            s.session_filter = ui_filter;
        }

        let mut changed = s.drain_events() || filter_changed;

        // Auto-rotate 3D graph when active & enabled
        if s.active_nav == 1 && s.memory_sub == 2 && win.get_graph_auto_rotate() && !s.graph.nodes.is_empty() {
            s.graph_rot_y += 0.015;
            changed = true;
        }

        // Periodic 5s status & permission poll
        let now = now_unix();
        if now.saturating_sub(s.last_poll_ts) >= 5 {
            s.refresh_status_and_permissions();
            if s.active_nav == 4 {
                s.refresh_harness();
            }
        }

        if changed {
            sync_ui(&win, &s);
        }
    });

    win.run()
}
