
import asyncio
import os
import re
import time
import json
import requests
import syncedlyrics
from datetime import datetime, timezone
from deep_translator import GoogleTranslator

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from starlette.requests import Request

from winrt.windows.media.control import (
    GlobalSystemMediaTransportControlsSessionManager as MediaManager,
    GlobalSystemMediaTransportControlsSessionPlaybackStatus
)

# ==============================================================================
# CẤU HÌNH HỆ THỐNG
# ==============================================================================
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "THAY_TOKEN_CUA_BAN_VAO_DAY")
DISCORD_UPDATE_INTERVAL = 2.0

LYRIC_CACHE = {}
# Structure: { f"{song_key}_{target_lang}": { timestamp: text } }
TRANSLATION_CACHE = {}

app = FastAPI()
templates = Jinja2Templates(directory="templates")

# Cấu hình ngôn ngữ dịch mặc định của hệ thống
current_target_language = "vi"  # 'vi' hoặc 'en'

class ConnectionManager:
    def __init__(self):
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, data: dict):
        for connection in self.active_connections:
            try:
                await connection.send_json(data)
            except Exception:
                pass

manager = ConnectionManager()

# ==============================================================================
# HELPER FUNCTIONS
# ==============================================================================
def clean_metadata(title, artist):
    if not title: title = "Unknown Title"
    if not artist: artist = "Unknown Artist"

    title = re.sub(r'[\(\[][^\]\)]*(official|video|lyric|remaster|feat|ft|audio|version|mix|edit|crossfade|original|vocaloid|utau)[\s\S]*?[\)\]]', '', title, flags=re.IGNORECASE)
    title = re.sub(r'\s+-\s+(video|audio|lyric|official).*$', '', title, flags=re.IGNORECASE)
    artist = re.sub(r'(\s*feat\.|\s*ft\.)', ',', artist, flags=re.IGNORECASE)
    artist = re.sub(r'\s*(SV|V4X|V3|V2|Append|NT|Synthesizer V|初音ミク|重音テト|cv\.\d+|cv:.*)', '', artist, flags=re.IGNORECASE)
    return title.strip("- ").strip(), artist.strip("- ").strip()

def parse_lrc(lrc_string):
    lyrics = []
    if not lrc_string: return lyrics
    for line in lrc_string.splitlines():
        match = re.match(r'\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)', line)
        if match:
            m = int(match.group(1))
            s = float(match.group(2))
            text = match.group(3).strip()
            if re.search(r'(lrc|by|edit|offset|qq|netease|music|lyrics):', text, flags=re.IGNORECASE):
                continue
            lyrics.append((m * 60 + s, text))
    return sorted(lyrics, key=lambda x: x[0])

def translate_lyrics_preload(song_key, lyrics_list, target_lang):
    """
    Dịch tự động từ ngôn ngữ gốc bất kỳ sang target_lang ('vi' hoặc 'en')
    với bộ nhớ đệm TRANSLATION_CACHE để phản hồi cực nhanh.
    """
    if not lyrics_list or lyrics_list == "NOT_FOUND":
        return {}
    
    cache_id = f"{song_key}_{target_lang}"
    if cache_id in TRANSLATION_CACHE:
        return TRANSLATION_CACHE[cache_id]

    translated_map = {}
    translator = GoogleTranslator(source='auto', target=target_lang)
    
    texts_to_translate = [text for _, text in lyrics_list if text.strip()]
    if not texts_to_translate:
        return {}

    try:
        translated_results = translator.translate_batch(texts_to_translate)
        idx = 0
        for timestamp, text in lyrics_list:
            if text.strip():
                translated_map[timestamp] = translated_results[idx]
                idx += 1
            else:
                translated_map[timestamp] = ""
    except Exception as e:
        print(f"Lỗi dịch thuật ({target_lang}): {e}")
        for timestamp, text in lyrics_list:
            translated_map[timestamp] = text
            
    TRANSLATION_CACHE[cache_id] = translated_map
    return translated_map

LAST_DISCORD_CALL = 0.0
def update_discord_status(text):
    global LAST_DISCORD_CALL
    if not DISCORD_TOKEN or DISCORD_TOKEN == "THAY_TOKEN_CUA_BAN_VAO_DAY": return
    
    now = time.time()
    if now - LAST_DISCORD_CALL < DISCORD_UPDATE_INTERVAL:
        return 
    LAST_DISCORD_CALL = now

    url = "https://discord.com/api/v9/users/@me/settings"
    headers = {"authorization": DISCORD_TOKEN, "content-type": "application/json"}
    data = {"custom_status": {"text": text}} if text else {"custom_status": None}
    
    try:
        requests.patch(url, headers=headers, json=data, timeout=2)
    except Exception:
        pass

async def get_media_info():
    try:
        sessions = await MediaManager.request_async()
        session = sessions.get_current_session()
        if session:
            playback = session.get_playback_info()
            props = await session.try_get_media_properties_async()
            timeline = session.get_timeline_properties()

            now = datetime.now(timezone.utc)
            diff = (now - timeline.last_updated_time).total_seconds()
            if diff < 0: diff = 0 

            return {
                "title": props.title,
                "artist": props.artist,
                "position": timeline.position.total_seconds() + diff,
                "status": playback.playback_status
            }
    except Exception:
        pass
    return {"status": None}

async def fetch_lyrics_smart(clean_title, clean_artist, raw_title, raw_artist):
    cache_key = f"{clean_title} @ {clean_artist}"
    if cache_key in LYRIC_CACHE:
        return LYRIC_CACHE[cache_key]
        
    providers_chain = ["lrclib", "netease", "qq", "musixmatch"]
    
    searches = [
        f"{clean_title} {clean_artist}".strip(),
        f"{clean_title} {re.sub(r'[\(\[\].*?\]\)]', '', raw_artist)}".strip(),
        clean_title
    ]
    
    for search_term in searches:
        if not search_term or len(search_term) <= 2: continue
        try:
            lrc = await asyncio.to_thread(syncedlyrics.search, search_term, providers=providers_chain)
            if lrc:
                parsed = parse_lrc(lrc)
                if parsed:
                    LYRIC_CACHE[cache_key] = parsed
                    return parsed
        except Exception:
            pass

    LYRIC_CACHE[cache_key] = "NOT_FOUND"
    return "NOT_FOUND"

# ==============================================================================
# CORE BACKGROUND LOOP
# ==============================================================================
async def core_engine_loop():
    global current_target_language
    current_song_key = None
    lyrics_list = []
    translated_map = {}
    current_line = None
    last_processed_lang = None

    while True:
        try:
            info = await get_media_info()
            status = info.get("status")

            if status != GlobalSystemMediaTransportControlsSessionPlaybackStatus.PLAYING:
                asyncio.create_task(asyncio.to_thread(update_discord_status, None))
                await manager.broadcast({
                    "is_playing": False,
                    "title": "NO_MUSIC",
                    "artist": "UNKNOWN",
                    "position": 0,
                    "lyric": "WAITING_MUSIC",
                    "translated_lyric": ""
                })
                await asyncio.sleep(1)
                continue

            clean_title, clean_artist = clean_metadata(info['title'], info['artist'])
            song_key = f"{clean_title} @ {clean_artist}"

            # Tải lyric khi đổi bài hoặc đổi ngôn ngữ dịch
            if song_key != current_song_key or last_processed_lang != current_target_language:
                current_song_key = song_key
                last_processed_lang = current_target_language
                current_line = None
                
                await manager.broadcast({
                    "is_playing": True,
                    "title": clean_title,
                    "artist": clean_artist,
                    "position": info["position"],
                    "lyric": "SEARCHING_LYRICS",
                    "translated_lyric": ""
                })

                result = await fetch_lyrics_smart(clean_title, clean_artist, info['title'], info['artist'])
                if isinstance(result, list):
                    lyrics_list = result
                    translated_map = await asyncio.to_thread(
                        translate_lyrics_preload, song_key, lyrics_list, current_target_language
                    )
                else:
                    lyrics_list = []
                    translated_map = {}

            pos = info["position"]
            active_lyric = ""
            active_trans = ""

            for t, txt in lyrics_list:
                if t <= pos + 0.2:
                    active_lyric = txt
                    active_trans = translated_map.get(t, "")
                else:
                    break

            if active_lyric != current_line:
                current_line = active_lyric
                status_text = f"🎵 {current_line}" if current_line else "🎵 ─── ♪ ─── 🎶"
                asyncio.create_task(asyncio.to_thread(update_discord_status, status_text))

            await manager.broadcast({
                "is_playing": True,
                "title": clean_title,
                "artist": clean_artist,
                "position": pos,
                "lyric": active_lyric if active_lyric else "🎵 ─── ♪ ─── 🎶",
                "translated_lyric": active_trans,
                "has_lyric": len(lyrics_list) > 0
            })

        except Exception as e:
            print(f"Core Loop Error: {e}")

        await asyncio.sleep(0.2)

@app.on_event("startup")
async def startup_event():
    asyncio.create_task(core_engine_loop())

# ==============================================================================
# WEB ROUTES & WEBSOCKET
# ==============================================================================
@app.get("/", response_class=HTMLResponse)
async def get_dashboard(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    global current_target_language
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            payload = json.loads(data)
            # Nhận tín hiệu đổi ngôn ngữ dịch từ giao diện Web
            if "target_lang" in payload:
                current_target_language = payload["target_lang"]
    except WebSocketDisconnect:
        manager.disconnect(websocket)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
