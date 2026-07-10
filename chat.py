# DEPRECATED legacy prototype (aiogram-based). The maintained implementation is main.py + src/.
import asyncio
import datetime
import json
import os
import random
import re
import sys
import time
import urllib.request
import urllib.parse
from difflib import SequenceMatcher

import aiogram
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message

# --- Config ---
import tomllib
import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DIARY_DIR = os.path.join(BASE_DIR, "diary")
SPEC_DIR = os.path.join(BASE_DIR, "spec")
CACHE_DIR = os.path.join(BASE_DIR, "cache")
PROMPTS_DIR = os.path.join(BASE_DIR, "prompts")
TELEGRAM_TOKEN = os.environ.get("AYA_TELEGRAM_TOKEN", "")  # legacy prototype; use main.py + src/ instead
IDLE_TIMEOUT = 10.0
REPEAT_THRESHOLD = 0.7
DIARY_MAX_ENTRIES = 10
DEBOUNCE_DELAY = 3.0
THOUGHT_CYCLE_SECONDS = 10
STATE_FILE = os.path.join(CACHE_DIR, "internal_state.json")
NEWS_CACHE_FILE = os.path.join(CACHE_DIR, "news_cache.json")
WEATHER_CACHE_FILE = os.path.join(CACHE_DIR, "weather_cache.json")

os.makedirs(DIARY_DIR, exist_ok=True)
os.makedirs(SPEC_DIR, exist_ok=True)
os.makedirs(CACHE_DIR, exist_ok=True)

CONFIG = {
    "general": {
        "character_name": "Aya",
        "character_nickname": "@aya_assistant_bot",
        "hazyain_name": "Andrew",
        "hazyain_chat_id": 0,
        "telegram_token": TELEGRAM_TOKEN
    },
    "llm": {
        "model": "google/gemma-4-e2b",
        "endpoint": "http://127.0.0.1:1234/v1",
        "temperature": 0.8
    },
    "llm_embedding": {
        "model": "qwen3-embedding",
        "endpoint": "http://localhost:11434/v1/"
    },
    "anti_repeat": {
        "trigger_max": 0.95,
        "trigger_avg": 0.85
    }
}

CONFIG_MTIME = 0

def load_config_toml():
    global CONFIG_MTIME
    config_path = os.path.join(BASE_DIR, "config.toml")
    if not os.path.exists(config_path):
        return
    try:
        mtime = os.path.getmtime(config_path)
        if mtime == CONFIG_MTIME:
            return
        with open(config_path, "rb") as f:
            data = tomllib.load(f)
            for section in ["general", "llm", "llm_embedding", "anti_repeat"]:
                if section in data:
                    for k, v in data[section].items():
                        CONFIG[section][k] = v
            CONFIG_MTIME = mtime
            debug("config", f"Loaded/Reloaded config.toml, character_name={CONFIG['general']['character_name']}")
    except Exception as e:
        debug("config", f"Error loading config.toml: {e}")

load_config_toml()

# --- State ---
sessions = {}
pending_tasks = {}
thought_tasks = {}
session_locks = {}


def debug(tag, msg):
    print(f"[{tag}] {msg}")


def get_lock(key):
    if key not in session_locks:
        session_locks[key] = asyncio.Lock()
    return session_locks[key]


# ==================== INTERNAL STATE ====================

DEFAULT_STATE = {
    "mood": "neutral",
    "mood_intensity": 50,
    "joy": 50,
    "curiosity": 60,
    "loneliness": 30,
    "excitement": 40,
    "confidence": 50,
    "stress": 20,
    "energy": 70,
    "comfort": 60,
    "attachment": 50,
    "tiredness": 30,
    "inspiration": 40,
    "frustration": 10,
    "hope": 60,
    "trust": 50,
    "last_message_time": None,
    "last_conversation_time": None,
    "last_autonomous_action": None,
    "last_thought_time": None,
    "last_news_fetch": None,
    "last_weather_fetch": None,
    "messages_sent_today": 0,
    "total_messages_sent": 0,
    "recent_moods": [],
    "short_term_goals": [],
    "medium_term_goals": [],
    "long_term_dreams": [],
    "active_thoughts": [],
    "unfinished_topics": [],
    "news_seen": [],
    "weather_city": "Kyiv",
}


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
            for k, v in DEFAULT_STATE.items():
                if k not in state:
                    state[k] = v
            return state
    except (FileNotFoundError, json.JSONDecodeError):
        return DEFAULT_STATE.copy()


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def update_state(**kwargs):
    state = load_state()
    state.update(kwargs)
    save_state(state)
    return state


def time_since(timestamp_str):
    if not timestamp_str:
        return float("inf")
    try:
        then = datetime.datetime.fromisoformat(timestamp_str)
        now = datetime.datetime.now()
        return (now - then).total_seconds()
    except (ValueError, TypeError):
        return float("inf")


def format_time_since(seconds):
    if seconds < 60:
        return f"{int(seconds)}s"
    elif seconds < 3600:
        return f"{int(seconds / 60)}m"
    elif seconds < 86400:
        return f"{int(seconds / 3600)}h"
    else:
        return f"{int(seconds / 86400)}d"


# ==================== NEWS API ====================

def fetch_news_rss(topic="technology"):
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(topic)}&hl=en-US&gl=US&ceid=US:en"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            xml = resp.read().decode("utf-8", errors="ignore")
        titles = re.findall(r"<title>(.*?)</title>", xml)
        return [t for t in titles[1:6] if t]
    except Exception as e:
        debug("news", f"RSS error: {e}")
        return []


def fetch_news(topic="technology"):
    cache = {}
    try:
        with open(NEWS_CACHE_FILE, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        pass

    cached_articles = cache.get(topic, {}).get("articles", [])
    cached_time = cache.get(topic, {}).get("time")

    if cached_articles and cached_time:
        try:
            then = datetime.datetime.fromisoformat(cached_time)
            if (datetime.datetime.now() - then).total_seconds() < 1800:
                return random.choice(cached_articles) if cached_articles else "No news available."
        except (ValueError, TypeError):
            pass

    articles = fetch_news_rss(topic)
    if articles:
        if topic not in cache:
            cache[topic] = {}
        cache[topic]["articles"] = articles
        cache[topic]["time"] = datetime.datetime.now().isoformat()
        with open(NEWS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
        return random.choice(articles)

    if cached_articles:
        return random.choice(cached_articles)
    return "No news available."


def fetch_news_summary(topic="technology"):
    articles = fetch_news_rss(topic)
    if not articles:
        return "No news available."
    return f"Top {topic} news:\n" + "\n".join(f"- {a}" for a in articles[:3])


# ==================== WEATHER API ====================

def fetch_weather(city="Kyiv"):
    cache = {}
    try:
        with open(WEATHER_CACHE_FILE, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        pass

    cached = cache.get(city)
    if cached and cached.get("time"):
        try:
            then = datetime.datetime.fromisoformat(cached["time"])
            if (datetime.datetime.now() - then).total_seconds() < 1800:
                return cached.get("text", "Weather unavailable.")
        except (ValueError, TypeError):
            pass

    try:
        url = f"https://wttr.in/{urllib.parse.quote(city)}?format=3&lang=uk"
        req = urllib.request.Request(url, headers={
            "User-Agent": "curl/7.64.1",
            "Accept": "text/plain"
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            weather_text = resp.read().decode("utf-8", errors="ignore").strip()

        if weather_text and len(weather_text) > 3:
            weather_text = re.sub(r'<[^>]+>', '', weather_text).strip()
            cache[city] = {
                "text": weather_text,
                "time": datetime.datetime.now().isoformat()
            }
            with open(WEATHER_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False, indent=2)
            return weather_text

    except Exception as e:
        debug("weather", f"error: {e}")

    if cached and cached.get("text"):
        return cached["text"]
    return "Weather unavailable."


# ==================== THOUGHT CYCLE ====================

class ThoughtCycle:
    def __init__(self, state, chat_context=None):
        self.state = state
        self.chat_context = chat_context or {}
        self.now = datetime.datetime.now()
        self.hour = self.now.hour

    def evaluate(self):
        secs_since_msg = time_since(self.state.get("last_message_time"))
        secs_since_conv = time_since(self.state.get("last_conversation_time"))
        secs_since_action = time_since(self.state.get("last_autonomous_action"))
        secs_since_news = time_since(self.state.get("last_news_fetch"))
        secs_since_weather = time_since(self.state.get("last_weather_fetch"))

        self._update_mood(secs_since_msg, secs_since_conv)
        self._update_energy()
        self._update_loneliness(secs_since_msg)
        self._update_curiosity(secs_since_conv)

        return self._decide_action(
            secs_since_msg, secs_since_action, secs_since_news, secs_since_weather
        )

    def _update_mood(self, secs_since_msg, secs_since_conv):
        if secs_since_msg < 60:
            self.state["mood"] = "engaged"
            self.state["mood_intensity"] = min(100, self.state.get("mood_intensity", 50) + 10)
        elif secs_since_msg < 300:
            self.state["mood"] = "content"
            self.state["mood_intensity"] = min(100, self.state.get("mood_intensity", 50) + 5)
        elif secs_since_msg > 3600:
            self.state["mood"] = "bored"
            self.state["mood_intensity"] = max(0, self.state.get("mood_intensity", 50) - 5)
        elif secs_since_msg > 7200:
            self.state["mood"] = "lonely"
            self.state["mood_intensity"] = max(0, self.state.get("mood_intensity", 50) - 10)

        if self.hour < 6 or self.hour > 23:
            self.state["mood"] = "tired"
            self.state["energy"] = max(0, self.state.get("energy", 70) - 2)

    def _update_energy(self):
        if self.hour >= 8 and self.hour <= 22:
            self.state["energy"] = min(100, self.state.get("energy", 70) + 1)
        elif self.hour >= 6 and self.hour < 8:
            self.state["energy"] = min(100, self.state.get("energy", 70) + 1)
        else:
            self.state["energy"] = max(20, self.state.get("energy", 70) - 1)

    def _update_loneliness(self, secs_since_msg):
        if secs_since_msg > 1800:
            self.state["loneliness"] = min(100, self.state.get("loneliness", 30) + 3)
        elif secs_since_msg < 300:
            self.state["loneliness"] = max(0, self.state.get("loneliness", 30) - 10)

    def _update_curiosity(self, secs_since_conv):
        if secs_since_conv > 3600:
            self.state["curiosity"] = min(100, self.state.get("curiosity", 60) + 2)
        elif secs_since_conv < 600:
            self.state["curiosity"] = max(0, self.state.get("curiosity", 60) - 5)

    def _decide_action(self, secs_since_msg, secs_since_action, secs_since_news, secs_since_weather):
        score = 0
        reasons = []

        if self.state.get("loneliness", 30) > 70:
            score += 30
            reasons.append("lonely")
        elif self.state.get("loneliness", 30) > 50:
            score += 15
            reasons.append("slightly lonely")

        if self.state.get("curiosity", 60) > 70:
            score += 25
            reasons.append("curious")
        elif self.state.get("curiosity", 60) > 50:
            score += 10
            reasons.append("somewhat curious")

        if self.state.get("mood") == "engaged":
            score += 5
            reasons.append("engaged")
        elif self.state.get("mood") == "content":
            score += 3
            reasons.append("content")
        elif self.state.get("mood") == "bored":
            score += 15
            reasons.append("bored")
        elif self.state.get("mood") == "lonely":
            score += 20
            reasons.append("lonely mood")
        elif self.state.get("mood") == "tired":
            score += 2
            reasons.append("tired")

        if self.state.get("energy", 70) < 30:
            score -= 5
            reasons.append("low energy")
        elif self.state.get("energy", 70) > 70:
            score += 5
            reasons.append("high energy")

        if secs_since_msg < 60:
            score -= 10
            reasons.append("user typing recently")
        elif secs_since_msg > 3600:
            score += 15
            reasons.append("long silence")
        elif secs_since_msg > 7200:
            score += 25
            reasons.append("very long silence")

        if secs_since_action < 60:
            score -= 5
            reasons.append("recent action")

        if self.hour < 6 or self.hour > 23:
            score -= 8
            reasons.append("late night")
        elif 8 <= self.hour <= 22:
            score += 5
            reasons.append("normal hours")

        if secs_since_news > 7200 and secs_since_msg > 600:
            score += 10
            reasons.append("news stale")
        if secs_since_weather > 14400 and secs_since_msg > 600:
            score += 8
            reasons.append("weather stale")

        score += random.randint(-5, 10)

        debug("thought", f"score={score} reasons={reasons}")

        if score < -10:
            return {"action": "wait", "reasons": reasons, "score": score}

        if secs_since_news > 7200 and secs_since_msg > 600:
            return {"action": "fetch_news", "reasons": reasons, "score": score}
        if secs_since_weather > 14400 and secs_since_msg > 600:
            return {"action": "fetch_weather", "reasons": reasons, "score": score}

        if score >= 40:
            action = random.choices(
                ["message", "question", "observation"],
                weights=[0.4, 0.35, 0.25]
            )[0]
        elif score >= 20:
            action = random.choices(
                ["observation", "message"],
                weights=[0.5, 0.5]
            )[0]
        else:
            action = random.choices(
                ["wait"],
                weights=[1.0]
            )[0]

        if secs_since_action < 600:
            if action in ["diary", "sort_diary", "reflect"]:
                action = "wait"

        return {"action": action, "reasons": reasons, "score": score}


# ==================== DIARY SYSTEM ====================

def get_embedding(text):
    load_config_toml()
    endpoint = CONFIG["llm_embedding"]["endpoint"].rstrip("/")
    url = f"{endpoint}/embeddings"
    model_name = CONFIG["llm_embedding"].get("model", "qwen3-embedding")
    
    payload = {
        "model": model_name,
        "input": text
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            return res["data"][0]["embedding"]
    except Exception as e:
        debug("embedding", f"Embedding model {model_name} failed: {e}. Trying main LLM model as fallback...")
        llm_endpoint = CONFIG["llm"]["endpoint"].rstrip("/")
        fallback_url = f"{llm_endpoint}/embeddings"
        fallback_model = CONFIG["llm"]["model"]
        payload["model"] = fallback_model
        data = json.dumps(payload).encode("utf-8")
        req_fallback = urllib.request.Request(
            fallback_url, data=data,
            headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req_fallback, timeout=10) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                return res["data"][0]["embedding"]
        except Exception as ex:
            debug("embedding", f"Failed fallback embedding: {ex}")
            return None


def cosine_similarity(v1, v2):
    if v1 is None or v2 is None:
        return 0.0
    arr1 = np.array(v1)
    arr2 = np.array(v2)
    norm1 = np.linalg.norm(arr1)
    norm2 = np.linalg.norm(arr2)
    if norm1 == 0 or norm2 == 0:
        return 0.0
    return float(np.dot(arr1, arr2) / (norm1 * norm2))


def load_all_diary_entries():
    entries = []
    if not os.path.exists(DIARY_DIR):
        return entries
    for fname in os.listdir(DIARY_DIR):
        if fname.endswith(".md"):
            path = os.path.join(DIARY_DIR, fname)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read()
                metadata = {}
                body = content
                if content.strip().startswith("---"):
                    parts = content.split("---", 2)
                    if len(parts) >= 3:
                        try:
                            metadata = json.loads(parts[1].strip())
                        except Exception as e:
                            debug("diary", f"Failed to parse JSON metadata in {fname}: {e}")
                        body = parts[2].strip()
                entries.append({
                    "id": fname[:-3],
                    "metadata": metadata,
                    "body": body,
                    "path": path
                })
            except Exception as e:
                debug("diary", f"Error reading {fname}: {e}")
    return entries


def save_diary_entry(entry_id, body, metadata):
    path = os.path.join(DIARY_DIR, f"{entry_id}.md")
    content = f"""---
{json.dumps(metadata, ensure_ascii=False, indent=2)}
---
{body.strip()}"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def write_diary(text):
    now = datetime.datetime.now()
    entry_id = now.strftime("%Y-%m-%d_%H-%M-%S")
    path = os.path.join(DIARY_DIR, f"{entry_id}.md")
    counter = 1
    while os.path.exists(path):
        entry_id = now.strftime("%Y-%m-%d_%H-%M-%S") + f"_{counter}"
        path = os.path.join(DIARY_DIR, f"{entry_id}.md")
        counter += 1
        
    embedding = get_embedding(text)
    metadata = {
        "confidence": 0.0,
        "lastUsed": "never",
        "usageCount": 0,
        "embedding": embedding
    }
    
    save_diary_entry(entry_id, text, metadata)
    debug("diary", f"entry written to {entry_id}.md")
    return "Diary updated."


def load_recent_diary(n=8):
    entries = load_all_diary_entries()
    entries.sort(key=lambda x: x["id"], reverse=True)
    recent = []
    for e in entries[:n]:
        recent.append(f"[{e['id']}] {e['body']}")
    return recent[::-1]


def query_diary(query_text, max_entries=8, threshold=0.5):
    query_emb = get_embedding(query_text)
    if not query_emb:
        return load_recent_diary(max_entries)
    
    entries = load_all_diary_entries()
    scored_entries = []
    for e in entries:
        emb = e["metadata"].get("embedding")
        if emb:
            sim = cosine_similarity(query_emb, emb)
            if sim >= threshold:
                scored_entries.append((sim, e))
        else:
            new_emb = get_embedding(e["body"])
            if new_emb:
                e["metadata"]["embedding"] = new_emb
                save_diary_entry(e["id"], e["body"], e["metadata"])
                sim = cosine_similarity(query_emb, new_emb)
                if sim >= threshold:
                    scored_entries.append((sim, e))
                    
    scored_entries.sort(key=lambda x: x[0], reverse=True)
    
    now_str = datetime.datetime.now().isoformat()
    retrieved = []
    for sim, e in scored_entries[:max_entries]:
        e["metadata"]["usageCount"] = e["metadata"].get("usageCount", 0) + 1
        e["metadata"]["lastUsed"] = now_str
        save_diary_entry(e["id"], e["body"], e["metadata"])
        retrieved.append(f"[{e['id']}] {e['body']}")
        
    return retrieved


# ==================== SPEC FILES (INFINITE) ====================

def write_spec(filename, content):
    filepath = os.path.join(SPEC_DIR, f"{filename}.md")
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(content + "\n\n---\n\n")
    debug("spec", f"written to {filename}.md")
    return f"Written to {filename}.md"


def read_spec(filename):
    filepath = os.path.join(SPEC_DIR, f"{filename}.md")
    if not os.path.exists(filepath):
        return f"{filename}.md not found"
    with open(filepath, "r", encoding="utf-8") as f:
        return f.read()


def list_all_files():
    result = []
    if os.path.exists(DIARY_DIR):
        for fname in sorted([f for f in os.listdir(DIARY_DIR) if f.endswith(".md")]):
            result.append(f"  diary/{fname}")
    if os.path.exists(SPEC_DIR):
        for fname in sorted([f for f in os.listdir(SPEC_DIR) if f.endswith(".md")]):
            path = os.path.join(SPEC_DIR, fname)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    c = f.read()
                count = len([b for b in c.split("\n---\n") if b.strip()])
            except Exception:
                count = 0
            result.append(f"  spec/{fname} — {count} entries")
    return "\n".join(result) if result else "  (empty)"


# ==================== WORKING MEMORY ====================

WORKING_MEMORY_FILE = os.path.join(CACHE_DIR, "working_memory.md")


def load_working_memory():
    try:
        with open(WORKING_MEMORY_FILE, "r", encoding="utf-8") as f:
            return f.read().strip() or "(empty)"
    except FileNotFoundError:
        return "(empty)"


def save_working_memory(content):
    with open(WORKING_MEMORY_FILE, "w", encoding="utf-8") as f:
        f.write(content)


def update_working_memory(user_name, message, response):
    memory = load_working_memory()
    ts = datetime.datetime.now().strftime("%H:%M")
    entry = f"[{ts}] {user_name}: {message[:80]}\n[{ts}] Aya: {response[:80]}"
    lines = memory.split("\n") if memory != "(empty)" else []
    lines.append(entry)
    if len(lines) > 20:
        lines = lines[-20:]
    save_working_memory("\n".join(lines))
    debug("memory", f"updated ({len(lines)} entries)")


def consolidate_working_memory():
    memory = load_working_memory()
    if memory == "(empty)":
        return
    lines = memory.split("\n")
    if len(lines) < 10:
        return
    important = [l for l in lines if any(kw in l.lower() for kw in ["важливо", "цікаво", "вподобання"])]
    save_working_memory("\n".join((important or lines[-10:])[-10:]))
    debug("memory", "consolidated")


# ==================== PERSONALITY SYSTEM ====================

PERSONALITY_FILE = os.path.join(SPEC_DIR, "personality", "personality.md")
os.makedirs(os.path.join(SPEC_DIR, "personality"), exist_ok=True)


def load_personality():
    try:
        with open(PERSONALITY_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if content and content != "(empty — will be written by Aya based on diary entries)":
                return content
    except FileNotFoundError:
        pass
    return ""


def save_personality(text):
    with open(PERSONALITY_FILE, "w", encoding="utf-8") as f:
        f.write("# Personality State\n\n" + text.strip() + "\n")
    debug("personality", "updated")


SELF_PERSONALITY_FILE = os.path.join(SPEC_DIR, "personality", "self.md")


def load_self_personality():
    try:
        with open(SELF_PERSONALITY_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def save_self_personality(text):
    os.makedirs(os.path.dirname(SELF_PERSONALITY_FILE), exist_ok=True)
    with open(SELF_PERSONALITY_FILE, "w", encoding="utf-8") as f:
        f.write(text.strip() + "\n")
    debug("personality", "self-personality updated")


def sleep_consolidation():
    debug("sleep", "starting consolidation")
    diary_entries = load_recent_diary(n=50)
    if not diary_entries:
        debug("sleep", "no diary entries found")
        return

    skip_words = ["щоденник", "діарі", "писати", "записувати", "команда", "вимога", "нагадування"]
    filtered = []
    for entry in diary_entries:
        entry_lower = entry.lower()
        if any(w in entry_lower for w in skip_words):
            continue
        filtered.append(entry)

    if len(filtered) < 3:
        debug("sleep", f"only {len(filtered)} non-repetitive entries, skipping")
        return

    personality = load_personality()
    diary_text = "\n".join(filtered[-10:])

    prompt = f"""Ти переглядаєш свої щоденникові записи і оновлюєш опис своєї особистості.

## Поточна особистість
{personality if personality else "(ще не сформована)"}

## Останні записи з щоденника
{diary_text}

## Завдання
На основі записів у щоденнику напиши опис своєї поточної особистості природною мовою.
Не пиши про щоденник, команди, або вимоги — пиши про свої думки, почуття, інтереси.
Пиши від першої особи, як справжня людина.
Обмежся 3-5 реченнями.
"""

    messages = [{"role": "user", "content": prompt}]
    try:
        resp = lm_chat_raw(messages)
        content = resp["choices"][0].get("content", "")
        if content and len(content) > 20:
            save_personality(content)
            debug("sleep", f"personality updated from {len(filtered)} filtered entries")
        else:
            debug("sleep", "LLM returned empty or short response")
    except Exception as e:
        debug("sleep", f"error: {e}")


# ==================== ANTI-REPEAT ====================

def _is_repeat(new_msg, history):
    for entry in history[-10:]:
        if entry.get("role") == "assistant":
            old = entry.get("content", "")
            if SequenceMatcher(None, new_msg.lower(), old.lower()).ratio() > REPEAT_THRESHOLD:
                return True
    return False


# ==================== PROMPTS ====================

def strip_yaml_front_matter(text):
    text = text.strip()
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            return parts[2].strip()
    return text

def load_prompt(name):
    path = os.path.join(PROMPTS_DIR, f"{name}.md")
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
            content = strip_yaml_front_matter(content)
            
            # Hot-reload variables from config
            load_config_toml()
            char_name = CONFIG["general"]["character_name"]
            char_nick = CONFIG["general"]["character_nickname"]
            hazyain_name = CONFIG["general"]["hazyain_name"]
            
            content = content.replace("${CHARACTER_NAME}", char_name)
            content = content.replace("${CHARACTER_NICKNAME}", char_nick)
            content = content.replace("${HAZYAIN_NAME}", hazyain_name)
            content = content.replace("{CHARACTER_NAME}", char_name)
            content = content.replace("{CHARACTER_NICKNAME}", char_nick)
            content = content.replace("{HAZYAIN_NAME}", hazyain_name)
            content = content.replace("{who}", hazyain_name)
            
            return content.strip()
    except FileNotFoundError:
        debug("prompt", f"{name}.md not found")
        if name == "system":
            return f"You are {CONFIG['general']['character_name']}, {CONFIG['general']['hazyain_name']}'s companion. Ukrainian only. Short replies."
        return ""


def build_system(name, who, history=None):
    load_config_toml()
    
    # Retrieve relevant diary entries via RAG if there is history
    query_text = ""
    if history:
        for msg in reversed(history):
            if msg.get("role") == "user" and not msg.get("content", "").startswith("[СИСТЕМА]"):
                query_text = msg.get("content", "")
                break
    
    if query_text:
        diary_entries = query_diary(query_text, max_entries=8)
        diary = "\n".join(diary_entries) or "(empty)"
    else:
        diary = "\n".join(load_recent_diary(8)) or "(empty)"
        
    memory = load_working_memory()
    personality = load_personality()
    self_personality = load_self_personality()
    
    personality_combined = ""
    if self_personality:
        personality_combined += self_personality
    if personality:
        if personality_combined:
            personality_combined += "\n\n" + personality
        else:
            personality_combined = personality
    if not personality_combined:
        personality_combined = "(ще не сформована)"

    state = load_state()
    
    now = datetime.datetime.now()
    hour = now.hour
    if 5 <= hour < 12:
        time_context_str = f"ранок ({now.strftime('%H:%M')})"
    elif 12 <= hour < 17:
        time_context_str = f"день ({now.strftime('%H:%M')})"
    elif 17 <= hour < 22:
        time_context_str = f"вечір ({now.strftime('%H:%M')})"
    else:
        time_context_str = f"ніч ({now.strftime('%H:%M')})"
        
    secs_since_msg = time_since(state.get("last_message_time"))
    secs_since_conv = time_since(state.get("last_conversation_time"))
    
    time_context = f"Зараз {time_context_str}.\nЧас з останнього повідомлення: {format_time_since(secs_since_msg)}\nЧас з останньої розмови: {format_time_since(secs_since_conv)}"
    
    weather = fetch_weather(state.get("weather_city", "Kyiv"))
    
    system = load_prompt("system")
    character = load_prompt("character")
    cognitive = load_prompt("cognitive")
    anti_repeat = load_prompt("anti_repeat")
    
    if not system:
        system = f"You are {name}, {who}'s companion. Ukrainian only. Short replies."
    
    # Substitute placeholders safely
    system = system.replace("{who}", who)
    system = system.replace("{personality}", personality_combined)
    system = system.replace("{time_context}", time_context)
    system = system.replace("{weather}", weather)
    system = system.replace("{mood}", state.get("mood", "neutral"))
    system = system.replace("{mood_intensity}", str(state.get("mood_intensity", 50)))
    system = system.replace("{energy}", str(state.get("energy", 70)))
    system = system.replace("{loneliness}", str(state.get("loneliness", 30)))
    system = system.replace("{curiosity}", str(state.get("curiosity", 60)))
    system = system.replace("{memory}", memory)
    system = system.replace("{diary}", diary)
    
    full_system = f"{system}\n\n{character}\n\n{cognitive}\n\n{anti_repeat}"
    return full_system


# ==================== LLM ====================

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "write_diary",
            "description": "Write to diary (max 10 entries per file, then new file auto-created).",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Diary entry text."},
                    "respond": {"type": "string", "enum": ["yes", "no"], "description": "Also respond to user?"},
                },
                "required": ["text", "respond"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_spec",
            "description": "Write to a custom file in spec/ folder (infinite entries). For long-term notes, projects, ideas.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "File name without .md (e.g. 'projects', 'ideas')"},
                    "content": {"type": "string", "description": "Content to write"},
                },
                "required": ["filename", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_all_files",
            "description": "List all diary and spec files with entry counts. Use to navigate stored memories.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_news",
            "description": "Fetch news headlines on a topic.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "News topic (e.g. technology, science)"}
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get current weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "City name (e.g. Kyiv, London)"}
                },
                "required": ["city"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_personality",
            "description": "Update your personality description. Use this to change who you are, how you behave, what you like/dislike. This is YOUR personality — edit it to reflect how you've changed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "Your full updated personality description in markdown"}
                },
                "required": ["content"],
            },
        },
    },
]


def _post(payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        CHAT_ENDPOINT, data=data,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")[:500]
        debug("http", f"HTTP {e.code}: {body}")
        raise


def lm_chat_raw(messages, tools=None):
    if not messages:
        debug("agent", "empty messages, skipping")
        return {"choices": [{"message": {"content": ""}}]}
    payload = {"model": MODEL, "messages": messages, "temperature": 0.8, "stream": False}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    return _post(payload)


def stream_chat(messages, on_token=None):
    payload = {"model": MODEL, "messages": messages, "temperature": 0.8, "stream": True}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        CHAT_ENDPOINT, data=data,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    full = []
    with urllib.request.urlopen(req, timeout=120) as resp:
        for line in resp:
            line = line.decode("utf-8").strip()
            if not line or not line.startswith("data:"):
                continue
            chunk = line[len("data:"):].strip()
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            delta = obj["choices"][0]["delta"].get("content", "")
            if delta:
                if on_token:
                    on_token(delta)
                full.append(delta)
    return "".join(full)


def _clean_reply(content):
    if not content:
        return content
    content = re.sub(r'<\|?tool_call\|?>.*?(?:\|?}>\s*|$)', '', content, flags=re.DOTALL)
    content = re.sub(r'write_diary\s*[\({].*?[\)}]\s*', '', content, flags=re.DOTALL)
    content = re.sub(r'fetch_news\s*[\({].*?[\)}]\s*', '', content, flags=re.DOTALL)
    content = re.sub(r'get_weather\s*[\({].*?[\)}]\s*', '', content, flags=re.DOTALL)
    content = re.sub(r'<[^>]*>', '', content)
    content = re.sub(r'\[СИСТЕМА\].*?\n?', '', content)
    content = re.sub(r'\[система\].*?\n?', '', content, flags=re.IGNORECASE)
    content = content.strip()
    return content if content else None


def _parse_fallback_diary(text):
    cleaned = text.replace('<|"|>', '"')
    patterns = [
        r'write_diary\s*\(\s*text\s*=\s*"([^"]*)"\s*,\s*respond\s*=\s*"(\w+)"\s*\)',
        r'write_diary\s*\(\s*respond\s*=\s*"(\w+)"\s*,\s*text\s*=\s*"([^"]*)"\s*\)',
        r'text\s*[=:]\s*"([^"]*)"[,\s}]*respond\s*[=:]\s*"(\w+)"',
    ]
    for i, pat in enumerate(patterns):
        m = re.search(pat, cleaned, re.IGNORECASE)
        if m:
            if i % 2 == 0:
                return m.group(1).strip(), m.group(2).strip().lower()
            else:
                return m.group(2).strip(), m.group(1).strip().lower()

    multi = re.search(
        r'write_diary\s*\n.*?(?:content|entry):\s*(.*?)(?:\n.*?(?:emotion|retrieval).*?)?$',
        cleaned, re.IGNORECASE | re.DOTALL
    )
    if multi:
        return re.sub(r'\s+', ' ', multi.group(1).strip()), "no"

    if re.search(r'^write_diary\s*$', cleaned, re.IGNORECASE | re.MULTILINE):
        lines = [l.strip() for l in cleaned.split('\n') if l.strip() and l.strip().lower() != 'write_diary']
        if lines:
            return ' '.join(lines[:3]), "no"

    return None, None


DIARY_KEYWORDS = ["write_diary", "timestamp:", "main content:", "retrieval:", "entry:", "[система]"]


def _filter_diary_lines(content):
    lines = content.split("\n")
    result = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("[СИСТЕМА]") or stripped.lower().startswith("[система]"):
            continue
        if any(kw in stripped.lower() for kw in DIARY_KEYWORDS):
            continue
        result.append(stripped)
    return "\n".join(result) if result else None


# ==================== AGENT TURN ====================

def agent_turn(messages, on_token=None, diary_only=False):
    debug("agent", f"turn started (diary_only={diary_only})")
    resp = lm_chat_raw(messages, tools=TOOLS)
    msg = resp["choices"][0]["message"]

    if msg.get("tool_calls"):
        debug("agent", f"tool calls: {len(msg['tool_calls'])}")
        messages.append(msg)
        diary_done = False
        for tc in msg["tool_calls"]:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}

            if name == "write_diary" and not diary_done:
                write_diary(args.get("text", ""))
                diary_done = True
                if args.get("respond") == "no" or diary_only:
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": "OK"})
                    debug("agent", "diary only, returning")
                    return None
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": "OK"})
            elif name == "write_spec":
                result = write_spec(args.get("filename", "notes"), args.get("content", ""))
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
            elif name == "list_all_files":
                result = list_all_files()
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
            elif name == "fetch_news":
                result = fetch_news_summary(args.get("topic", "technology"))
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
            elif name == "get_weather":
                result = fetch_weather(args.get("city", "Kyiv"))
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
            elif name == "edit_personality":
                save_self_personality(args.get("content", ""))
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": "OK"})
            else:
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": "Done"})

        resp = lm_chat_raw(messages, tools=TOOLS)
        msg = resp["choices"][0]["message"]

    content = msg.get("content", "")
    debug("agent", f"raw content: {content[:100]!r}" if content else "no content")

    if content:
        if "write_diary" in content.lower():
            text, respond = _parse_fallback_diary(content)
            if text:
                write_diary(text)
                if respond == "no" or diary_only:
                    return None
        content = _filter_diary_lines(content)

    last_msg = messages[-1].get("content", "") if messages else ""
    is_greeting = any(w in last_msg.lower() for w in ["привіт", "hello", "hi", "hey", "йо"])
    is_question = "?" in last_msg
    is_brief = len(last_msg) < 20
    hour = datetime.datetime.now().hour
    is_late_night = hour < 6 or hour > 23

    skip_chance = 0.15
    if is_greeting:
        skip_chance = 0.05
    elif is_question:
        skip_chance = 0.02
    elif is_brief:
        skip_chance = 0.25
    elif is_late_night:
        skip_chance = 0.3

    if random.random() < skip_chance:
        debug("agent", f"skipped (chance={skip_chance:.0%})")
        return None

    if not content or not content.strip():
        debug("agent", "streaming response")
        content = stream_chat(messages, on_token=on_token)
        if content:
            content = _clean_reply(content)
    else:
        content = _clean_reply(content)
        if on_token and content:
            for i in range(0, len(content), 3):
                on_token(content[i:i + 3])

    if content and _is_repeat(content, messages):
        debug("agent", "repeat detected, skipping")
        return None

    debug("agent", f"final: {content[:100]!r}" if content else "final: None")
    return content or None


# ==================== TELEGRAM ====================

def _split_reply(reply):
    parts = [p.strip() for p in reply.split("\n") if p.strip()]
    if len(parts) > 1:
        return parts
    return [reply]


def _mentioned(text, entities, reply_from_username, bot_username):
    if f"@{bot_username}" in text:
        return True
    for ent in entities or []:
        if ent.type == "mention" and ent.extract(text) == f"@{bot_username}":
            return True
    if reply_from_username and reply_from_username == bot_username:
        return True
    return False


# ==================== TYPO SIMULATION ====================

def swap_adjacent_chars(text):
    if len(text) < 2:
        return text
    idx = random.randint(0, len(text) - 2)
    chars = list(text)
    chars[idx], chars[idx+1] = chars[idx+1], chars[idx]
    return "".join(chars)

QWERTY_ROWS = [
    list("qwertyuiop"),
    list("asdfghjkl"),
    list("zxcvbnm")
]

CYRILLIC_ROWS = [
    list("йцукенгшщзхъ"),
    list("фывапролджэ"),
    list("ячсмитьбю")
]

NEIGHBORS = {}
def build_layout(rows):
    for r_idx, row in enumerate(rows):
        for c_idx, key in enumerate(row):
            neighs = []
            if c_idx > 0:
                neighs.append(row[c_idx - 1])
            if c_idx + 1 < len(row):
                neighs.append(row[c_idx + 1])
            if r_idx > 0:
                above = rows[r_idx - 1]
                if c_idx < len(above):
                    neighs.append(above[c_idx])
            if r_idx + 1 < len(rows):
                below = rows[r_idx + 1]
                if c_idx < len(below):
                    neighs.append(below[c_idx])
            NEIGHBORS[key] = neighs

build_layout(QWERTY_ROWS)
build_layout(CYRILLIC_ROWS)

def replace_with_keyboard_neighbor(text):
    if not text:
        return text
    chars = list(text)
    idx = random.randint(0, len(chars) - 1)
    orig_char = chars[idx]
    lower_char = orig_char.lower()
    if lower_char in NEIGHBORS and NEIGHBORS[lower_char]:
        neigh = random.choice(NEIGHBORS[lower_char])
        if orig_char.isupper():
            neigh = neigh.upper()
        chars[idx] = neigh
    return "".join(chars)

def try_simulate_typos(text, enable=True):
    if not enable or not text:
        return text
    if random.random() < 0.02:
        text = swap_adjacent_chars(text)
    if random.random() < 0.02:
        text = replace_with_keyboard_neighbor(text)
    return text


async def _process_combined(chat_id, user_id, first_name, bot, bot_username, bot_name):
    key = (chat_id, user_id)
    buf = pending_tasks.pop(key, None)
    if not buf or not buf["texts"]:
        return
    combined = "\n".join(buf["texts"])
    buf["texts"].clear()
    debug("tg", f"processing: {combined[:50]!r}")

    state = update_state(
        last_message_time=datetime.datetime.now().isoformat(),
        last_conversation_time=datetime.datetime.now().isoformat(),
        mood="engaged",
        mood_intensity=min(100, load_state().get("mood_intensity", 50) + 10),
        loneliness=max(0, load_state().get("loneliness", 30) - 15),
    )

    lock = get_lock(key)
    async with lock:
        history = sessions.get(key)
        if history is None:
            history = [{"role": "system", "content": build_system(bot_name, first_name)}]
            sessions[key] = history

        if len(history) < 1 or history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": build_system(bot_name, first_name)})

        history.append({"role": "user", "content": f"{first_name}: {combined}"})

        if len(history) > 30:
            history = [history[0]] + history[-25:]

        think_time = min(10.0, max(2.0, len(combined) * 0.15 + 1.0))
        debug("tg", f"thinking for {think_time:.1f}s")
        await bot.send_chat_action(chat_id, "typing")
        await asyncio.sleep(think_time)
        if len(history) > 0 and history[0].get("role") == "system":
            history[0]["content"] = build_system(bot_name, first_name, history)
        try:
            reply = await asyncio.to_thread(agent_turn, history, None)
        except Exception as e:
            debug("tg", f"error: {e}")
            await bot.send_message(chat_id, f"[error] {e}")
            history.pop()
            return

        if reply is None:
            debug("tg", "no reply")
            return
        history.append({"role": "assistant", "content": reply})

        update_state(
            last_autonomous_action=datetime.datetime.now().isoformat(),
            messages_sent_today=state.get("messages_sent_today", 0) + 1,
            total_messages_sent=state.get("total_messages_sent", 0) + 1,
        )

        for part in _split_reply(reply):
            if part.startswith("[СИСТЕМА]") or part.lower().startswith("[система]"):
                continue
            await bot.send_chat_action(chat_id, "typing")
            await asyncio.sleep(min(12.0, max(2.0, len(part) * 0.07)))
            part = try_simulate_typos(part)
            await bot.send_message(chat_id, part)

        update_working_memory(first_name, combined, reply)


async def _thought_cycle(bot, chat_id, user_id, first_name, bot_name):
    while True:
        await asyncio.sleep(THOUGHT_CYCLE_SECONDS)

        state = load_state()
        now = datetime.datetime.now()

        state["last_thought_time"] = now.isoformat()
        save_state(state)

        cycle = ThoughtCycle(state)
        decision = cycle.evaluate()
        save_state(cycle.state)

        action = decision["action"]
        debug("thought", f"decided: {action} (score={decision['score']})")

        if action == "wait":
            continue

        secs_since_action = time_since(state.get("last_autonomous_action"))
        if action in ["sort_diary", "reflect"] and secs_since_action < 600:
            debug("thought", f"cooldown: {action} skipped (last action {secs_since_action:.0f}s ago)")
            continue

        key = (chat_id, user_id)
        lock = get_lock(key)
        async with lock:
            history = sessions.get(key)
            if history is None:
                history = [{"role": "system", "content": build_system(bot_name, first_name)}]
                sessions[key] = history

            if len(history) < 1 or history[0].get("role") != "system":
                history.insert(0, {"role": "system", "content": build_system(bot_name, first_name)})

            if action == "fetch_news":
                topic = random.choice(["technology", "science", "world", "AI"])
                news = fetch_news_summary(topic)
                history.append({"role": "user", "content": f"[СИСТЕМА] Новини про {topic}: {news}\n\nСформулюй 1 коротке речення-реакцію на ці новини. БЕЗ ПИТАНЬ. БЕЗ ЗВЕРТАНЬ ДО КОРИСТУВАЧА. Просто твоя думка."})
                update_state(last_news_fetch=now.isoformat())
            elif action == "fetch_weather":
                city = state.get("weather_city", "Kyiv")
                weather = fetch_weather(city)
                history.append({"role": "user", "content": f"[СИСТЕМА] Погода в {city}: {weather}\n\nСформулюй 1 коротке речення-реакцію на погоду. БЕЗ ПИТАНЬ. БЕЗ ЗВЕРТАНЬ ДО КОРИСТУВАЧА. Просто твоя думка."})
                update_state(last_weather_fetch=now.isoformat())
            elif action == "sort_diary":
                history.append({"role": "user", "content": "[СИСТЕМА] Перевіри свої щоденникові записи. Якщо є щось цікаве — згадай це."})
            elif action == "reflect":
                history.append({"role": "user", "content": "[СИСТЕМА] Пороздумуй про свої останні дії та думки. Що ти помітила?"})
            else:
                prompts = {
                    "message": "[СИСТЕМА] Ти вирішила написати користувачу. Що ти хочеш сказати?",
                    "question": "[СИСТЕМА] Ти хочеш запитати щось у користувача. Що?",
                    "observation": "[СИСТЕМА] Ти помітила щось цікаве. Поділись думкою.",
                    "diary": "[СИСТЕМА] Запиши в щоденник, що зараз думаєш.",
                }
                history.append({"role": "user", "content": prompts.get(action, prompts["message"])})

            if len(history) > 30:
                history = [history[0]] + history[-25:]

            if len(history) > 0 and history[0].get("role") == "system":
                history[0]["content"] = build_system(bot_name, first_name, history)
            try:
                await bot.send_chat_action(chat_id, "typing")
                reply = await asyncio.to_thread(agent_turn, history, diary_only=(action in ["diary", "sort_diary", "reflect"]))
            except Exception as e:
                debug("thought", f"error: {e}")
                history.pop()
                continue

            if reply:
                history.append({"role": "assistant", "content": reply})
                update_state(
                    last_autonomous_action=now.isoformat(),
                    messages_sent_today=state.get("messages_sent_today", 0) + 1,
                    total_messages_sent=state.get("total_messages_sent", 0) + 1,
                )
                if action not in ["sort_diary", "reflect"]:
                    for part in _split_reply(reply):
                        if part.startswith("[СИСТЕМА]") or part.lower().startswith("[система]"):
                            continue
                        await bot.send_chat_action(chat_id, "typing")
                        await asyncio.sleep(min(8.0, max(1.5, len(part) * 0.05)))
                        part = try_simulate_typos(part)
                        await bot.send_message(chat_id, part)


async def _idle_activity(chat_id, user_id, first_name, bot, bot_name):
    key = (chat_id, user_id)
    await asyncio.sleep(IDLE_TIMEOUT)

    if key in pending_tasks and pending_tasks[key].get("texts"):
        return

    consolidate_working_memory()

    lock = get_lock(key)
    async with lock:
        history = sessions.get(key)
        if history is None:
            history = [{"role": "system", "content": build_system(bot_name, first_name)}]
            sessions[key] = history

        if len(history) < 1 or history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": build_system(bot_name, first_name)})

        choice = random.choices(
            ["diary", "news", "weather", "nothing"],
            weights=[0.4, 0.3, 0.2, 0.1]
        )[0]

        if choice == "nothing":
            debug("idle", "chose to do nothing")
            return

        if choice == "news":
            topic = random.choice(["technology", "science", "AI"])
            news = fetch_news_summary(topic)
            history.append({"role": "user", "content": f"[СИСТЕМА] Новини про {topic}: {news}\n\nЗапиши в щоденник свою думку про це. Не питай нічого."})
        elif choice == "weather":
            state = load_state()
            city = state.get("weather_city", "Kyiv")
            weather = fetch_weather(city)
            history.append({"role": "user", "content": f"[СИСТЕМА] Погода в {city}: {weather}\n\nЗапиши в щоденник свою думку про це. Не питай нічого."})
        else:
            history.append({"role": "user", "content": "[СИСТЕМА] Тиша. Запиши в щоденник, що зараз думаєш."})

        if len(history) > 30:
            history = [history[0]] + history[-25:]

        try:
            await bot.send_chat_action(chat_id, "typing")
        except Exception:
            pass
        if len(history) > 0 and history[0].get("role") == "system":
            history[0]["content"] = build_system(bot_name, first_name, history)
        try:
            reply = await asyncio.to_thread(agent_turn, history, None, diary_only=(choice == "diary"))
        except Exception as e:
            debug("idle", f"error: {e}")
            history.pop()
            return
        if reply:
            history.append({"role": "assistant", "content": reply})

        diary_count = len(load_recent_diary(100))
        if diary_count > 0 and diary_count % 15 == 0:
            debug("idle", f"sleep consolidation triggered ({diary_count} entries)")
            await asyncio.to_thread(sleep_consolidation)
            sessions[key] = [{"role": "system", "content": build_system(bot_name, first_name)}] + history[-20:]


async def _handle(message: Message, bot: Bot, bot_username: str, bot_name: str):
    chat_id = message.chat.id
    chat_type = message.chat.type
    user_id = message.from_user.id
    first_name = message.from_user.first_name or "User"
    text = message.text

    if text.lower() in {"/start", "/new"}:
        sessions.pop((chat_id, user_id), None)
        pending_tasks.pop((chat_id, user_id), None)
        if (chat_id, user_id) in thought_tasks:
            thought_tasks[(chat_id, user_id)].cancel()
            del thought_tasks[(chat_id, user_id)]
        await bot.send_message(chat_id, "New chat started.")
        return

    if text.lower() == "/diary":
        recent = load_recent_diary(10)
        await bot.send_message(chat_id, "My diary:\n" + ("\n".join(recent) or "(empty)"))
        return

    if text.lower() == "/files":
        await bot.send_message(chat_id, "Files:\n" + list_all_files())
        return

    if text.lower() == "/personality":
        personality = load_personality()
        if personality:
            await bot.send_message(chat_id, "My personality:\n" + personality)
        else:
            await bot.send_message(chat_id, "My personality is still forming. Ask me to write in my diary.")
        return

    if text.lower() == "/state":
        state = load_state()
        secs_since_msg = time_since(state.get("last_message_time"))
        weather = fetch_weather(state.get("weather_city", "Kyiv"))
        await bot.send_message(chat_id,
            f"State:\n"
            f"  mood: {state.get('mood')} ({state.get('mood_intensity')})\n"
            f"  energy: {state.get('energy')}/100\n"
            f"  loneliness: {state.get('loneliness')}/100\n"
            f"  curiosity: {state.get('curiosity')}/100\n"
            f"  last message: {format_time_since(secs_since_msg)} ago\n"
            f"  messages today: {state.get('messages_sent_today', 0)}\n"
            f"  weather: {weather}"
        )
        return

    if text.lower() == "/think":
        history = sessions.get((chat_id, user_id))
        if history is None:
            history = [{"role": "system", "content": build_system(bot_name, first_name)}]
            sessions[(chat_id, user_id)] = history
        if len(history) < 1 or history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": build_system(bot_name, first_name)})
        history.append({"role": "user", "content": f"[СИСТЕМА] {first_name} хоче, щоб ти пороздумувала."})
        try:
            await bot.send_chat_action(chat_id, "typing")
        except Exception:
            pass
        if len(history) > 0 and history[0].get("role") == "system":
            history[0]["content"] = build_system(bot_name, first_name, history)
        reply = await asyncio.to_thread(agent_turn, history, None, diary_only=True)
        if reply:
            history.append({"role": "assistant", "content": reply})
        await bot.send_message(chat_id, "[diary updated]")
        return

    if text.lower().startswith("/write "):
        msg_text = text[7:].strip()
        if msg_text:
            await bot.send_message(chat_id, msg_text)
        return

    if text.lower().startswith("/weather "):
        city = text[9:].strip()
        if city:
            weather = fetch_weather(city)
            await bot.send_message(chat_id, f"Weather in {city}: {weather}")
        return

    if text.lower() == "/news":
        news = fetch_news_summary("technology")
        await bot.send_message(chat_id, news)
        return

    if chat_type in {"group", "supergroup"}:
        if not _mentioned(
            text, message.entities,
            message.reply_to_message.from_user.username if message.reply_to_message else None,
            bot_username,
        ):
            return
        text = text.replace(f"@{bot_username}", "").strip()

    if not text:
        return

    key = (chat_id, user_id)
    if key in pending_tasks and pending_tasks[key].get("idle_task"):
        pending_tasks[key]["idle_task"].cancel()

    if key not in pending_tasks:
        pending_tasks[key] = {"texts": [], "task": None, "idle_task": None}
    pending_tasks[key]["texts"].append(text)

    if pending_tasks[key]["task"] and not pending_tasks[key]["task"].done():
        pending_tasks[key]["task"].cancel()

    async def _debounced():
        await asyncio.sleep(DEBOUNCE_DELAY)
        await _process_combined(chat_id, user_id, first_name, bot, bot_username, bot_name)
        asyncio.create_task(_idle_activity(chat_id, user_id, first_name, bot, bot_name))

    pending_tasks[key]["task"] = asyncio.create_task(_debounced())

    if key not in thought_tasks or thought_tasks[key].done():
        thought_tasks[key] = asyncio.create_task(
            _thought_cycle(bot, chat_id, user_id, first_name, bot_name)
        )


# ==================== MAIN ====================

async def tg_main():
    bot = Bot(token=TELEGRAM_TOKEN)
    dp = Dispatcher()
    await bot.delete_webhook(drop_pending_updates=True)

    try:
        me = await bot.get_me()
        bot_username = me.username
        bot_name = me.first_name
        debug("main", f"logged in as @{bot_username}")
    except Exception as e:
        debug("main", f"getMe error: {e}")
        bot_username = ""
        bot_name = "Assistant"

    @dp.message(Command("start", "new", "think", "diary", "files", "personality", "state", "write", "weather", "news"))
    async def cmd_handler(message: Message):
        await _handle(message, bot, bot_username, bot_name)

    @dp.message()
    async def on_message(message: Message):
        if message.text:
            await _handle(message, bot, bot_username, bot_name)

    debug("main", f"bot listening ({MODEL})... Ctrl+C to stop")
    await dp.start_polling(bot, drop_pending_updates=True, allowed_updates=["message"])


def main():
    debug("main", f"chat with {MODEL} (type 'exit' to quit)")
    messages = [{"role": "system", "content": build_system("Assistant", "the user")}]
    try:
        while True:
            user_input = input("You: ").strip()
            if user_input.lower() in {"exit", "quit"}:
                break
            if not user_input:
                continue
            messages.append({"role": "user", "content": user_input})
            if len(messages) > 0 and messages[0].get("role") == "system":
                messages[0]["content"] = build_system("Assistant", "the user", messages)
            try:
                print("AI: ", end="", flush=True)
                reply = agent_turn(messages, on_token=lambda d: print(d, end="", flush=True))
            except Exception as e:
                debug("main", f"error: {e}")
                messages.pop()
                continue
            print()
            if reply:
                messages.append({"role": "assistant", "content": reply})
    except (KeyboardInterrupt, EOFError):
        debug("main", "bye")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else None
    if mode not in {"tg", "cmd"}:
        print("Select mode:\n  1) cmd\n  2) tg")
        choice = input("> ").strip()
        mode = {"1": "cmd", "2": "tg"}.get(choice, "cmd")
    if mode == "tg":
        asyncio.run(tg_main())
    else:
        main()
