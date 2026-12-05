use std::cell::RefCell;
use std::rc::Rc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::Arc;
use std::thread;

use serde_json::{Map, Value};
use slint::{ComponentHandle, ModelRc, SharedString, VecModel, Weak};

use crate::client::{
    self, AyaStateData, CoreStatus, DiaryEntry, GrantItem, GraphData, PendingPermission,
    WorkingMemoryData,
};
use crate::config::AppConfig;
use crate::graph_render::{hit_test_graph, render_graph_image};
use crate::harness_client::{
    self, HarnessRunDetail, HarnessSnapshot,
};
use crate::markdown::parse_markdown_blocks;
use crate::storage::{load_state, save_state, ChatMessage, ChatSession, PersistedState};
use crate::theme::{format_clock, format_relative, format_uptime, now_unix};
use crate::{
    ChatMsgItem, ContextTurnItem, DiaryEntryItem, GrantUiItem, GraphNeighborItem, HarnessDiffFile,
    HarnessFeedItem, HarnessRunItem, MainWindow, PermissionItem, SessionItem, StateKvItem,
};

pub enum WorkerEvent {
    Status(CoreStatus),
    Permissions(Vec<PendingPermission>),
    PermissionDone(Result<(), String>),
    ChatDelta(String),
    ChatDone {
        session_id: String,
        fallback_model: String,
        result: Result<(String, String), String>,
    },
    Diary(Result<Vec<DiaryEntry>, String>),
    DiaryAction(Result<String, String>),
    AskResult(Result<(String, Vec<String>), String>),
    WorkingAndState(Result<(WorkingMemoryData, AyaStateData), String>),
    SaveWorkingResult(Result<(), String>),
    Graph(Result<GraphData, String>),
    TelegramOutput(Result<String, String>),
    TelegramAllowlist(Result<String, String>),
    InstantMemory(Result<String, String>),
    SystemPrompt(Result<String, String>),
    SystemPromptSaved(Result<String, String>),
    CommandOutput(Result<String, String>),
    VoiceResult(Result<String, String>),
    Grants(Result<Vec<GrantItem>, String>),
    HarnessSnapshot(HarnessSnapshot),
    HarnessRunStarted(Result<String, String>),
    HarnessRunDetail(Result<HarnessRunDetail, String>),
    HarnessFiles(Result<Vec<String>, String>),
    HarnessFileContent(String, Result<String, String>),
    HarnessTermOutput(Result<String, String>),
    HarnessGitAction(Result<(), String>),
}

pub struct AppState {
    pub cfg: AppConfig,
    pub persisted: PersistedState,

    pub active_nav: i32,
    pub memory_sub: i32,
    pub sidebar_open: bool,
    pub session_filter: String,
    pub renaming_session: Option<String>,
    pub confirm_delete_session: Option<String>,
    pub confirm_clear_chat: bool,

    pub status: CoreStatus,
    pub pending_permissions: Vec<PendingPermission>,
    pub last_poll_ts: u64,

    pub streaming_buffer: String,
    pub chat_busy: bool,
    pub chat_error: String,
    pub chat_cancel: Arc<AtomicBool>,
    pub editing_msg_idx: Option<usize>,
    pub copied_msg_idx: Option<(usize, u64)>,
    pub copied_code: Option<(i32, usize, u64)>,
    pub exported_ts: u64,

    // Memory & 3D
    pub diary_entries: Vec<DiaryEntry>,
    pub diary_filter: String,
    pub diary_type_filter: String,
    pub diary_from_search: bool,
    pub diary_busy: bool,
    pub diary_notice: String,
    pub confirm_delete_diary: Option<String>,
    pub ask_answer: String,
    pub ask_sources: Vec<String>,
    pub ask_busy: bool,

    pub wm_nickname: String,
    pub wm_location: String,
    pub wm_known_nicknames: String,
    pub wm_tasks: String,
    pub wm_goals: String,
    pub wm_last_updated: String,
    pub wm_recent_items: Vec<Value>,
    pub wm_recent_preview: String,
    pub wm_actions_preview: String,
    pub state_emotional_json: String,
    pub state_physical_json: String,
    pub state_emotional_list: Vec<(String, f64)>,
    pub state_physical_list: Vec<(String, f64)>,
    pub state_last_updated: String,
    pub show_raw_state_json: bool,
    pub wm_busy: bool,
    pub wm_notice: String,

    pub graph: GraphData,
    pub graph_filter: String,
    pub graph_type_filter: String,
    pub graph_rot_x: f32,
    pub graph_rot_y: f32,
    pub graph_scale: f32,
    pub graph_selected: Option<usize>,
    pub graph_busy: bool,

    // Telegram
    pub tg_output: String,
    pub tg_allowlist_items: Vec<String>,
    pub tg_instant_output: String,
    pub tg_busy: bool,

    // System & Voice
    pub system_prompt: String,
    pub system_prompt_notice: String,
    pub system_prompt_busy: bool,
    pub cli_output: String,
    pub cli_busy: bool,
    pub voice_output: String,
    pub voice_busy: bool,
    pub grants: Vec<GrantItem>,
    pub grants_busy: bool,
    pub grants_error: String,

    // Harness
    pub harness: HarnessSnapshot,
    pub harness_selected_run_id: String,
    pub harness_detail: Option<HarnessRunDetail>,
    pub harness_busy: bool,
    pub harness_error: String,
    pub harness_confirm_reject: Option<String>,
    pub harness_files: Vec<String>,
    pub harness_opened_path: String,
    pub harness_opened_content: String,
    pub harness_term_output: String,

    pub tx: Sender<WorkerEvent>,
    pub rx: Receiver<WorkerEvent>,
}

impl AppState {
    pub fn new() -> Self {
        let mut cfg = AppConfig::load();
        let persisted = load_state(&mut cfg);
        let (tx, rx) = mpsc::channel();
        Self {
            cfg,
            persisted,
            active_nav: 0,
            memory_sub: 0,
            sidebar_open: true,
            session_filter: String::new(),
            renaming_session: None,
            confirm_delete_session: None,
            confirm_clear_chat: false,
            status: CoreStatus::default(),
            pending_permissions: Vec::new(),
            last_poll_ts: 0,
            streaming_buffer: String::new(),
            chat_busy: false,
            chat_error: String::new(),
            chat_cancel: Arc::new(AtomicBool::new(false)),
            editing_msg_idx: None,
            copied_msg_idx: None,
            copied_code: None,
            exported_ts: 0,

            diary_entries: Vec::new(),
            diary_filter: String::new(),
            diary_type_filter: String::new(),
            diary_from_search: false,
            diary_busy: false,
            diary_notice: String::new(),
            confirm_delete_diary: None,
            ask_answer: String::new(),
            ask_sources: Vec::new(),
            ask_busy: false,

            wm_nickname: String::new(),
            wm_location: String::new(),
            wm_known_nicknames: String::new(),
            wm_tasks: String::new(),
            wm_goals: String::new(),
            wm_last_updated: String::new(),
            wm_recent_items: Vec::new(),
            wm_recent_preview: String::new(),
            wm_actions_preview: String::new(),
            state_emotional_json: "{}".into(),
            state_physical_json: "{}".into(),
            state_emotional_list: Vec::new(),
            state_physical_list: Vec::new(),
            state_last_updated: String::new(),
            show_raw_state_json: false,
            wm_busy: false,
            wm_notice: String::new(),

            graph: GraphData::default(),
            graph_filter: String::new(),
            graph_type_filter: String::new(),
            graph_rot_x: 0.4,
            graph_rot_y: 0.7,
            graph_scale: 1.0,
            graph_selected: None,
            graph_busy: false,

            tg_output: "Ready.".into(),
            tg_allowlist_items: Vec::new(),
            tg_instant_output: String::new(),
            tg_busy: false,

            system_prompt: String::new(),
            system_prompt_notice: String::new(),
            system_prompt_busy: false,
            cli_output: "Ready. Type /help for commands.".into(),
            cli_busy: false,
            voice_output: String::new(),
            voice_busy: false,
            grants: Vec::new(),
            grants_busy: false,
            grants_error: String::new(),

            harness: HarnessSnapshot::default(),
            harness_selected_run_id: String::new(),
            harness_detail: None,
            harness_busy: false,
            harness_error: String::new(),
            harness_confirm_reject: None,
            harness_files: Vec::new(),
            harness_opened_path: String::new(),
            harness_opened_content: String::new(),
            harness_term_output: String::new(),

            tx,
            rx,
        }
    }

    pub fn persist(&self) {
        save_state(&self.persisted, &self.cfg);
    }

    pub fn active_session(&self) -> &ChatSession {
        self.persisted
            .sessions
            .iter()
            .find(|s| s.id == self.persisted.active_id)
            .unwrap_or(&self.persisted.sessions[0])
    }

    pub fn active_session_mut(&mut self) -> &mut ChatSession {
        let active_id = self.persisted.active_id.clone();
        if let Some(pos) = self.persisted.sessions.iter().position(|s| s.id == active_id) {
            &mut self.persisted.sessions[pos]
        } else {
            &mut self.persisted.sessions[0]
        }
    }

    pub fn spawn_bg(&self, f: impl FnOnce(&AppConfig, &Sender<WorkerEvent>) + Send + 'static) {
        let cfg = self.cfg.clone();
        let tx = self.tx.clone();
        thread::spawn(move || f(&cfg, &tx));
    }

    pub fn refresh_status_and_permissions(&mut self) {
        self.last_poll_ts = now_unix();
        self.spawn_bg(|cfg, tx| {
            let status = client::fetch_status(cfg);
            let online = status.online;
            let _ = tx.send(WorkerEvent::Status(status));
            if online {
                let perms = client::fetch_pending_permissions(cfg);
                let _ = tx.send(WorkerEvent::Permissions(perms));
            }
        });
    }

    pub fn refresh_harness(&mut self) {
        let selected = self.harness_selected_run_id.clone();
        self.spawn_bg(move |cfg, tx| {
            let snap = harness_client::fetch_snapshot(cfg);
            let active_id = if !selected.is_empty() {
                selected
            } else {
                snap.runs.first().map(|r| r.id.clone()).unwrap_or_default()
            };
            let online = snap.online;
            let _ = tx.send(WorkerEvent::HarnessSnapshot(snap));
            if online && !active_id.is_empty() {
                let _ = tx.send(WorkerEvent::HarnessRunDetail(
                    harness_client::fetch_run_detail(cfg, &active_id),
                ));
            }
        });
    }

    pub fn create_new_session(&mut self) {
        if let Some(existing) = self
            .persisted
            .sessions
            .iter()
            .find(|s| s.messages.is_empty() && s.title == "New chat")
        {
            self.persisted.active_id = existing.id.clone();
            self.chat_error.clear();
            self.streaming_buffer.clear();
            self.editing_msg_idx = None;
            self.confirm_clear_chat = false;
            self.persist();
            return;
        }
        let seq = self.persisted.next_seq;
        self.persisted.next_seq += 1;
        let session = ChatSession::new(seq);
        let id = session.id.clone();
        self.persisted.sessions.insert(0, session);
        self.persisted.active_id = id;
        self.chat_error.clear();
        self.streaming_buffer.clear();
        self.editing_msg_idx = None;
        self.confirm_clear_chat = false;
        self.persist();
    }

    pub fn delete_session(&mut self, id: &str) {
        self.confirm_delete_session = None;
        self.editing_msg_idx = None;
        if self.persisted.sessions.len() <= 1 {
            self.persisted.sessions[0].messages.clear();
            self.persisted.sessions[0].title = "New chat".to_string();
            self.persist();
            return;
        }
        self.persisted.sessions.retain(|s| s.id != id);
        if self.persisted.active_id == id {
            self.persisted.active_id = self.persisted.sessions[0].id.clone();
        }
        self.persist();
    }

    pub fn send_message_text(&mut self, raw_text: &str) {
        let text = raw_text.trim().to_string();
        if text.is_empty() || self.chat_busy {
            return;
        }

        match text.as_str() {
            "/new" => {
                self.create_new_session();
                return;
            }
            "/clear" => {
                self.active_session_mut().messages.clear();
                self.confirm_clear_chat = false;
                self.editing_msg_idx = None;
                self.persist();
                return;
            }
            "/diary" => {
                self.active_nav = 1;
                self.memory_sub = 0;
                self.load_diary();
                return;
            }
            "/working" | "/state" => {
                self.active_nav = 1;
                self.memory_sub = 1;
                self.load_working_and_state();
                return;
            }
            "/graph" => {
                self.active_nav = 1;
                self.memory_sub = 2;
                self.load_graph();
                return;
            }
            "/telegram" => {
                self.active_nav = 2;
                return;
            }
            "/system" => {
                self.active_nav = 3;
                self.load_system_prompt();
                self.refresh_grants();
                return;
            }
            "/code" => {
                self.active_nav = 4;
                self.refresh_harness();
                return;
            }
            _ => {}
        }

        self.chat_error.clear();
        self.streaming_buffer.clear();
        self.editing_msg_idx = None;
        self.confirm_clear_chat = false;
        self.chat_cancel = Arc::new(AtomicBool::new(false));
        let cancel = self.chat_cancel.clone();

        let (context_id, model, session_id, history) = {
            let s = self.active_session_mut();
            s.messages.push(ChatMessage {
                role: "user".to_string(),
                content: text,
                timestamp: now_unix(),
                model: String::new(),
            });
            s.updated_at = now_unix();
            s.update_title_from_first_message();
            (
                s.context_id.clone(),
                s.model.clone(),
                s.id.clone(),
                s.messages.clone(),
            )
        };
        let fallback_model = if model.is_empty() {
            self.status.model.clone()
        } else {
            model.clone()
        };
        self.persist();
        self.chat_busy = true;

        self.spawn_bg(move |cfg, tx| {
            let result =
                client::send_chat(cfg, &context_id, &model, &history, &cancel, |delta| {
                    let _ = tx.send(WorkerEvent::ChatDelta(delta.to_string()));
                });
            let _ = tx.send(WorkerEvent::ChatDone {
                session_id,
                fallback_model,
                result,
            });
        });
    }

    pub fn load_diary(&mut self) {
        if self.diary_busy {
            return;
        }
        self.diary_busy = true;
        self.diary_from_search = false;
        self.spawn_bg(|cfg, tx| {
            let _ = tx.send(WorkerEvent::Diary(client::fetch_diary(cfg)));
        });
    }

    pub fn load_working_and_state(&mut self) {
        if self.wm_busy {
            return;
        }
        self.wm_busy = true;
        self.spawn_bg(|cfg, tx| {
            let _ = tx.send(WorkerEvent::WorkingAndState(
                client::fetch_working_and_state(cfg),
            ));
        });
    }

    pub fn load_graph(&mut self) {
        if self.graph_busy {
            return;
        }
        self.graph_busy = true;
        self.spawn_bg(|cfg, tx| {
            let _ = tx.send(WorkerEvent::Graph(client::fetch_graph(cfg)));
        });
    }

    pub fn load_system_prompt(&mut self) {
        if self.system_prompt_busy {
            return;
        }
        self.system_prompt_busy = true;
        self.spawn_bg(|cfg, tx| {
            let _ = tx.send(WorkerEvent::SystemPrompt(client::fetch_system_prompt(cfg)));
        });
    }

    pub fn refresh_grants(&mut self) {
        if self.grants_busy {
            return;
        }
        self.grants_busy = true;
        self.grants_error.clear();
        self.spawn_bg(|cfg, tx| {
            let _ = tx.send(WorkerEvent::Grants(client::fetch_grants(cfg)));
        });
    }

    pub fn sync_state_maps_from_json(&mut self) {
        if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&self.state_emotional_json) {
            let mut items: Vec<(String, f64)> = map
                .into_iter()
                .filter_map(|(k, v)| v.as_f64().map(|num| (k, num.clamp(0.0, 1.0))))
                .collect();
            items.sort_by(|a, b| a.0.cmp(&b.0));
            self.state_emotional_list = items;
        }
        if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(&self.state_physical_json) {
            let mut items: Vec<(String, f64)> = map
                .into_iter()
                .filter_map(|(k, v)| v.as_f64().map(|num| (k, num.clamp(0.0, 5.0))))
                .collect();
            items.sort_by(|a, b| a.0.cmp(&b.0));
            self.state_physical_list = items;
        }
    }

    pub fn sync_json_from_state_maps(&mut self) {
        let mut emo = Map::new();
        for (k, v) in &self.state_emotional_list {
            if let Some(num) = serde_json::Number::from_f64((v * 100.0).round() / 100.0) {
                emo.insert(k.clone(), Value::Number(num));
            }
        }
        self.state_emotional_json =
            serde_json::to_string_pretty(&Value::Object(emo)).unwrap_or_else(|_| "{}".into());

        let mut phy = Map::new();
        for (k, v) in &self.state_physical_list {
            if let Some(num) = serde_json::Number::from_f64((v * 100.0).round() / 100.0) {
                phy.insert(k.clone(), Value::Number(num));
            }
        }
        self.state_physical_json =
            serde_json::to_string_pretty(&Value::Object(phy)).unwrap_or_else(|_| "{}".into());
    }

    pub fn drain_events(&mut self) -> bool {
        let mut changed = false;
        while let Ok(ev) = self.rx.try_recv() {
            changed = true;
            match ev {
                WorkerEvent::Status(s) => self.status = s,
                WorkerEvent::Permissions(p) => self.pending_permissions = p,
                WorkerEvent::PermissionDone(res) => {
                    if let Err(err) = res {
                        self.chat_error = format!("Permission error: {err}");
                    }
                }
                WorkerEvent::ChatDelta(piece) => {
                    self.streaming_buffer.push_str(&piece);
                }
                WorkerEvent::ChatDone {
                    session_id,
                    fallback_model,
                    result,
                } => {
                    self.chat_busy = false;
                    match result {
                        Ok((reply, used_model)) => {
                            let content = if !self.streaming_buffer.is_empty() {
                                std::mem::take(&mut self.streaming_buffer)
                            } else {
                                reply
                            };
                            let final_model = if used_model.is_empty() {
                                fallback_model
                            } else {
                                used_model
                            };
                            if let Some(s) =
                                self.persisted.sessions.iter_mut().find(|x| x.id == session_id)
                            {
                                s.messages.push(ChatMessage {
                                    role: "assistant".to_string(),
                                    content,
                                    timestamp: now_unix(),
                                    model: final_model,
                                });
                                s.updated_at = now_unix();
                            }
                            self.persist();
                        }
                        Err(err) => {
                            self.streaming_buffer.clear();
                            if err != "Cancelled" {
                                self.chat_error = err;
                            }
                        }
                    }
                }
                WorkerEvent::Diary(res) => {
                    self.diary_busy = false;
                    match res {
                        Ok(list) => self.diary_entries = list,
                        Err(err) => self.diary_notice = format!("Error: {err}"),
                    }
                }
                WorkerEvent::DiaryAction(res) => {
                    self.diary_busy = false;
                    match res {
                        Ok(msg) => self.diary_notice = msg,
                        Err(err) => self.diary_notice = format!("Error: {err}"),
                    }
                }
                WorkerEvent::AskResult(res) => {
                    self.ask_busy = false;
                    match res {
                        Ok((ans, srcs)) => {
                            self.ask_answer = ans;
                            self.ask_sources = srcs;
                        }
                        Err(err) => {
                            self.ask_answer = format!("Error: {err}");
                            self.ask_sources.clear();
                        }
                    }
                }
                WorkerEvent::WorkingAndState(res) => {
                    self.wm_busy = false;
                    match res {
                        Ok((wm, st)) => {
                            self.wm_nickname = wm.user_nickname;
                            self.wm_location = wm.user_location;
                            self.wm_known_nicknames = wm.known_nicknames.join(", ");
                            self.wm_tasks = wm.tasks.join("\n");
                            self.wm_goals = wm.current_goals.join("\n");
                            self.wm_last_updated = wm.last_updated;
                            self.wm_recent_items = wm.recent_context.clone();
                            self.wm_recent_preview = serde_json::to_string_pretty(&wm.recent_context)
                                .unwrap_or_default();
                            self.wm_actions_preview =
                                serde_json::to_string_pretty(&wm.actions).unwrap_or_default();
                            self.state_emotional_json =
                                serde_json::to_string_pretty(&st.emotional_state)
                                    .unwrap_or_else(|_| "{}".into());
                            self.state_physical_json =
                                serde_json::to_string_pretty(&st.physical_state)
                                    .unwrap_or_else(|_| "{}".into());
                            self.state_last_updated = st.last_updated;
                            self.sync_state_maps_from_json();
                        }
                        Err(err) => self.wm_notice = format!("Error: {err}"),
                    }
                }
                WorkerEvent::SaveWorkingResult(res) => {
                    self.wm_busy = false;
                    self.wm_notice = match res {
                        Ok(()) => "Saved working memory & state.".to_string(),
                        Err(err) => format!("Save failed: {err}"),
                    };
                }
                WorkerEvent::Graph(res) => {
                    self.graph_busy = false;
                    if let Ok(data) = res {
                        self.graph_selected = None;
                        self.graph = data;
                    }
                }
                WorkerEvent::TelegramOutput(res) => {
                    self.tg_busy = false;
                    self.tg_output = match res {
                        Ok(out) => out,
                        Err(err) => format!("Error: {err}"),
                    };
                }
                WorkerEvent::TelegramAllowlist(res) => {
                    self.tg_busy = false;
                    match res {
                        Ok(out) => {
                            self.tg_output = out.clone();
                            if let Some(rest) = out.strip_prefix("Allowlist:") {
                                let trimmed = rest.trim();
                                if trimmed == "empty" || trimmed.is_empty() {
                                    self.tg_allowlist_items.clear();
                                } else {
                                    self.tg_allowlist_items = trimmed
                                        .split(',')
                                        .map(|s| s.trim().to_string())
                                        .filter(|s| !s.is_empty())
                                        .collect();
                                }
                            }
                        }
                        Err(err) => self.tg_output = format!("Error: {err}"),
                    }
                }
                WorkerEvent::InstantMemory(res) => {
                    self.tg_busy = false;
                    self.tg_instant_output = match res {
                        Ok(out) => out,
                        Err(err) => format!("Error: {err}"),
                    };
                }
                WorkerEvent::SystemPrompt(res) => {
                    self.system_prompt_busy = false;
                    match res {
                        Ok(text) => self.system_prompt = text,
                        Err(err) => self.system_prompt_notice = format!("Error: {err}"),
                    }
                }
                WorkerEvent::SystemPromptSaved(res) => {
                    self.system_prompt_busy = false;
                    self.system_prompt_notice = match res {
                        Ok(msg) => msg,
                        Err(err) => format!("Error: {err}"),
                    };
                }
                WorkerEvent::CommandOutput(res) => {
                    self.cli_busy = false;
                    self.cli_output = match res {
                        Ok(out) => out,
                        Err(err) => format!("Error: {err}"),
                    };
                }
                WorkerEvent::VoiceResult(res) => {
                    self.voice_busy = false;
                    self.voice_output = match res {
                        Ok(msg) => msg,
                        Err(err) => format!("Error: {err}"),
                    };
                }
                WorkerEvent::Grants(res) => {
                    self.grants_busy = false;
                    match res {
                        Ok(items) => self.grants = items,
                        Err(err) => self.grants_error = err,
                    }
                }
                WorkerEvent::HarnessSnapshot(snap) => {
                    if self.harness_selected_run_id.is_empty() {
                        if let Some(first) = snap.runs.first() {
                            self.harness_selected_run_id = first.id.clone();
                        }
                    }
                    self.harness = snap;
                }
                WorkerEvent::HarnessRunStarted(res) => {
                    self.harness_busy = false;
                    match res {
                        Ok(run_id) => {
                            self.harness_selected_run_id = run_id;
                            self.refresh_harness();
                        }
                        Err(err) => self.harness_error = err,
                    }
                }
                WorkerEvent::HarnessRunDetail(res) => {
                    self.harness_busy = false;
                    if let Ok(detail) = res {
                        self.harness_detail = Some(detail);
                    }
                }
                WorkerEvent::HarnessFiles(res) => {
                    if let Ok(files) = res {
                        self.harness_files = files;
                    }
                }
                WorkerEvent::HarnessFileContent(path, res) => {
                    self.harness_opened_path = path;
                    self.harness_opened_content = match res {
                        Ok(txt) => txt,
                        Err(err) => format!("Error: {err}"),
                    };
                }
                WorkerEvent::HarnessTermOutput(res) => {
                    self.harness_busy = false;
                    match res {
                        Ok(out) => self.harness_term_output.push_str(&out),
                        Err(err) => self.harness_term_output.push_str(&format!("\nError: {err}\n")),
                    }
                }
                WorkerEvent::HarnessGitAction(res) => {
                    self.harness_busy = false;
                    if let Err(err) = res {
                        self.harness_error = err;
                    } else {
                        self.refresh_harness();
                    }
                }
            }
        }
        changed
    }
}

pub fn copy_to_clipboard(text: &str) {
    if let Ok(mut cb) = arboard::Clipboard::new() {
        let _ = cb.set_text(text.to_string());
    }
}

pub fn sync_ui(win: &MainWindow, st: &AppState) {
    let now = now_unix();

    win.set_active_nav(st.active_nav);
    win.set_sidebar_open(st.sidebar_open);
    win.set_core_online(st.status.online);
    win.set_pending_perm_count(st.pending_permissions.len() as i32);

    let model_label = if !st.status.online {
        "Aya Offline".to_string()
    } else if st.status.model.is_empty() {
        "Aya Online".to_string()
    } else {
        st.status.model.clone()
    };
    win.set_active_model_label(model_label.into());

    // Sidebar sessions
    let needle = st.session_filter.trim().to_lowercase();
    let sessions: Vec<SessionItem> = st
        .persisted
        .sessions
        .iter()
        .filter(|s| {
            needle.is_empty()
                || s.title.to_lowercase().contains(&needle)
                || s.messages
                    .iter()
                    .any(|m| m.content.to_lowercase().contains(&needle))
        })
        .map(|s| SessionItem {
            id: s.id.clone().into(),
            title: s.title.clone().into(),
            msg_count: s.messages.len() as i32,
            age: format_relative(s.updated_at).into(),
            active: s.id == st.persisted.active_id && st.active_nav == 0,
            renaming: st.renaming_session.as_deref() == Some(s.id.as_str()),
            confirm_delete: st.confirm_delete_session.as_deref() == Some(s.id.as_str()),
        })
        .collect();
    win.set_sessions(ModelRc::new(VecModel::from(sessions)));

    // Chat header & status
    let active = st.active_session();
    win.set_session_title(active.title.clone().into());
    win.set_msg_count(active.messages.len() as i32);
    win.set_confirm_clear(st.confirm_clear_chat);
    win.set_exported_recent(now.saturating_sub(st.exported_ts) < 2);
    win.set_stream_mode(st.cfg.stream);
    win.set_api_url(st.cfg.api_url.clone().into());
    win.set_status_error(st.status.error.clone().into());
    win.set_diary_ok(st.status.diary_ok);
    win.set_vector_backend(st.status.vector_backend.clone().into());
    win.set_voice_configured(st.status.voice_configured);
    win.set_greeting_name(st.wm_nickname.trim().to_string().into());
    let repo_lbl = st
        .harness
        .repo_path
        .rsplit(['/', '\\'])
        .find(|s| !s.is_empty())
        .unwrap_or("Aya")
        .to_string();
    win.set_repo_label(repo_lbl.into());

    let auto_lbl = if st.status.model.is_empty() {
        "Auto (Aya Router)".to_string()
    } else {
        format!("Auto ({})", st.status.model)
    };
    let mut choices: Vec<SharedString> = vec![auto_lbl.into()];
    let mut sel_idx: i32 = 0;
    for (idx, m) in st.status.models.iter().enumerate() {
        choices.push(m.clone().into());
        if m == &active.model {
            sel_idx = (idx + 1) as i32;
        }
    }
    win.set_model_choices(ModelRc::new(VecModel::from(choices)));
    win.set_selected_model_idx(sel_idx);

    // Chat messages
    let total = active.messages.len();
    let msg_items: Vec<ChatMsgItem> = active
        .messages
        .iter()
        .enumerate()
        .map(|(idx, m)| {
            let copied = st
                .copied_msg_idx
                .map(|(ci, ts)| ci == idx && now.saturating_sub(ts) < 2)
                .unwrap_or(false);
            let copied_blk = st.copied_code.and_then(|(mi, bi, ts)| {
                if mi == idx as i32 && now.saturating_sub(ts) < 2 {
                    Some(bi)
                } else {
                    None
                }
            });
            let is_user = m.role == "user";
            let blocks = if is_user {
                Vec::new()
            } else {
                parse_markdown_blocks(&m.content, copied_blk)
            };
            ChatMsgItem {
                idx: idx as i32,
                is_user,
                content: m.content.clone().into(),
                clock: format_clock(m.timestamp).into(),
                model: m.model.clone().into(),
                copied,
                editing: st.editing_msg_idx == Some(idx),
                can_retry: !is_user && idx + 1 == total,
                blocks: ModelRc::new(VecModel::from(blocks)),
            }
        })
        .collect();
    win.set_messages(ModelRc::new(VecModel::from(msg_items)));

    win.set_chat_busy(st.chat_busy);
    win.set_chat_error(st.chat_error.clone().into());
    win.set_streaming_raw(st.streaming_buffer.clone().into());
    let stream_copied = st.copied_code.and_then(|(mi, bi, ts)| {
        if mi == -1 && now.saturating_sub(ts) < 2 {
            Some(bi)
        } else {
            None
        }
    });
    win.set_streaming_blocks(ModelRc::new(VecModel::from(parse_markdown_blocks(
        &st.streaming_buffer,
        stream_copied,
    ))));

    let perms: Vec<PermissionItem> = st
        .pending_permissions
        .iter()
        .map(|p| PermissionItem {
            permission_id: p.permission_id.clone().into(),
            run_id: p.run_id.clone().into(),
            tool: p.tool.clone().into(),
            capability: p.capability.clone().into(),
            reason: p.reason.clone().into(),
        })
        .collect();
    win.set_pending_permissions(ModelRc::new(VecModel::from(perms)));

    // Memory & Diary
    win.set_memory_sub_tab(st.memory_sub);
    win.set_ask_busy(st.ask_busy);
    win.set_ask_answer(st.ask_answer.clone().into());
    let srcs: Vec<SharedString> = st.ask_sources.iter().cloned().map(Into::into).collect();
    win.set_ask_sources(ModelRc::new(VecModel::from(srcs)));
    win.set_diary_busy(st.diary_busy);
    win.set_diary_notice(st.diary_notice.clone().into());
    win.set_diary_type_filter(st.diary_type_filter.clone().into());

    let d_needle = st.diary_filter.trim().to_lowercase();
    let diary_ui: Vec<DiaryEntryItem> = st
        .diary_entries
        .iter()
        .filter(|e| {
            (st.diary_type_filter.is_empty() || e.memory_type == st.diary_type_filter)
                && (d_needle.is_empty()
                    || e.text.to_lowercase().contains(&d_needle)
                    || e.memory_type.to_lowercase().contains(&d_needle)
                    || e.entry_id.to_lowercase().contains(&d_needle))
        })
        .map(|e| DiaryEntryItem {
            entry_id: e.entry_id.clone().into(),
            memory_type: e.memory_type.clone().into(),
            text: e.text.clone().into(),
            usage_count: e.usage_count as i32,
            score_text: if st.diary_from_search && e.score > 0.0 {
                format!("score {:.2}", e.score).into()
            } else {
                Default::default()
            },
            confirm_delete: st.confirm_delete_diary.as_deref() == Some(e.entry_id.as_str()),
        })
        .collect();
    win.set_diary_entries(ModelRc::new(VecModel::from(diary_ui)));

    // Working memory & state
    win.set_wm_busy(st.wm_busy);
    win.set_wm_notice(st.wm_notice.clone().into());
    win.set_wm_nickname(st.wm_nickname.clone().into());
    win.set_wm_known_nicknames(st.wm_known_nicknames.clone().into());
    win.set_wm_location(st.wm_location.clone().into());
    win.set_wm_tasks(st.wm_tasks.clone().into());
    win.set_wm_goals(st.wm_goals.clone().into());
    win.set_wm_last_updated(st.wm_last_updated.clone().into());
    win.set_state_last_updated(st.state_last_updated.clone().into());
    win.set_show_raw_state_json(st.show_raw_state_json);
    win.set_state_emotional_json(st.state_emotional_json.clone().into());
    win.set_state_physical_json(st.state_physical_json.clone().into());
    win.set_wm_recent_preview(st.wm_recent_preview.clone().into());
    win.set_wm_actions_preview(st.wm_actions_preview.clone().into());

    let emo_ui: Vec<StateKvItem> = st
        .state_emotional_list
        .iter()
        .map(|(k, v)| StateKvItem {
            key: k.clone().into(),
            value: *v as f32,
        })
        .collect();
    win.set_emotional_items(ModelRc::new(VecModel::from(emo_ui)));

    let phy_ui: Vec<StateKvItem> = st
        .state_physical_list
        .iter()
        .map(|(k, v)| StateKvItem {
            key: k.clone().into(),
            value: *v as f32,
        })
        .collect();
    win.set_physical_items(ModelRc::new(VecModel::from(phy_ui)));

    let turns: Vec<ContextTurnItem> = st
        .wm_recent_items
        .iter()
        .rev()
        .take(12)
        .map(|item| ContextTurnItem {
            role: item["role"].as_str().unwrap_or("turn").into(),
            source: item["source"].as_str().unwrap_or("").into(),
            timestamp: item["timestamp"].as_str().unwrap_or("").into(),
            content: item["content"].as_str().unwrap_or("").into(),
        })
        .collect();
    win.set_recent_turns(ModelRc::new(VecModel::from(turns)));

    // 3D Graph
    win.set_graph_busy(st.graph_busy);
    win.set_graph_type_filter(st.graph_type_filter.clone().into());
    win.set_graph_stats(
        format!("{} nodes · {} edges", st.graph.nodes.len(), st.graph.edges.len()).into(),
    );
    if st.active_nav == 1 && st.memory_sub == 2 {
        win.set_graph_image(render_graph_image(
            &st.graph,
            &st.graph_filter,
            &st.graph_type_filter,
            st.graph_rot_x,
            st.graph_rot_y,
            st.graph_scale,
            st.graph_selected,
        ));
    }
    if let Some(sel) = st.graph_selected {
        if let Some(node) = st.graph.nodes.get(sel) {
            win.set_has_selected_node(true);
            win.set_selected_node_kind(node.kind.clone().into());
            win.set_selected_node_id(node.id.clone().into());
            win.set_selected_node_text(node.text.clone().into());
            let mut nbs: Vec<GraphNeighborItem> = Vec::new();
            for &(a, b, _) in &st.graph.edges {
                let target = if a == sel && b != sel {
                    Some(b)
                } else if b == sel && a != sel {
                    Some(a)
                } else {
                    None
                };
                if let Some(ti) = target {
                    if !nbs.iter().any(|x| x.idx == ti as i32) {
                        if let Some(n_node) = st.graph.nodes.get(ti) {
                            let lbl = if !n_node.label.is_empty() {
                                n_node.label.as_str()
                            } else {
                                n_node.id.as_str()
                            };
                            nbs.push(GraphNeighborItem {
                                idx: ti as i32,
                                label: lbl.chars().take(24).collect::<String>().into(),
                            });
                            if nbs.len() >= 8 {
                                break;
                            }
                        }
                    }
                }
            }
            win.set_selected_neighbors(ModelRc::new(VecModel::from(nbs)));
        } else {
            win.set_has_selected_node(false);
        }
    } else {
        win.set_has_selected_node(false);
    }

    // Telegram
    win.set_tg_busy(st.tg_busy);
    win.set_tg_output(st.tg_output.clone().into());
    win.set_tg_instant_output(st.tg_instant_output.clone().into());
    let allow: Vec<SharedString> = st.tg_allowlist_items.iter().cloned().map(Into::into).collect();
    win.set_tg_allowlist(ModelRc::new(VecModel::from(allow)));

    // System
    win.set_core_status(st.status.status.clone().into());
    win.set_provider(st.status.provider.clone().into());
    win.set_model(st.status.model.clone().into());
    win.set_uptime_str(format_uptime(st.status.uptime_seconds).into());
    win.set_info_json(st.status.info_json.clone().into());
    win.set_system_prompt_busy(st.system_prompt_busy);
    win.set_system_prompt_notice(st.system_prompt_notice.clone().into());
    if !st.system_prompt.is_empty() && win.get_system_prompt().is_empty() {
        win.set_system_prompt(st.system_prompt.clone().into());
    }
    let prompt_txt = win.get_system_prompt();
    win.set_system_prompt_stats(
        format!(
            "{} chars · {} lines",
            prompt_txt.chars().count(),
            prompt_txt.lines().count()
        )
        .into(),
    );
    win.set_voice_endpoint(st.status.voice_endpoint.clone().into());
    win.set_voice_busy(st.voice_busy);
    win.set_voice_output(st.voice_output.clone().into());
    win.set_grants_busy(st.grants_busy);
    win.set_grants_error(st.grants_error.clone().into());
    let grants_ui: Vec<GrantUiItem> = st
        .grants
        .iter()
        .map(|g| GrantUiItem {
            id: g.id.clone().into(),
            tool: g.tool.clone().into(),
            capability: g.capability.clone().into(),
            scope: g.scope.clone().into(),
            pattern: g.pattern.clone().into(),
        })
        .collect();
    win.set_grants(ModelRc::new(VecModel::from(grants_ui)));
    win.set_cli_busy(st.cli_busy);
    win.set_cli_output(st.cli_output.clone().into());

    // Harness
    win.set_harness_online(st.harness.online);
    win.set_repo_branch(st.harness.branch.clone().into());
    win.set_repo_path(st.harness.repo_path.clone().into());
    win.set_harness_selected_run_id(st.harness_selected_run_id.clone().into());
    win.set_harness_busy(st.harness_busy);
    win.set_harness_error(st.harness_error.clone().into());

    let h_runs: Vec<HarnessRunItem> = st
        .harness
        .runs
        .iter()
        .map(|r| HarnessRunItem {
            id: r.id.clone().into(),
            task: if r.task.trim().is_empty() {
                "(untitled)".into()
            } else {
                r.task.clone().into()
            },
            status: r.status.clone().into(),
            age: format_relative(r.updated_at / 1000).into(),
            active: r.id == st.harness_selected_run_id,
        })
        .collect();
    win.set_harness_runs(ModelRc::new(VecModel::from(h_runs)));

    let h_diffs: Vec<HarnessDiffFile> = st
        .harness
        .diff_files
        .iter()
        .map(|(s, p)| HarnessDiffFile {
            status: s.clone().into(),
            path: p.clone().into(),
            confirm_reject: st.harness_confirm_reject.as_deref() == Some(p.as_str()),
        })
        .collect();
    win.set_harness_diff_files(ModelRc::new(VecModel::from(h_diffs)));
    win.set_harness_diff_text(st.harness.diff_text.clone().into());

    if let Some(detail) = &st.harness_detail {
        win.set_harness_selected_run_status(detail.run.status.clone().into());
        win.set_harness_run_active(
            detail.run.status == "running" || detail.run.status == "waiting_permission",
        );
        let mut feed: Vec<HarnessFeedItem> = Vec::new();
        for m in &detail.messages {
            if m.role == "system"
                || (m.role == "user" && m.content.starts_with("[Tool results]"))
            {
                continue;
            }
            let is_user = m.role == "user";
            feed.push(HarnessFeedItem {
                kind: if is_user { "user".into() } else { "assistant".into() },
                title: if is_user { "User".into() } else { "Harness Agent".into() },
                meta: format_clock(m.created_at / 1000).into(),
                body: m.content.clone().into(),
                tone: if is_user { "info".into() } else { "ok".into() },
            });
        }
        for tc in &detail.tool_calls {
            let ok = tc.status == "ok" || tc.status == "success";
            let body = if !tc.error.is_empty() {
                tc.error.clone()
            } else if !tc.result.is_empty() {
                tc.result.chars().take(800).collect()
            } else {
                serde_json::to_string_pretty(&tc.args).unwrap_or_default()
            };
            feed.push(HarnessFeedItem {
                kind: "tool".into(),
                title: format!("Tool: {}", tc.tool).into(),
                meta: format!(
                    "{} · {}ms",
                    tc.status,
                    tc.duration_ms.unwrap_or(0.0).round() as i64
                )
                .into(),
                body: body.into(),
                tone: if ok { "info".into() } else { "err".into() },
            });
        }
        if let Some(res) = &detail.run.result {
            if let Some(txt) = res.get("text").and_then(|v| v.as_str()).map(str::trim) {
                if !txt.is_empty() && !detail.messages.iter().any(|m| m.content.trim() == txt) {
                    feed.push(HarnessFeedItem {
                        kind: "assistant".into(),
                        title: "Result".into(),
                        meta: detail.run.status.clone().into(),
                        body: txt.into(),
                        tone: "ok".into(),
                    });
                }
            }
        }
        win.set_harness_feed(ModelRc::new(VecModel::from(feed)));
    } else {
        win.set_harness_selected_run_status(Default::default());
        win.set_harness_run_active(false);
        win.set_harness_feed(ModelRc::new(VecModel::from(Vec::new())));
    }

    let h_files: Vec<SharedString> = st.harness_files.iter().cloned().map(Into::into).collect();
    win.set_harness_file_results(ModelRc::new(VecModel::from(h_files)));
    win.set_harness_opened_file_path(st.harness_opened_path.clone().into());
    win.set_harness_opened_file_content(st.harness_opened_content.clone().into());
    win.set_harness_term_output(st.harness_term_output.clone().into());
}

pub fn wire_callbacks(win: &MainWindow, state: Rc<RefCell<AppState>>) {
    // Initialize input fields from persisted config
    {
        let st = state.borrow();
        win.set_sys_api_url(st.cfg.api_url.clone().into());
        win.set_sys_api_key(st.cfg.api_key.clone().into());
        win.set_sys_harness_url(st.cfg.harness_url.clone().into());
        sync_ui(win, &st);
    }

    let w_weak: Weak<MainWindow> = win.as_weak();

    // Helper macro-like closure builder isn't needed; clean explicit handlers:
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_new_chat(move || {
            let mut s = st.borrow_mut();
            s.create_new_session();
            s.active_nav = 0;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_toggle_sidebar(move || {
            let mut s = st.borrow_mut();
            s.sidebar_open = !s.sidebar_open;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_select_nav(move |idx| {
            let mut s = st.borrow_mut();
            s.active_nav = idx;
            match idx {
                1 => {
                    if s.memory_sub == 0 && s.diary_entries.is_empty() {
                        s.load_diary();
                    } else if s.memory_sub == 1 {
                        s.load_working_and_state();
                    } else if s.memory_sub == 2 && s.graph.nodes.is_empty() {
                        s.load_graph();
                    }
                }
                3 => {
                    if s.system_prompt.is_empty() {
                        s.load_system_prompt();
                    }
                    if s.grants.is_empty() && !s.grants_busy {
                        s.refresh_grants();
                    }
                }
                4 => {
                    s.refresh_harness();
                }
                _ => {}
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_select_session(move |id| {
            let mut s = st.borrow_mut();
            s.persisted.active_id = id.to_string();
            s.active_nav = 0;
            s.editing_msg_idx = None;
            s.confirm_delete_session = None;
            s.confirm_clear_chat = false;
            s.persist();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_start_rename(move |id, title| {
            let mut s = st.borrow_mut();
            s.renaming_session = Some(id.to_string());
            if let Some(win) = w.upgrade() {
                win.set_rename_buf(title);
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_commit_rename(move |id, new_title| {
            let mut s = st.borrow_mut();
            let cleaned = new_title.trim().to_string();
            if !cleaned.is_empty() {
                if let Some(sess) = s
                    .persisted
                    .sessions
                    .iter_mut()
                    .find(|x| x.id == id.as_str())
                {
                    sess.title = cleaned;
                }
                s.persist();
            }
            s.renaming_session = None;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_cancel_rename(move || {
            let mut s = st.borrow_mut();
            s.renaming_session = None;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_request_delete_session(move |id, cnt| {
            let mut s = st.borrow_mut();
            if cnt == 0 {
                s.delete_session(id.as_str());
            } else {
                s.confirm_delete_session = Some(id.to_string());
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_confirm_delete_session(move |id| {
            let mut s = st.borrow_mut();
            s.delete_session(id.as_str());
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_cancel_delete_session(move || {
            let mut s = st.borrow_mut();
            s.confirm_delete_session = None;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        win.on_refresh_status(move || {
            st.borrow_mut().refresh_status_and_permissions();
        });
    }

    // Chat callbacks
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_set_stream_mode(move |val| {
            let mut s = st.borrow_mut();
            s.cfg.stream = val;
            s.persist();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_model_changed(move |idx| {
            let mut s = st.borrow_mut();
            let chosen = if idx <= 0 {
                String::new()
            } else {
                s.status
                    .models
                    .get((idx - 1) as usize)
                    .cloned()
                    .unwrap_or_default()
            };
            s.active_session_mut().model = chosen;
            s.persist();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_export_markdown(move || {
            let mut s = st.borrow_mut();
            let md = s.active_session().export_markdown();
            copy_to_clipboard(&md);
            s.exported_ts = now_unix();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_request_clear(move || {
            let mut s = st.borrow_mut();
            s.confirm_clear_chat = true;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_confirm_clear_chat(move || {
            let mut s = st.borrow_mut();
            s.active_session_mut().messages.clear();
            s.confirm_clear_chat = false;
            s.editing_msg_idx = None;
            s.persist();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_cancel_clear_chat(move || {
            let mut s = st.borrow_mut();
            s.confirm_clear_chat = false;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_send_prompt(move |txt| {
            let mut s = st.borrow_mut();
            s.send_message_text(txt.as_str());
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        win.on_cancel_chat(move || {
            st.borrow().chat_cancel.store(true, Ordering::Relaxed);
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_copy_message(move |idx, content| {
            copy_to_clipboard(content.as_str());
            let mut s = st.borrow_mut();
            s.copied_msg_idx = Some((idx as usize, now_unix()));
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_copy_code_block(move |mi, bi, code| {
            copy_to_clipboard(code.as_str());
            let mut s = st.borrow_mut();
            s.copied_code = Some((mi, bi as usize, now_unix()));
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_start_edit_message(move |idx, content| {
            let mut s = st.borrow_mut();
            s.editing_msg_idx = Some(idx as usize);
            if let Some(win) = w.upgrade() {
                win.set_edit_msg_buf(content);
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_commit_edit_message(move |idx, new_txt| {
            let mut s = st.borrow_mut();
            let cleaned = new_txt.trim().to_string();
            if !cleaned.is_empty() && !s.chat_busy {
                {
                    let sess = s.active_session_mut();
                    let i = idx as usize;
                    if i < sess.messages.len() {
                        sess.messages.truncate(i);
                    }
                }
                s.editing_msg_idx = None;
                s.persist();
                s.send_message_text(&cleaned);
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_cancel_edit_message(move || {
            let mut s = st.borrow_mut();
            s.editing_msg_idx = None;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_delete_message(move |idx| {
            let mut s = st.borrow_mut();
            if !s.chat_busy {
                let i = idx as usize;
                let sess = s.active_session_mut();
                if i < sess.messages.len() {
                    sess.messages.remove(i);
                    sess.updated_at = now_unix();
                    s.persist();
                }
                s.editing_msg_idx = None;
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_retry_last(move || {
            let mut s = st.borrow_mut();
            if !s.chat_busy {
                let sess = s.active_session_mut();
                while sess
                    .messages
                    .last()
                    .map(|m| m.role == "assistant")
                    .unwrap_or(false)
                {
                    sess.messages.pop();
                }
                if let Some(last_user) = sess.messages.pop() {
                    s.persist();
                    s.send_message_text(&last_user.content);
                }
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_speak_message(move |txt| {
            let s = st.borrow();
            let text = txt.to_string();
            let voice = w
                .upgrade()
                .map(|win| win.get_voice_tts_name().to_string())
                .unwrap_or_default();
            s.spawn_bg(move |cfg, tx| {
                let res = client::voice_tts_save(cfg, &text, &voice)
                    .map(|p| format!("Played TTS: {}", p.display()));
                let _ = tx.send(WorkerEvent::VoiceResult(res));
            });
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_dismiss_error(move || {
            let mut s = st.borrow_mut();
            s.chat_error.clear();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_decide_permission(move |pid, dec, scope| {
            let mut s = st.borrow_mut();
            let pid_s = pid.to_string();
            let dec_s = dec.to_string();
            let scope_s = scope.to_string();
            s.pending_permissions.retain(|p| p.permission_id != pid_s);
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::PermissionDone(
                    client::submit_permission_decision(cfg, &pid_s, &dec_s, &scope_s),
                ));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    // Memory callbacks
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_switch_memory_sub(move |sub| {
            let mut s = st.borrow_mut();
            s.memory_sub = sub;
            if sub == 0 && s.diary_entries.is_empty() {
                s.load_diary();
            } else if sub == 1 {
                s.load_working_and_state();
            } else if sub == 2 && s.graph.nodes.is_empty() {
                s.load_graph();
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_ask_memory(move |q| {
            let query = q.trim().to_string();
            let mut s = st.borrow_mut();
            if query.is_empty() || s.ask_busy {
                return;
            }
            s.ask_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::AskResult(client::ask_memory(cfg, &query)));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_save_diary(move |title, text, type_idx| {
            let body = text.trim().to_string();
            let mut s = st.borrow_mut();
            if body.is_empty() || s.diary_busy {
                return;
            }
            let t = if title.trim().is_empty() {
                "Note".to_string()
            } else {
                title.trim().to_string()
            };
            let mtype = match type_idx {
                1 => "episodic",
                2 => "reflection",
                3 => "dialogue",
                _ => "fact",
            }
            .to_string();
            s.diary_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let res = client::add_diary(cfg, &t, &body, &mtype)
                    .map(|id| format!("Saved entry {id}"));
                let _ = tx.send(WorkerEvent::DiaryAction(res));
                let _ = tx.send(WorkerEvent::Diary(client::fetch_diary(cfg)));
            });
            if let Some(win) = w.upgrade() {
                win.set_diary_new_title(Default::default());
                win.set_diary_new_text(Default::default());
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_sleep_memory(move || {
            let mut s = st.borrow_mut();
            if s.diary_busy {
                return;
            }
            s.diary_busy = true;
            s.spawn_bg(|cfg, tx| {
                let _ = tx.send(WorkerEvent::DiaryAction(client::sleep_memory(cfg)));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_wake_memory(move || {
            let mut s = st.borrow_mut();
            if s.diary_busy {
                return;
            }
            s.diary_busy = true;
            s.spawn_bg(|cfg, tx| {
                let _ = tx.send(WorkerEvent::DiaryAction(client::wake_memory(cfg)));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_rebuild_vectors(move || {
            let mut s = st.borrow_mut();
            if s.diary_busy {
                return;
            }
            s.diary_busy = true;
            s.spawn_bg(|cfg, tx| {
                let _ = tx.send(WorkerEvent::DiaryAction(client::rebuild_vectors(cfg)));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_dismiss_diary_notice(move || {
            let mut s = st.borrow_mut();
            s.diary_notice.clear();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_semantic_search_diary(move |q| {
            let query = q.trim().to_string();
            let mut s = st.borrow_mut();
            if query.is_empty() || s.diary_busy {
                return;
            }
            s.diary_busy = true;
            s.diary_from_search = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::Diary(client::search_diary(cfg, &query)));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_load_all_diary(move || {
            let mut s = st.borrow_mut();
            s.load_diary();
            if let Some(win) = w.upgrade() {
                win.set_diary_search_query(Default::default());
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_set_diary_type_filter(move |tf| {
            let mut s = st.borrow_mut();
            s.diary_type_filter = tf.to_string();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_diary_filter_changed(move |f| {
            let mut s = st.borrow_mut();
            s.diary_filter = f.to_string();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_request_delete_diary(move |id| {
            let mut s = st.borrow_mut();
            s.confirm_delete_diary = Some(id.to_string());
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_confirm_delete_diary(move |id| {
            let mut s = st.borrow_mut();
            s.confirm_delete_diary = None;
            s.diary_busy = true;
            let eid = id.to_string();
            s.spawn_bg(move |cfg, tx| {
                let res = client::delete_diary(cfg, &eid).map(|_| format!("Deleted {eid}"));
                let _ = tx.send(WorkerEvent::DiaryAction(res));
                let _ = tx.send(WorkerEvent::Diary(client::fetch_diary(cfg)));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_cancel_delete_diary(move || {
            let mut s = st.borrow_mut();
            s.confirm_delete_diary = None;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    // Working Memory & State callbacks
    {
        let st = state.clone();
        win.on_reload_working(move || {
            st.borrow_mut().load_working_and_state();
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_save_working(move || {
            let mut s = st.borrow_mut();
            if let Some(win) = w.upgrade() {
                s.wm_nickname = win.get_wm_nickname().to_string();
                s.wm_tasks = win.get_wm_tasks().to_string();
                s.wm_goals = win.get_wm_goals().to_string();
                if win.get_show_raw_state_json() {
                    s.state_emotional_json = win.get_state_emotional_json().to_string();
                    s.state_physical_json = win.get_state_physical_json().to_string();
                    s.sync_state_maps_from_json();
                } else {
                    s.sync_json_from_state_maps();
                }
            }
            let nick = s.wm_nickname.clone();
            let tasks: Vec<String> = s
                .wm_tasks
                .lines()
                .map(str::trim)
                .filter(|x| !x.is_empty())
                .map(str::to_string)
                .collect();
            let goals: Vec<String> = s
                .wm_goals
                .lines()
                .map(str::trim)
                .filter(|x| !x.is_empty())
                .map(str::to_string)
                .collect();
            let emo = serde_json::from_str(&s.state_emotional_json);
            let phy = serde_json::from_str(&s.state_physical_json);
            match (emo, phy) {
                (Ok(e_val), Ok(p_val)) => {
                    s.wm_busy = true;
                    s.spawn_bg(move |cfg, tx| {
                        let r1 = client::save_working_memory(cfg, &nick, tasks, goals);
                        let r2 = client::save_state(cfg, e_val, p_val);
                        let _ = tx.send(WorkerEvent::SaveWorkingResult(r1.and(r2)));
                    });
                }
                _ => s.wm_notice = "Invalid JSON in emotional/physical state.".into(),
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_toggle_raw_state(move || {
            let mut s = st.borrow_mut();
            if let Some(win) = w.upgrade() {
                if s.show_raw_state_json {
                    s.state_emotional_json = win.get_state_emotional_json().to_string();
                    s.state_physical_json = win.get_state_physical_json().to_string();
                    s.sync_state_maps_from_json();
                } else {
                    s.sync_json_from_state_maps();
                }
                s.show_raw_state_json = !s.show_raw_state_json;
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_update_emotion(move |idx, val| {
            let mut s = st.borrow_mut();
            if let Some(item) = s.state_emotional_list.get_mut(idx as usize) {
                item.1 = (val as f64).clamp(0.0, 1.0);
                s.sync_json_from_state_maps();
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_remove_emotion(move |idx| {
            let mut s = st.borrow_mut();
            let i = idx as usize;
            if i < s.state_emotional_list.len() {
                s.state_emotional_list.remove(i);
                s.sync_json_from_state_maps();
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_add_emotion(move |key| {
            let k = key.trim().to_string();
            let mut s = st.borrow_mut();
            if !k.is_empty() && !s.state_emotional_list.iter().any(|(x, _)| x == &k) {
                s.state_emotional_list.push((k, 0.5));
                s.sync_json_from_state_maps();
            }
            if let Some(win) = w.upgrade() {
                win.set_new_emo_key(Default::default());
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_update_physical(move |idx, val| {
            let mut s = st.borrow_mut();
            if let Some(item) = s.state_physical_list.get_mut(idx as usize) {
                item.1 = (val as f64).clamp(0.0, 5.0);
                s.sync_json_from_state_maps();
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_remove_physical(move |idx| {
            let mut s = st.borrow_mut();
            let i = idx as usize;
            if i < s.state_physical_list.len() {
                s.state_physical_list.remove(i);
                s.sync_json_from_state_maps();
            }
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_add_physical(move |key| {
            let k = key.trim().to_string();
            let mut s = st.borrow_mut();
            if !k.is_empty() && !s.state_physical_list.iter().any(|(x, _)| x == &k) {
                s.state_physical_list.push((k, 3.0));
                s.sync_json_from_state_maps();
            }
            if let Some(win) = w.upgrade() {
                win.set_new_phy_key(Default::default());
                sync_ui(&win, &s);
            }
        });
    }

    // 3D Graph callbacks
    {
        let st = state.clone();
        win.on_reload_graph(move || {
            st.borrow_mut().load_graph();
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_rebuild_graph(move || {
            let mut s = st.borrow_mut();
            if s.graph_busy {
                return;
            }
            s.graph_busy = true;
            s.spawn_bg(|cfg, tx| {
                let _ = client::rebuild_graph(cfg);
                let _ = tx.send(WorkerEvent::Graph(client::fetch_graph(cfg)));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_reset_graph_view(move || {
            let mut s = st.borrow_mut();
            s.graph_rot_x = 0.4;
            s.graph_rot_y = 0.7;
            s.graph_scale = 1.0;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_set_graph_type_filter(move |gf| {
            let mut s = st.borrow_mut();
            s.graph_type_filter = gf.to_string();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_graph_filter_changed(move |f| {
            let mut s = st.borrow_mut();
            s.graph_filter = f.to_string();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_graph_drag(move |dx, dy| {
            let mut s = st.borrow_mut();
            s.graph_rot_y += dx * 0.01;
            s.graph_rot_x += dy * 0.01;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_graph_zoom(move |delta| {
            let mut s = st.borrow_mut();
            let factor = if delta > 0.0 { 1.1 } else { 0.9 };
            s.graph_scale = (s.graph_scale * factor).clamp(0.25, 4.5);
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_graph_click(move |mx, my, vw, vh| {
            let mut s = st.borrow_mut();
            if let Some(hit) = hit_test_graph(
                &s.graph,
                &s.graph_filter,
                &s.graph_type_filter,
                s.graph_rot_x,
                s.graph_rot_y,
                s.graph_scale,
                mx,
                my,
                vw,
                vh,
            ) {
                s.graph_selected = Some(hit);
                if let Some(win) = w.upgrade() {
                    sync_ui(&win, &s);
                }
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_graph_hover(move |mx, my, vw, vh| {
            let s = st.borrow();
            let tip = hit_test_graph(
                &s.graph,
                &s.graph_filter,
                &s.graph_type_filter,
                s.graph_rot_x,
                s.graph_rot_y,
                s.graph_scale,
                mx,
                my,
                vw,
                vh,
            )
            .and_then(|idx| s.graph.nodes.get(idx))
            .map(|n| {
                if !n.text.is_empty() {
                    format!("[{}] {}", n.kind, n.text)
                } else if !n.label.is_empty() {
                    format!("[{}] {}", n.kind, n.label)
                } else {
                    n.id.clone()
                }
            })
            .unwrap_or_default();
            if let Some(win) = w.upgrade() {
                win.set_graph_hover_tip(tip.into());
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_select_graph_node(move |idx| {
            let mut s = st.borrow_mut();
            s.graph_selected = Some(idx as usize);
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_close_graph_node(move || {
            let mut s = st.borrow_mut();
            s.graph_selected = None;
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    // Telegram callbacks
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_sync_allowlist(move || {
            let mut s = st.borrow_mut();
            if s.tg_busy {
                return;
            }
            s.tg_busy = true;
            s.spawn_bg(|cfg, tx| {
                let _ = tx.send(WorkerEvent::TelegramAllowlist(client::run_command(
                    cfg,
                    "/allowlist",
                )));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    let send_tg = |st: &Rc<RefCell<AppState>>, w: &Weak<MainWindow>, cmd: String| {
        let mut s = st.borrow_mut();
        if s.tg_busy || cmd.trim().is_empty() {
            return;
        }
        let refresh = cmd.starts_with("/allow ") || cmd.starts_with("/deny ");
        s.tg_busy = true;
        s.spawn_bg(move |cfg, tx| {
            let _ = tx.send(WorkerEvent::TelegramOutput(client::run_command(cfg, &cmd)));
            if refresh {
                let _ = tx.send(WorkerEvent::TelegramAllowlist(client::run_command(
                    cfg,
                    "/allowlist",
                )));
            }
        });
        if let Some(win) = w.upgrade() {
            sync_ui(&win, &s);
        }
    };

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_run_tg_cmd(move |cmd| send_tg(&st, &w, cmd.to_string()));
    }
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_allow_target(move |t| {
            let clean = t.trim().to_string();
            if !clean.is_empty() {
                if let Some(win) = w.upgrade() {
                    win.set_tg_target_input(Default::default());
                }
                send_tg(&st, &w, format!("/allow {clean}"));
            }
        });
    }
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_deny_target(move |t| {
            let clean = t.trim().to_string();
            if !clean.is_empty() {
                if let Some(win) = w.upgrade() {
                    win.set_tg_target_input(Default::default());
                }
                send_tg(&st, &w, format!("/deny {clean}"));
            }
        });
    }
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_mute_minutes(move |m| {
            send_tg(&st, &w, format!("/mute {}", m.trim()));
        });
    }
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_submit_code(move |c| {
            let clean = c.trim().to_string();
            if !clean.is_empty() {
                if let Some(win) = w.upgrade() {
                    win.set_tg_code_input(Default::default());
                }
                send_tg(&st, &w, format!("/tgcode {clean}"));
            }
        });
    }
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_submit_pass(move |p| {
            let clean = p.trim().to_string();
            if !clean.is_empty() {
                if let Some(win) = w.upgrade() {
                    win.set_tg_pass_input(Default::default());
                }
                send_tg(&st, &w, format!("/tgpass {clean}"));
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_load_instant(move |target| {
            let mut s = st.borrow_mut();
            if s.tg_busy {
                return;
            }
            let t = target.trim().to_string();
            s.tg_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::InstantMemory(client::fetch_instant_memory(
                    cfg, &t,
                )));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_clear_instant(move |target| {
            let mut s = st.borrow_mut();
            if s.tg_busy {
                return;
            }
            let t = target.trim().to_string();
            s.tg_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::InstantMemory(client::clear_instant_memory(
                    cfg, &t,
                )));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    win.on_copy_text(|txt| copy_to_clipboard(txt.as_str()));

    // System callbacks
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_save_and_test(move || {
            let mut s = st.borrow_mut();
            if let Some(win) = w.upgrade() {
                s.cfg.api_url = win
                    .get_sys_api_url()
                    .trim()
                    .trim_end_matches('/')
                    .to_string();
                s.cfg.api_key = win.get_sys_api_key().trim().to_string();
                s.cfg.harness_url = win
                    .get_sys_harness_url()
                    .trim()
                    .trim_end_matches('/')
                    .to_string();
            }
            s.persist();
            s.refresh_status_and_permissions();
            s.refresh_grants();
            s.refresh_harness();
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_load_prompt(move || {
            let mut s = st.borrow_mut();
            s.load_system_prompt();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_save_prompt(move |p| {
            let mut s = st.borrow_mut();
            if s.system_prompt_busy {
                return;
            }
            s.system_prompt = p.to_string();
            let prompt = s.system_prompt.clone();
            s.system_prompt_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::SystemPromptSaved(client::save_system_prompt(
                    cfg, &prompt,
                )));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_speak_tts(move |txt, voice| {
            let mut s = st.borrow_mut();
            let t = txt.trim().to_string();
            let v = voice.trim().to_string();
            if t.is_empty() || s.voice_busy {
                return;
            }
            s.voice_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let res = client::voice_tts_save(cfg, &t, &v)
                    .map(|p| format!("Saved & opened TTS: {}", p.display()));
                let _ = tx.send(WorkerEvent::VoiceResult(res));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_generate_image(move |p| {
            let mut s = st.borrow_mut();
            let prompt = p.trim().to_string();
            if prompt.is_empty() || s.voice_busy {
                return;
            }
            s.voice_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::VoiceResult(client::voice_image(cfg, &prompt)));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_transcribe_audio(move |p| {
            let mut s = st.borrow_mut();
            let path = p.trim().to_string();
            if path.is_empty() || s.voice_busy {
                return;
            }
            s.voice_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::VoiceResult(client::voice_transcribe_file(
                    cfg, &path,
                )));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_refresh_grants(move || {
            let mut s = st.borrow_mut();
            s.refresh_grants();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_run_cli(move |cmd| {
            let mut s = st.borrow_mut();
            let trimmed = cmd.trim().to_string();
            if trimmed.is_empty() || s.cli_busy {
                return;
            }
            s.cli_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::CommandOutput(client::run_command(
                    cfg, &trimmed,
                )));
            });
            if let Some(win) = w.upgrade() {
                win.set_cli_input(Default::default());
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_clear_cli(move || {
            let mut s = st.borrow_mut();
            s.cli_output.clear();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    // Harness callbacks
    {
        let st = state.clone();
        win.on_refresh_harness(move || {
            st.borrow_mut().refresh_harness();
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_new_harness_run(move || {
            let mut s = st.borrow_mut();
            s.harness_selected_run_id.clear();
            s.harness_detail = None;
            s.harness_error.clear();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_select_harness_run(move |id| {
            let mut s = st.borrow_mut();
            s.harness_selected_run_id = id.to_string();
            s.harness_detail = None;
            let rid = id.to_string();
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::HarnessRunDetail(
                    harness_client::fetch_run_detail(cfg, &rid),
                ));
            });
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_send_harness_task(move |task, mode_idx, perm_idx| {
            let mut s = st.borrow_mut();
            let clean = task.trim().to_string();
            if clean.is_empty() || s.harness_busy {
                return;
            }
            s.harness_busy = true;
            s.harness_error.clear();
            let existing = if s.harness_selected_run_id.is_empty() {
                None
            } else {
                Some(s.harness_selected_run_id.clone())
            };
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::HarnessRunStarted(
                    harness_client::start_or_follow_run(
                        cfg,
                        existing.as_deref(),
                        &clean,
                        mode_idx,
                        perm_idx,
                    ),
                ));
            });
            if let Some(win) = w.upgrade() {
                win.set_harness_task_draft(Default::default());
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        win.on_break_harness_run(move |mode| {
            let s = st.borrow();
            let rid = s.harness_selected_run_id.clone();
            let m = mode.to_string();
            if !rid.is_empty() {
                s.spawn_bg(move |cfg, tx| {
                    let _ = tx.send(WorkerEvent::HarnessGitAction(harness_client::break_run(
                        cfg, &rid, &m,
                    )));
                });
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_switch_harness_sub(move |sub| {
            let mut s = st.borrow_mut();
            if sub == 2 && s.harness_files.is_empty() {
                s.spawn_bg(|cfg, tx| {
                    let _ = tx.send(WorkerEvent::HarnessFiles(harness_client::search_files(
                        cfg, "",
                    )));
                });
            } else if sub == 1 {
                s.refresh_harness();
            }
            if let Some(win) = w.upgrade() {
                win.set_harness_sub_tab(sub);
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        win.on_accept_harness_diff(move |path| {
            let mut s = st.borrow_mut();
            s.harness_confirm_reject = None;
            let p = path.to_string();
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::HarnessGitAction(harness_client::git_accept(
                    cfg,
                    Some(&p),
                )));
            });
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_reject_harness_diff(move |path| {
            let mut s = st.borrow_mut();
            let p = path.to_string();
            if s.harness_confirm_reject.as_deref() != Some(p.as_str()) {
                s.harness_confirm_reject = Some(p);
                if let Some(win) = w.upgrade() {
                    sync_ui(&win, &s);
                }
                return;
            }
            s.harness_confirm_reject = None;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::HarnessGitAction(harness_client::git_reject(
                    cfg, &p,
                )));
            });
        });
    }

    {
        let st = state.clone();
        win.on_accept_all_harness_diff(move || {
            let mut s = st.borrow_mut();
            s.harness_confirm_reject = None;
            s.spawn_bg(|cfg, tx| {
                let _ = tx.send(WorkerEvent::HarnessGitAction(harness_client::git_accept(
                    cfg, None,
                )));
            });
        });
    }

    {
        let st = state.clone();
        win.on_search_harness_files(move |q| {
            let query = q.to_string();
            st.borrow().spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::HarnessFiles(harness_client::search_files(
                    cfg, &query,
                )));
            });
        });
    }

    {
        let st = state.clone();
        win.on_open_harness_file(move |p| {
            let path = p.to_string();
            st.borrow().spawn_bg(move |cfg, tx| {
                let res = harness_client::read_file(cfg, &path);
                let _ = tx.send(WorkerEvent::HarnessFileContent(path, res));
            });
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_run_harness_terminal(move |cmd, wd| {
            let mut s = st.borrow_mut();
            let c = cmd.trim().to_string();
            let wdir = wd.trim().to_string();
            if c.is_empty() || s.harness_busy {
                return;
            }
            s.harness_busy = true;
            s.spawn_bg(move |cfg, tx| {
                let _ = tx.send(WorkerEvent::HarnessTermOutput(
                    harness_client::exec_terminal(cfg, &c, &wdir),
                ));
            });
            if let Some(win) = w.upgrade() {
                win.set_harness_term_cmd(Default::default());
                sync_ui(&win, &s);
            }
        });
    }

    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_clear_harness_terminal(move || {
            let mut s = st.borrow_mut();
            s.harness_term_output.clear();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }

    // Also update session_filter when edited in Slint
    {
        let st = state.clone();
        let w = w_weak.clone();
        win.on_session_filter_changed(move |f| {
            let mut s = st.borrow_mut();
            s.session_filter = f.to_string();
            if let Some(win) = w.upgrade() {
                sync_ui(&win, &s);
            }
        });
    }
}
