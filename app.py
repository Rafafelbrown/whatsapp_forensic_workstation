#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Visualizador Reutilizável de Conversas e Mídias do WhatsApp (iOS SQLite)
Backend em FastAPI + Seletor Inicial em Tkinter (com fallback nativo/web).
"""

import os
import re
import sys
import math
import json
import base64
import struct
import plistlib
import hashlib
import sqlite3
import mimetypes
import threading
import statistics
import unicodedata
import webbrowser
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple

from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    from PIL import Image, ExifTags
except ImportError:
    Image = None
    ExifTags = None

# Garante tipos MIME corretos para áudios do WhatsApp
mimetypes.add_type("audio/ogg", ".opus")
mimetypes.add_type("audio/aac", ".aac")
mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("image/jpeg", ".jpg")

APPLE_EPOCH_OFFSET = 978307200  # Segundos entre 1970-01-01 e 2001-01-01 (CoreData)
BRT_TZ = timezone(timedelta(hours=-3))
UNIX_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_uvicorn_server: Optional[Any] = None


def _configure_windows_console():
    """Garante saída UTF-8 no terminal do Windows (CMD/PowerShell) para evitar UnicodeEncodeError com acentos/emojis."""
    if os.name == "nt":
        for stream_name in ("stdout", "stderr"):
            stream = getattr(sys, stream_name, None)
            if stream and hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass


def _safe_dt_from_unix(unix_ts: float) -> datetime:
    """Converte timestamp Unix para datetime BRT de forma segura em Windows e Linux (evita OSError [Errno 22] no Windows)."""
    return (UNIX_EPOCH_UTC + timedelta(seconds=float(unix_ts))).astimezone(BRT_TZ)


def _build_sqlite_ro_uri(db_path: str, immutable: bool = False) -> str:
    """Constrói URI RFC 3986 segura para SQLite Read-Only compatível com Windows (C:\\..., UNC, espaços, #, ?) e Linux."""
    base_uri = Path(db_path).resolve().as_uri()
    return f"{base_uri}?mode=ro&immutable=1" if immutable else f"{base_uri}?mode=ro"


def format_file_size(size_bytes: Optional[int]) -> str:
    if size_bytes is None or size_bytes < 0:
        return "0 B"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB ({size_bytes:,} bytes)".replace(",", ".")
    return f"{size_bytes / (1024 * 1024):.2f} MB ({size_bytes:,} bytes)".replace(",", ".")


def _exif_dms_to_dd(dms: Any, ref: str) -> Optional[float]:
    try:
        d = float(dms[0])
        m = float(dms[1])
        s = float(dms[2])
        dd = d + (m / 60.0) + (s / 3600.0)
        if str(ref).upper().strip() in ("S", "W"):
            dd = -dd
        return round(dd, 7)
    except Exception:
        return None


def convert_apple_timestamp(ts: Any) -> Dict[str, Any]:
    """
    Converte timestamp CoreData da Apple (iOS) OU Unix Epoch em ms/s (Android) para string legível e ISO.
    Trata também timestamps truncados por ferramentas de anonimização
    (ex.: 49546 em vez de 495460000).
    """
    if ts is None:
        return {"raw": None, "unix": None, "formatted": "", "date_only": "", "time_only": "", "approx": False}
    try:
        val = float(ts)
    except (ValueError, TypeError):
        return {"raw": ts, "unix": None, "formatted": "", "date_only": "", "time_only": "", "approx": False}

    if val <= 0:
        return {"raw": ts, "unix": None, "formatted": "", "date_only": "", "time_only": "", "approx": False}

    approx = False
    # Android Unix Epoch em milissegundos (ex: 1609459200000 -> > 100 bilhões)
    if val >= 100_000_000_000:
        unix_ts = val / 1000.0
    # Android Unix Epoch em segundos (ex: entre 2001-09-09 [1.000.000.000] e 2100 [4.102.444.800])
    elif 1_000_000_000 <= val <= 4_500_000_000:
        unix_ts = val
    else:
        # iOS CoreData timestamp (segundos desde 2001-01-01)
        # No dataset anonimizado, alguns timestamps tiveram os 4 últimos dígitos inteiros truncados (ex: 49546 -> 495460000)
        if 10000 <= val < 1000000:
            val = val * 10000.0
            approx = True
        unix_ts = val + APPLE_EPOCH_OFFSET

    try:
        dt = _safe_dt_from_unix(unix_ts)
        return {
            "raw": ts,
            "unix": unix_ts,
            "formatted": dt.strftime("%d/%m/%Y %H:%M") + (" (~)" if approx else ""),
            "date_only": dt.strftime("%d/%m/%Y"),
            "time_only": dt.strftime("%H:%M") + ("~" if approx else ""),
            "iso": dt.isoformat(),
            "approx": approx,
        }
    except Exception:
        return {"raw": ts, "unix": None, "formatted": str(ts), "date_only": "", "time_only": "", "approx": False}


def is_valid_cpf(cpf_str: str) -> bool:
    """Valida os dígitos verificadores oficiais de um CPF de 11 dígitos."""
    digits = [int(d) for d in re.sub(r"\D", "", cpf_str)]
    if len(digits) != 11 or len(set(digits)) == 1:
        return False
    for i in range(9, 11):
        val = sum(digits[num] * ((i + 1) - num) for num in range(0, i))
        digit = ((val * 10) % 11) % 10
        if digit != digits[i]:
            return False
    return True


def format_cpf(cpf_str: str) -> str:
    digits = re.sub(r"\D", "", cpf_str)
    if len(digits) == 11:
        return f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"
    return cpf_str.strip()


def is_valid_cnpj(cnpj_str: str) -> bool:
    """Valida os dígitos verificadores oficiais (Módulo 11) de um CNPJ de 14 dígitos."""
    digits = [int(d) for d in re.sub(r"\D", "", cnpj_str)]
    if len(digits) != 14 or len(set(digits)) == 1:
        return False
    weights_1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    weights_2 = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    rem1 = sum(d * w for d, w in zip(digits[:12], weights_1)) % 11
    d1 = 0 if rem1 < 2 else 11 - rem1
    if digits[12] != d1:
        return False
    rem2 = sum(d * w for d, w in zip(digits[:13], weights_2)) % 11
    d2 = 0 if rem2 < 2 else 11 - rem2
    return digits[13] == d2


def format_cnpj(cnpj_str: str) -> str:
    digits = re.sub(r"\D", "", cnpj_str)
    if len(digits) == 14:
        return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"
    return cnpj_str.strip()


def normalize_search_text(text: Optional[str]) -> str:
    """Remove acentos/diacríticos Unicode (NFD) e converte para minúsculas (casefold) para buscas periciais insensíveis a acentuação."""
    if not text:
        return ""
    nfd = unicodedata.normalize("NFD", str(text).casefold())
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")


def decode_android_b64_sha256(b64_str: Optional[str]) -> Optional[str]:
    """Converte o file_hash / media_hash em Base64 salvo pelo WhatsApp Android para SHA-256 hexadecimal."""
    if not b64_str or not isinstance(b64_str, str):
        return None
    s = b64_str.strip()
    if not s:
        return None
    try:
        raw = base64.b64decode(s)
        if len(raw) == 32:
            return raw.hex()
    except Exception:
        pass
    return None


def clean_jid(jid: Optional[str]) -> str:
    """Extrai a parte base do JID (antes de @ e antes de ~ usado na anonimização)."""
    if not jid:
        return ""
    part = jid.split("@")[0]
    part = part.split("~")[0]
    part = part.split("-")[0]
    return part.strip()


def inspect_sqlite_schema(db_path: str) -> Dict[str, Any]:
    """Inspeciona as tabelas de um arquivo SQLite para identificar se é iOS ou Android (msgstore / wa)."""
    if not db_path or not os.path.isfile(db_path):
        return {"role": "unknown", "platform": "unknown", "tables": set()}
    conn = None
    try:
        try:
            conn = sqlite3.connect(_build_sqlite_ro_uri(db_path, immutable=False), uri=True)
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
            }
        except sqlite3.OperationalError:
            if conn:
                conn.close()
            conn = sqlite3.connect(_build_sqlite_ro_uri(db_path, immutable=True), uri=True)
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
            }
        if "ZWAMESSAGE" in tables:
            return {"role": "chat", "platform": "ios", "tables": tables}
        if "ZWACONTACT" in tables or "ZWAPHONE" in tables:
            return {"role": "contacts", "platform": "ios", "tables": tables}
        if "message" in tables and ("chat" in tables or "jid" in tables):
            return {"role": "chat", "platform": "android_modern", "tables": tables}
        if "messages" in tables:
            return {"role": "chat", "platform": "android_legacy", "tables": tables}
        if "wa_contacts" in tables:
            return {"role": "contacts", "platform": "android", "tables": tables}
        return {"role": "unknown", "platform": "unknown", "tables": tables}
    except Exception:
        return {"role": "unknown", "platform": "unknown", "tables": set()}
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _scan_evidence_dir(base: Path) -> Dict[str, str]:
    """Inspeciona um único diretório base (e subpastas típicas de extração) em busca dos bancos SQLite e pasta Media."""
    chat_db = ""
    contacts_db = ""
    media_dir = ""
    platform = "ios"

    if base.exists() and base.is_dir():
        # Busca arquivos SQLite na pasta base e em subpastas comuns de extração (databases/, db/, Media/, files/)
        search_dirs = [base]
        for sub in ["databases", "db", "Database", "Databases", "com.whatsapp/databases", "Media", "media", "dados", "data"]:
            sp = base / sub
            if sp.is_dir() and sp not in search_dirs:
                search_dirs.append(sp)

        sqlite_files: List[Path] = []
        for sdir in search_dirs:
            try:
                for p in sorted(sdir.iterdir()):
                    if (
                        p.is_file()
                        and p.suffix.lower() in (".sqlite", ".db", ".sqlite3")
                        and not p.name.endswith(":Zone.Identifier")
                        and not p.name.endswith(("-wal", "-shm", "-journal"))
                    ):
                        sqlite_files.append(p)
            except OSError:
                continue

        # 1. Tenta detectar pelo nome clássico (iOS: ChatStorage / Contacts | Android: msgstore / wa.db)
        for p in sqlite_files:
            name_lower = p.name.lower()
            if ("chatstorage" in name_lower or "msgstore" in name_lower) and not chat_db:
                info = inspect_sqlite_schema(str(p))
                if info["role"] == "chat":
                    chat_db = str(p)
                    platform = info["platform"]
            elif (
                "contact" in name_lower
                or name_lower == "wa.db"
                or name_lower.startswith("wa_")
                or name_lower.startswith("wa.")
            ) and not contacts_db:
                info = inspect_sqlite_schema(str(p))
                if info["role"] == "contacts":
                    contacts_db = str(p)

        # 2. Se não achou pelo nome, inspeciona as tabelas internas de todos os SQLite candidatos
        if not chat_db or not contacts_db:
            for p in sqlite_files:
                info = inspect_sqlite_schema(str(p))
                if info["role"] == "chat" and not chat_db:
                    chat_db = str(p)
                    platform = info["platform"]
                elif info["role"] == "contacts" and not contacts_db:
                    contacts_db = str(p)

        for candidate in [
            "Media",
            "media",
            "WhatsApp/Media",
            "Android/media/com.whatsapp/WhatsApp/Media",
            "files",
            "Midia",
            "WhatsApp Images",
        ]:
            cand_path = base / candidate
            if cand_path.is_dir():
                # Se encontrou 'files' diretamente dentro da pasta base (ex.: a própria pasta base é 'Media/'), usa base como media_dir
                if candidate == "files" and base.name.lower() in ("media", "midia"):
                    media_dir = str(base.resolve())
                else:
                    media_dir = str(cand_path.resolve())
                break

    return {
        "base_dir": str(base),
        "chat_db": chat_db,
        "contacts_db": contacts_db,
        "media_dir": media_dir,
        "platform": platform,
    }


def auto_detect_paths(base_dir: str) -> Dict[str, str]:
    """
    Detecta automaticamente bancos iOS (ChatStorage + Contacts) ou Android (msgstore.db + wa.db) e a pasta Media.
    Caso executado de dentro da pasta própria da aplicação (separada dos dados), verifica automaticamente
    o diretório pai e pastas irmãs de dados/evidências.
    """
    base = Path(base_dir).resolve()
    if base.is_file():
        base = base.parent

    # 1. Tenta no diretório solicitado diretamente
    res = _scan_evidence_dir(base)
    if res["chat_db"]:
        return res

    # 2. Se não encontrou no diretório atual (ex.: execução dentro da subpasta do sistema),
    # procura no diretório pai e em subpastas comuns de dados
    app_dir = Path(__file__).resolve().parent
    fallback_candidates: List[Path] = []
    for cand in [base.parent, app_dir.parent]:
        if cand and cand != base and cand not in fallback_candidates:
            fallback_candidates.append(cand)
        for sub_data in ["dados", "data", "evidencias", "extracao"]:
            sd = cand / sub_data
            if sd.is_dir() and sd not in fallback_candidates:
                fallback_candidates.append(sd)

    for cand in fallback_candidates:
        cand_res = _scan_evidence_dir(cand)
        if cand_res["chat_db"]:
            return cand_res

    return res


class DataManager:
    """Gerencia a conexão aos bancos SQLite (iOS e Android) e indexação de mídias de forma dinâmica e reutilizável."""

    def __init__(self):
        self.lock = threading.RLock()
        self.base_dir: str = ""
        self.chat_db_path: str = ""
        self.contacts_db_path: str = ""
        self.media_dir_path: str = ""
        self.db_platform: str = "ios"  # 'ios', 'android_modern', 'android_legacy'

        # Índices em memória para resolução rápida
        self.media_by_relpath: Dict[str, str] = {}
        self.media_by_basename: Dict[str, str] = {}
        self.media_by_stem: Dict[str, str] = {}
        self.sha256_by_abspath: Dict[str, str] = {}
        self.props_by_abspath: Dict[str, Dict[str, Any]] = {}
        self.all_disk_files: List[Dict[str, Any]] = []

        self.contacts_by_whatsapp_id: Dict[str, Dict[str, Any]] = {}
        self.pushnames_by_jid: Dict[str, str] = {}
        self.group_members_by_pk: Dict[int, Dict[str, Any]] = {}
        self.sessions_by_pk: Dict[int, Dict[str, Any]] = {}
        self.forensic_metadata: Dict[str, Any] = {}
        self.baseline_manifest: Dict[str, Any] = {}
        self.query_cache: Dict[str, Any] = {}

    def configure(self, base_dir: str = "", chat_db: str = "", contacts_db: str = "", media_dir: str = "") -> Dict[str, Any]:
        with self.lock:
            self.query_cache.clear()
            if base_dir and not (chat_db and os.path.isfile(chat_db)):
                detected = auto_detect_paths(base_dir)
                base_dir = detected["base_dir"]
                chat_db = chat_db or detected["chat_db"]
                contacts_db = contacts_db or detected["contacts_db"]
                media_dir = media_dir or detected["media_dir"]
            elif chat_db and not base_dir:
                base_dir = str(Path(chat_db).resolve().parent)
                detected = auto_detect_paths(base_dir)
                contacts_db = contacts_db or detected["contacts_db"]
                media_dir = media_dir or detected["media_dir"]

            if not chat_db or not os.path.isfile(chat_db):
                raise ValueError(f"Arquivo de banco de conversas inválido ou não encontrado: {chat_db}")

            self.base_dir = base_dir
            self.chat_db_path = os.path.abspath(chat_db)
            self.contacts_db_path = os.path.abspath(contacts_db) if contacts_db and os.path.isfile(contacts_db) else ""
            self.media_dir_path = os.path.abspath(media_dir) if media_dir and os.path.isdir(media_dir) else ""

            schema_info = inspect_sqlite_schema(self.chat_db_path)
            self.db_platform = schema_info.get("platform", "ios")
            if self.db_platform not in ("ios", "android_modern", "android_legacy"):
                self.db_platform = "ios"

            self._index_media_files()
            self._load_contacts()
            self._load_chat_metadata()
            self._load_forensic_metadata()
            self._capture_baseline_manifest()
            return self.get_status()

    def _open_ro_sqlite(self, db_path: str, query_only: bool = True) -> sqlite3.Connection:
        """Abre conexão SQLite estritamente Read-Only com PRAGMAs de performance em memória e fallback para immutable=1."""
        conn = None
        try:
            conn = sqlite3.connect(_build_sqlite_ro_uri(db_path, immutable=False), uri=True)
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        except sqlite3.OperationalError:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
            conn = sqlite3.connect(_build_sqlite_ro_uri(db_path, immutable=True), uri=True)
        conn.row_factory = sqlite3.Row
        try:
            if query_only:
                conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA cache_size = -32000")
        except Exception:
            pass
        return conn

    def _get_chat_conn(self) -> sqlite3.Connection:
        needs_views = self.db_platform in ("android_modern", "android_legacy")
        conn = self._open_ro_sqlite(self.chat_db_path, query_only=not needs_views)
        if needs_views:
            self._attach_android_compat_views(conn)
            try:
                conn.execute("PRAGMA query_only = ON")
            except Exception:
                pass
        return conn

    def _attach_android_compat_views(self, conn: sqlite3.Connection):
        """
        Cria views temporárias em memória (TEMP VIEW) que mapeiam o schema do Android
        (msgstore.db moderno ou legado) para as colunas padronizadas ZWAMESSAGE, ZWAMEDIAITEM e ZWACHATSESSION,
        mantendo o arquivo físico 100% intocado em modo Read-Only (mode=ro).
        """
        cur = conn.cursor()
        tables = {
            r[0]
            for r in cur.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
        }

        def get_cols(tbl: str) -> set:
            if tbl not in tables:
                return set()
            try:
                return {r[1] for r in cur.execute(f"PRAGMA table_info({tbl})").fetchall()}
            except Exception:
                return set()

        if self.db_platform == "android_modern":
            msg_cols = get_cols("message")
            chat_cols = get_cols("chat")
            mm_cols = get_cols("message_media")
            ml_cols = get_cols("message_location")
            mv_cols = get_cols("message_vcard")

            text_expr = "m.text_data" if "text_data" in msg_cols else ("m.data" if "data" in msg_cols else "NULL")
            if "message_media" in tables and "media_caption" in mm_cols:
                text_expr = f"COALESCE(NULLIF({text_expr}, ''), mm.media_caption)"

            msg_type_col = "m.message_type" if "message_type" in msg_cols else "0"
            starred_col = "m.starred" if "starred" in msg_cols else "0"
            status_col = "m.status" if "status" in msg_cols else "0"
            key_id_col = "m.key_id" if "key_id" in msg_cols else "CAST(m._id AS TEXT)"
            ts_col = "m.timestamp" if "timestamp" in msg_cols else "0"
            recv_ts_col = "m.received_timestamp" if "received_timestamp" in msg_cols else ts_col
            sort_col = "m.sort_id" if "sort_id" in msg_cols else "m._id"

            sender_join = ""
            sender_jid_expr = "cj.raw_string"
            if "sender_jid_row_id" in msg_cols and "jid" in tables:
                sender_join = "LEFT JOIN jid sj ON m.sender_jid_row_id = sj._id"
                sender_jid_expr = "COALESCE(sj.raw_string, cj.raw_string)"

            mm_join = "LEFT JOIN message_media mm ON mm.message_row_id = m._id" if "message_media" in tables else ""
            ml_join = "LEFT JOIN message_location ml ON ml.message_row_id = m._id" if "message_location" in tables else ""
            mv_join = "LEFT JOIN message_vcard mv ON mv.message_row_id = m._id" if "message_vcard" in tables else ""

            has_media_cond = []
            if "message_media" in tables:
                has_media_cond.append("mm.message_row_id IS NOT NULL")
            if "message_location" in tables:
                has_media_cond.append("ml.message_row_id IS NOT NULL")
            if "message_vcard" in tables:
                has_media_cond.append("mv.message_row_id IS NOT NULL")
            has_media_cond.append(f"{msg_type_col} IN (1, 2, 3, 4, 5, 9, 13, 20)")
            zmediaitem_expr = f"CASE WHEN ({' OR '.join(has_media_cond)}) THEN m._id ELSE NULL END"

            # Mapeia message_type do Android (2=audio, 3=video) para o padrão da UI (3=audio, 2=video, 1=image, 4=vcard, 5=location)
            mapped_type_expr = (
                f"CASE WHEN {msg_type_col} = 2 THEN 3 "
                f"WHEN {msg_type_col} = 3 THEN 2 "
                f"ELSE {msg_type_col} END"
            )

            cur.execute(f"""
                CREATE TEMP VIEW IF NOT EXISTS ZWAMESSAGE AS
                SELECT
                    m._id AS Z_PK,
                    m.chat_row_id AS ZCHATSESSION,
                    m.from_me AS ZISFROMME,
                    NULL AS ZGROUPMEMBER,
                    NULL AS ZPUSHNAME,
                    CASE WHEN m.from_me = 1 THEN NULL ELSE {sender_jid_expr} END AS ZFROMJID,
                    CASE WHEN m.from_me = 1 THEN cj.raw_string ELSE NULL END AS ZTOJID,
                    {text_expr} AS ZTEXT,
                    {mapped_type_expr} AS ZMESSAGETYPE,
                    CASE WHEN {msg_type_col} = 7 THEN 1 ELSE 0 END AS ZGROUPEVENTTYPE,
                    {sort_col} AS ZSORT,
                    {starred_col} AS ZSTARRED,
                    {key_id_col} AS ZSTANZAID,
                    {status_col} AS ZMESSAGESTATUS,
                    0 AS ZFLAGS,
                    {ts_col} AS ZMESSAGEDATE,
                    {recv_ts_col} AS ZSENTDATE,
                    {zmediaitem_expr} AS ZMEDIAITEM
                FROM message m
                LEFT JOIN chat c ON m.chat_row_id = c._id
                LEFT JOIN jid cj ON c.jid_row_id = cj._id
                {sender_join}
                {mm_join}
                {ml_join}
                {mv_join}
            """)

            fpath_expr = "mm.file_path" if "file_path" in mm_cols else "NULL"
            title_expr = (
                "COALESCE(mm.media_caption, mm.media_name)"
                if ("media_caption" in mm_cols and "media_name" in mm_cols)
                else ("mm.media_name" if "media_name" in mm_cols else "NULL")
            )
            dur_expr = "mm.media_duration" if "media_duration" in mm_cols else "NULL"
            fsize_expr = "mm.file_size" if "file_size" in mm_cols else "NULL"
            murl_expr = "mm.message_url" if "message_url" in mm_cols else "NULL"
            fhash_expr = "mm.file_hash" if "file_hash" in mm_cols else "NULL"
            mime_expr = "mm.mime_type" if "mime_type" in mm_cols else "NULL"

            lat_expr = "ml.latitude" if "latitude" in ml_cols else ("mm.height" if "height" in mm_cols else "NULL")
            lon_expr = "ml.longitude" if "longitude" in ml_cols else ("mm.width" if "width" in mm_cols else "NULL")
            if "latitude" in ml_cols and "height" in mm_cols:
                lat_expr = "COALESCE(ml.latitude, mm.height)"
                lon_expr = "COALESCE(ml.longitude, mm.width)"

            vcard_str_expr = "mv.vcard" if "vcard" in mv_cols else "NULL"

            cur.execute(f"""
                CREATE TEMP VIEW IF NOT EXISTS ZWAMEDIAITEM AS
                SELECT
                    m._id AS Z_PK,
                    {fpath_expr} AS ZMEDIALOCALPATH,
                    {title_expr} AS ZTITLE,
                    {dur_expr} AS ZMOVIEDURATION,
                    {fsize_expr} AS ZFILESIZE,
                    NULL AS ZVCARDNAME,
                    {vcard_str_expr} AS ZVCARDSTRING,
                    {lat_expr} AS ZLATITUDE,
                    {lon_expr} AS ZLONGITUDE,
                    NULL AS ZHACCURACY,
                    NULL AS ZASPECTRATIO,
                    {murl_expr} AS ZMEDIAURL,
                    NULL AS ZMEDIAURLDATE,
                    0 AS ZMEDIAORIGIN,
                    {fhash_expr} AS ZANDROIDFILEHASH,
                    {mime_expr} AS ZANDROIDMIMETYPE
                FROM message m
                {mm_join}
                {ml_join}
                {mv_join}
                WHERE ({' OR '.join(has_media_cond)})
            """)

            subj_col = "c.subject" if "subject" in chat_cols else "NULL"
            arch_col = "c.archived" if "archived" in chat_cols else "0"
            sort_ts_col = "c.sort_timestamp" if "sort_timestamp" in chat_cols else "NULL"

            cur.execute(f"""
                CREATE TEMP VIEW IF NOT EXISTS ZWACHATSESSION AS
                SELECT
                    c._id AS Z_PK,
                    j.raw_string AS ZCONTACTJID,
                    {subj_col} AS ZPARTNERNAME,
                    0 AS ZMESSAGECOUNTER,
                    {sort_ts_col} AS ZLASTMESSAGEDATE,
                    NULL AS ZLASTMESSAGETEXT,
                    CASE WHEN j.raw_string LIKE '%@g.us' THEN 1 ELSE NULL END AS ZGROUPINFO,
                    CASE WHEN j.raw_string LIKE '%@g.us' THEN 1 ELSE 0 END AS ZSESSIONTYPE,
                    {arch_col} AS ZARCHIVED
                FROM chat c
                LEFT JOIN jid j ON c.jid_row_id = j._id
                WHERE j.raw_string IS NOT NULL AND j.raw_string != 'status@broadcast'
            """)

        elif self.db_platform == "android_legacy":
            m_cols = get_cols("messages")
            cl_cols = get_cols("chat_list")

            # Cria tabela virtual de sessões a partir de chat_list ou DISTINCT key_remote_jid
            if "chat_list" in tables:
                subj_col = "cl.subject" if "subject" in cl_cols else "NULL"
                arch_col = "cl.archived" if "archived" in cl_cols else "0"
                sort_ts_col = "cl.sort_timestamp" if "sort_timestamp" in cl_cols else "NULL"
                cur.execute(f"""
                    CREATE TEMP VIEW IF NOT EXISTS ZWACHATSESSION AS
                    SELECT
                        cl._id AS Z_PK,
                        cl.key_remote_jid AS ZCONTACTJID,
                        {subj_col} AS ZPARTNERNAME,
                        0 AS ZMESSAGECOUNTER,
                        {sort_ts_col} AS ZLASTMESSAGEDATE,
                        NULL AS ZLASTMESSAGETEXT,
                        CASE WHEN cl.key_remote_jid LIKE '%@g.us' THEN 1 ELSE NULL END AS ZGROUPINFO,
                        CASE WHEN cl.key_remote_jid LIKE '%@g.us' THEN 1 ELSE 0 END AS ZSESSIONTYPE,
                        {arch_col} AS ZARCHIVED
                    FROM chat_list cl
                    WHERE cl.key_remote_jid IS NOT NULL AND cl.key_remote_jid != 'status@broadcast'
                """)
            else:
                cur.execute("""
                    CREATE TEMP VIEW IF NOT EXISTS ZWACHATSESSION AS
                    SELECT
                        MIN(_id) AS Z_PK,
                        key_remote_jid AS ZCONTACTJID,
                        NULL AS ZPARTNERNAME,
                        COUNT(*) AS ZMESSAGECOUNTER,
                        MAX(timestamp) AS ZLASTMESSAGEDATE,
                        NULL AS ZLASTMESSAGETEXT,
                        CASE WHEN key_remote_jid LIKE '%@g.us' THEN 1 ELSE NULL END AS ZGROUPINFO,
                        CASE WHEN key_remote_jid LIKE '%@g.us' THEN 1 ELSE 0 END AS ZSESSIONTYPE,
                        0 AS ZARCHIVED
                    FROM messages
                    WHERE key_remote_jid IS NOT NULL AND key_remote_jid != 'status@broadcast' AND _id > 0
                    GROUP BY key_remote_jid
                """)

            wa_type_col = "CAST(COALESCE(m.media_wa_type, 0) AS INTEGER)" if "media_wa_type" in m_cols else "0"
            mapped_type_expr = (
                f"CASE WHEN {wa_type_col} = 2 THEN 3 "
                f"WHEN {wa_type_col} = 3 THEN 2 "
                f"ELSE {wa_type_col} END"
            )
            rem_res_col = "m.remote_resource" if "remote_resource" in m_cols else "NULL"
            m_caption_col = "m.media_caption" if "media_caption" in m_cols else "NULL"
            m_name_col = "m.media_name" if "media_name" in m_cols else "NULL"
            m_size_col = "m.media_size" if "media_size" in m_cols else "NULL"
            m_dur_col = "m.media_duration" if "media_duration" in m_cols else "NULL"
            m_url_col = "m.media_url" if "media_url" in m_cols else "NULL"
            m_hash_col = "m.media_hash" if "media_hash" in m_cols else "NULL"
            m_mime_col = "m.media_mime_type" if "media_mime_type" in m_cols else "NULL"
            lat_col = "m.latitude" if "latitude" in m_cols else "NULL"
            lon_col = "m.longitude" if "longitude" in m_cols else "NULL"
            starred_col = "m.starred" if "starred" in m_cols else "0"
            status_col = "m.status" if "status" in m_cols else "0"
            recv_ts_col = "m.received_timestamp" if "received_timestamp" in m_cols else "m.timestamp"

            cur.execute(f"""
                CREATE TEMP VIEW IF NOT EXISTS ZWAMESSAGE AS
                SELECT
                    m._id AS Z_PK,
                    cs.Z_PK AS ZCHATSESSION,
                    m.key_from_me AS ZISFROMME,
                    NULL AS ZGROUPMEMBER,
                    NULL AS ZPUSHNAME,
                    CASE WHEN m.key_from_me = 1 THEN NULL ELSE COALESCE(NULLIF({rem_res_col}, ''), m.key_remote_jid) END AS ZFROMJID,
                    CASE WHEN m.key_from_me = 1 THEN m.key_remote_jid ELSE NULL END AS ZTOJID,
                    COALESCE(NULLIF(m.data, ''), {m_caption_col}) AS ZTEXT,
                    {mapped_type_expr} AS ZMESSAGETYPE,
                    0 AS ZGROUPEVENTTYPE,
                    m._id AS ZSORT,
                    {starred_col} AS ZSTARRED,
                    m.key_id AS ZSTANZAID,
                    {status_col} AS ZMESSAGESTATUS,
                    0 AS ZFLAGS,
                    m.timestamp AS ZMESSAGEDATE,
                    {recv_ts_col} AS ZSENTDATE,
                    CASE WHEN ({wa_type_col} != 0 OR {m_name_col} IS NOT NULL OR {m_url_col} IS NOT NULL) THEN m._id ELSE NULL END AS ZMEDIAITEM
                FROM messages m
                LEFT JOIN ZWACHATSESSION cs ON m.key_remote_jid = cs.ZCONTACTJID
                WHERE m._id > 0 AND m.key_remote_jid != 'status@broadcast'
            """)

            cur.execute(f"""
                CREATE TEMP VIEW IF NOT EXISTS ZWAMEDIAITEM AS
                SELECT
                    m._id AS Z_PK,
                    {m_name_col} AS ZMEDIALOCALPATH,
                    COALESCE({m_caption_col}, {m_name_col}) AS ZTITLE,
                    {m_dur_col} AS ZMOVIEDURATION,
                    {m_size_col} AS ZFILESIZE,
                    CASE WHEN {wa_type_col} = 4 THEN {m_name_col} ELSE NULL END AS ZVCARDNAME,
                    CASE WHEN {wa_type_col} = 4 THEN m.data ELSE NULL END AS ZVCARDSTRING,
                    {lat_col} AS ZLATITUDE,
                    {lon_col} AS ZLONGITUDE,
                    NULL AS ZHACCURACY,
                    NULL AS ZASPECTRATIO,
                    {m_url_col} AS ZMEDIAURL,
                    NULL AS ZMEDIAURLDATE,
                    0 AS ZMEDIAORIGIN,
                    {m_hash_col} AS ZANDROIDFILEHASH,
                    {m_mime_col} AS ZANDROIDMIMETYPE
                FROM messages m
                WHERE m._id > 0 AND ({wa_type_col} != 0 OR {m_name_col} IS NOT NULL OR {m_url_col} IS NOT NULL)
            """)

    def _get_contacts_conn(self) -> Optional[sqlite3.Connection]:
        if not self.contacts_db_path or not os.path.isfile(self.contacts_db_path):
            return None
        return self._open_ro_sqlite(self.contacts_db_path)

    def _classify_media_ext(self, filename: str) -> str:
        ext = os.path.splitext(filename)[1].lower()
        if ext in (".opus", ".aac", ".mp3", ".m4a", ".ogg", ".wav", ".amr"):
            return "audio"
        if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic"):
            return "image"
        if ext in (".mp4", ".mov", ".3gp", ".avi", ".mkv", ".webm"):
            return "video"
        return "document"

    def get_file_sha256(self, abs_path: Optional[str]) -> Optional[str]:
        if not abs_path:
            return None
        if abs_path in self.sha256_by_abspath:
            return self.sha256_by_abspath[abs_path]
        try:
            h = hashlib.sha256()
            with open(abs_path, "rb") as fp:
                for chunk in iter(lambda: fp.read(65536), b""):
                    h.update(chunk)
            digest = h.hexdigest()
            self.sha256_by_abspath[abs_path] = digest
            return digest
        except OSError:
            return None

    def get_file_properties(self, abs_path: Optional[str]) -> Dict[str, Any]:
        """Extrai propriedades técnicas do arquivo no disco, incluindo dimensões, formato real, EXIF e GPS de fotos."""
        if not abs_path or not os.path.isfile(abs_path):
            return {}
        if abs_path in self.props_by_abspath:
            return self.props_by_abspath[abs_path]

        props: Dict[str, Any] = {
            "abs_path": abs_path,
            "filename": os.path.basename(abs_path),
            "ext": os.path.splitext(abs_path)[1].lower(),
        }

        try:
            st = os.stat(abs_path)
            props["size_bytes"] = st.st_size
            props["size_human"] = format_file_size(st.st_size)
            props["modified_at"] = _safe_dt_from_unix(st.st_mtime).strftime("%d/%m/%Y %H:%M:%S")
        except (OSError, ValueError, OverflowError):
            props["size_bytes"] = 0
            props["size_human"] = "0 B"
            props["modified_at"] = ""

        # Hashes SHA-256 e MD5
        try:
            h_sha = hashlib.sha256()
            h_md5 = hashlib.md5()
            with open(abs_path, "rb") as fp:
                for chunk in iter(lambda: fp.read(65536), b""):
                    h_sha.update(chunk)
                    h_md5.update(chunk)
            props["sha256"] = h_sha.hexdigest()
            props["md5"] = h_md5.hexdigest()
            self.sha256_by_abspath[abs_path] = props["sha256"]
        except OSError:
            props["sha256"] = None
            props["md5"] = None

        # Se for imagem e Pillow estiver disponível, extrai resolução, formato real, EXIF e GPS EXIF
        media_type = self._classify_media_ext(abs_path)
        if media_type == "image" and Image is not None:
            try:
                with Image.open(abs_path) as im:
                    w, h = im.size
                    props["image_format"] = im.format or "Desconhecido"
                    props["color_mode"] = im.mode or ""
                    props["width"] = w
                    props["height"] = h
                    props["dimensions"] = f"{w} × {h} px"
                    props["megapixels"] = f"{(w * h) / 1_000_000:.2f} MP"
                    props["aspect_ratio"] = round(w / h, 3) if h else None
                    props["is_progressive"] = bool(im.info.get("progressive"))

                    dpi = im.info.get("dpi")
                    if dpi and isinstance(dpi, (tuple, list)) and len(dpi) >= 2:
                        props["dpi"] = f"{int(dpi[0])} × {int(dpi[1])} DPI"

                    exif_dict: Dict[str, Any] = {}
                    exif_gps: Optional[Dict[str, Any]] = None
                    exif = im.getexif()
                    if exif and ExifTags is not None:
                        for k, v in exif.items():
                            tag_name = ExifTags.TAGS.get(k, str(k))
                            if tag_name in ("ExifOffset", "GPSInfo", "MakerNote", "UserComment"):
                                continue
                            exif_dict[str(tag_name)] = str(v)

                        # SubIFD EXIF (0x8769)
                        try:
                            sub_ifd = exif.get_ifd(0x8769)
                            for k, v in sub_ifd.items():
                                tag_name = ExifTags.TAGS.get(k, str(k))
                                if isinstance(v, bytes):
                                    try:
                                        v = v.decode("utf-8", errors="ignore").strip("\x00")
                                    except Exception:
                                        v = repr(v)
                                exif_dict[str(tag_name)] = str(v)
                        except Exception:
                            pass

                        # GPS IFD (0x8825)
                        try:
                            gps_ifd = exif.get_ifd(0x8825)
                            if gps_ifd:
                                gps_tags = {ExifTags.GPSTAGS.get(k, str(k)): v for k, v in gps_ifd.items()}
                                lat = _exif_dms_to_dd(gps_tags.get("GPSLatitude"), gps_tags.get("GPSLatitudeRef", "N"))
                                lon = _exif_dms_to_dd(gps_tags.get("GPSLongitude"), gps_tags.get("GPSLongitudeRef", "E"))
                                if lat is not None and lon is not None:
                                    exif_gps = {
                                        "latitude": lat,
                                        "longitude": lon,
                                        "altitude": str(gps_tags.get("GPSAltitude", "")),
                                    }
                        except Exception:
                            pass

                    props["exif"] = exif_dict
                    props["exif_gps"] = exif_gps
            except Exception:
                pass

        self.props_by_abspath[abs_path] = props
        return props

    def _index_media_files(self):
        self.media_by_relpath.clear()
        self.media_by_basename.clear()
        self.media_by_stem.clear()
        self.sha256_by_abspath.clear()
        self.props_by_abspath.clear()
        self.all_disk_files.clear()

        if not self.media_dir_path or not os.path.isdir(self.media_dir_path):
            return

        for root, _, files in os.walk(self.media_dir_path):
            for f in sorted(files):
                f_low = f.lower()
                if (
                    f.endswith(":Zone.Identifier")
                    or f.startswith(".")
                    or f_low.endswith((".sqlite", ".db", ".sqlite3", "-wal", "-shm", "-journal"))
                ):
                    continue
                abs_path = os.path.join(root, f)
                rel_to_media = os.path.relpath(abs_path, self.media_dir_path).replace("\\", "/")
                rel_with_prefix = f"Media/{rel_to_media}".lower()
                base_lower = f.lower()
                stem_lower = os.path.splitext(f)[0].lower()

                self.media_by_relpath[rel_to_media.lower()] = abs_path
                self.media_by_relpath[rel_with_prefix] = abs_path
                self.media_by_basename[base_lower] = abs_path
                self.media_by_stem[stem_lower] = abs_path

                file_props = self.get_file_properties(abs_path)

                self.all_disk_files.append({
                    "filename": f,
                    "rel_path": rel_to_media,
                    "abs_path": abs_path,
                    "media_type": self._classify_media_ext(f),
                    "ext": os.path.splitext(f)[1].lower(),
                    "size": file_props.get("size_bytes", 0),
                    "stem": stem_lower,
                    "sha256": file_props.get("sha256"),
                    "properties": file_props,
                })

    def resolve_media_path(self, db_local_path: Optional[str]) -> Optional[str]:
        """Resolve um ZMEDIALOCALPATH do banco para o arquivo real na pasta Media."""
        if not db_local_path:
            return None
        norm = db_local_path.replace("\\", "/").strip("/")
        norm_lower = norm.lower()

        if norm_lower in self.media_by_relpath:
            return self.media_by_relpath[norm_lower]

        base = os.path.basename(norm).lower()
        if base in self.media_by_basename:
            return self.media_by_basename[base]

        stem = os.path.splitext(base)[0].lower()
        if stem and stem in self.media_by_stem:
            return self.media_by_stem[stem]

        return None

    def _load_contacts(self):
        self.contacts_by_whatsapp_id.clear()
        conn = self._get_contacts_conn()
        if not conn:
            return
        try:
            cur = conn.cursor()
            tables = {
                r[0]
                for r in cur.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
            }
            if "wa_contacts" in tables:
                # Android wa.db
                cols = {r[1] for r in cur.execute("PRAGMA table_info(wa_contacts)").fetchall()}
                disp_col = "display_name" if "display_name" in cols else "NULL"
                given_col = "given_name" if "given_name" in cols else "NULL"
                wa_name_col = "wa_name" if "wa_name" in cols else "NULL"
                num_col = "number" if "number" in cols else "NULL"
                lbl_col = "phone_label" if "phone_label" in cols else "NULL"
                stat_col = "status" if "status" in cols else "NULL"

                rows = cur.execute(f"""
                    SELECT
                        _id AS contact_pk,
                        jid,
                        {disp_col} AS display_name,
                        {given_col} AS given_name,
                        {wa_name_col} AS wa_name,
                        {num_col} AS number,
                        {lbl_col} AS phone_label,
                        {stat_col} AS status_text
                    FROM wa_contacts
                    WHERE jid IS NOT NULL
                """).fetchall()
                for r in rows:
                    raw_jid = r["jid"] or ""
                    wa_id = clean_jid(raw_jid)
                    if wa_id:
                        full_n = r["display_name"] or r["given_name"] or r["wa_name"] or ""
                        self.contacts_by_whatsapp_id[wa_id] = {
                            "whatsapp_id": wa_id,
                            "raw_jid": raw_jid,
                            "phone": r["number"] or wa_id,
                            "label": r["phone_label"] or "",
                            "full_name": full_n,
                            "first_name": r["given_name"] or "",
                            "nickname": r["wa_name"] or "",
                            "status_text": r["status_text"] or "",
                        }
                        if r["wa_name"]:
                            self.pushnames_by_jid[raw_jid] = r["wa_name"]
                            self.pushnames_by_jid[wa_id] = r["wa_name"]
            else:
                # iOS Contacts.sqlite
                rows = cur.execute("""
                    SELECT
                        p.ZWHATSAPPID,
                        p.ZPHONE,
                        p.ZLABEL,
                        c.Z_PK AS contact_pk,
                        c.ZFULLNAME,
                        c.ZFIRSTNAME,
                        c.ZNICKNAME,
                        s.ZTEXT AS status_text
                    FROM ZWAPHONE p
                    LEFT JOIN ZWACONTACT c ON p.ZCONTACT = c.Z_PK
                    LEFT JOIN ZWASTATUS s ON p.ZSTATUS = s.Z_PK
                    WHERE p.ZWHATSAPPID IS NOT NULL
                """).fetchall()
                for r in rows:
                    wa_id = clean_jid(r["ZWHATSAPPID"])
                    if wa_id:
                        self.contacts_by_whatsapp_id[wa_id] = {
                            "whatsapp_id": wa_id,
                            "phone": r["ZPHONE"],
                            "label": r["ZLABEL"],
                            "full_name": r["ZFULLNAME"] or r["ZFIRSTNAME"] or "",
                            "first_name": r["ZFIRSTNAME"] or "",
                            "nickname": r["ZNICKNAME"] or "",
                            "status_text": r["status_text"] or "",
                        }
        except Exception:
            pass
        finally:
            conn.close()

    def _load_chat_metadata(self):
        self.pushnames_by_jid.clear()
        self.group_members_by_pk.clear()
        self.sessions_by_pk.clear()

        # Restaura pushnames vindos do wa.db caso seja Android
        for wa_id, cinfo in self.contacts_by_whatsapp_id.items():
            if cinfo.get("nickname"):
                self.pushnames_by_jid[wa_id] = cinfo["nickname"]
                if cinfo.get("raw_jid"):
                    self.pushnames_by_jid[cinfo["raw_jid"]] = cinfo["nickname"]

        conn = self._get_chat_conn()
        try:
            cur = conn.cursor()
            tables = {
                r[0]
                for r in cur.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
            }

            # Pushnames (iOS ZWAPROFILEPUSHNAME)
            if "ZWAPROFILEPUSHNAME" in tables:
                try:
                    for r in cur.execute("SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME WHERE ZJID IS NOT NULL").fetchall():
                        if r["ZPUSHNAME"]:
                            self.pushnames_by_jid[r["ZJID"]] = r["ZPUSHNAME"]
                            self.pushnames_by_jid[clean_jid(r["ZJID"])] = r["ZPUSHNAME"]
                except Exception:
                    pass

            # Group members (iOS ZWAGROUPMEMBER)
            if "ZWAGROUPMEMBER" in tables:
                try:
                    for r in cur.execute("SELECT Z_PK, ZCHATSESSION, ZMEMBERJID, ZCONTACTNAME, ZFIRSTNAME, ZISADMIN FROM ZWAGROUPMEMBER").fetchall():
                        jid = r["ZMEMBERJID"] or ""
                        c_jid = clean_jid(jid)
                        contact_info = self.contacts_by_whatsapp_id.get(c_jid, {})
                        display = (
                            r["ZCONTACTNAME"]
                            or r["ZFIRSTNAME"]
                            or contact_info.get("full_name")
                            or self.pushnames_by_jid.get(jid)
                            or self.pushnames_by_jid.get(c_jid)
                            or c_jid
                            or jid
                        )
                        self.group_members_by_pk[r["Z_PK"]] = {
                            "pk": r["Z_PK"],
                            "session_pk": r["ZCHATSESSION"],
                            "jid": jid,
                            "display_name": display,
                            "is_admin": bool(r["ZISADMIN"]),
                        }
                except Exception:
                    pass

            # Group members (Android Modern group_participant_user)
            if "group_participant_user" in tables and "jid" in tables and "chat" in tables:
                try:
                    for r in cur.execute("""
                        SELECT
                            gpu._id AS pk,
                            c._id AS session_pk,
                            uj.raw_string AS member_jid,
                            gpu.rank AS admin_rank
                        FROM group_participant_user gpu
                        JOIN jid gj ON gpu.group_jid_row_id = gj._id
                        JOIN chat c ON c.jid_row_id = gj._id
                        JOIN jid uj ON gpu.user_jid_row_id = uj._id
                    """).fetchall():
                        jid = r["member_jid"] or ""
                        c_jid = clean_jid(jid)
                        contact_info = self.contacts_by_whatsapp_id.get(c_jid, {})
                        display = (
                            contact_info.get("full_name")
                            or self.pushnames_by_jid.get(jid)
                            or self.pushnames_by_jid.get(c_jid)
                            or c_jid
                            or jid
                        )
                        self.group_members_by_pk[r["pk"]] = {
                            "pk": r["pk"],
                            "session_pk": r["session_pk"],
                            "jid": jid,
                            "display_name": display,
                            "is_admin": bool(r["admin_rank"] and int(r["admin_rank"]) > 0),
                        }
                except Exception:
                    pass
            elif "group_participants" in tables:
                try:
                    for idx_gp, r in enumerate(cur.execute("SELECT gjid, jid, admin FROM group_participants").fetchall(), start=1):
                        jid = r["jid"] or ""
                        c_jid = clean_jid(jid)
                        contact_info = self.contacts_by_whatsapp_id.get(c_jid, {})
                        display = (
                            contact_info.get("full_name")
                            or self.pushnames_by_jid.get(jid)
                            or self.pushnames_by_jid.get(c_jid)
                            or c_jid
                            or jid
                        )
                        self.group_members_by_pk[idx_gp] = {
                            "pk": idx_gp,
                            "session_pk": None,
                            "group_jid": r["gjid"],
                            "jid": jid,
                            "display_name": display,
                            "is_admin": bool(r["admin"] and int(r["admin"]) > 0),
                        }
                except Exception:
                    pass

            # Sessions + contagem de mensagens, última mensagem e mídias
            msg_counts = {}
            last_msg_by_sess = {}
            media_disk_counts = {}
            media_db_counts = {}
            for r in cur.execute("""
                SELECT m.ZCHATSESSION, COUNT(*) as cnt, MAX(m.ZMESSAGEDATE) as max_date
                FROM ZWAMESSAGE m
                GROUP BY m.ZCHATSESSION
            """).fetchall():
                if r["ZCHATSESSION"] is not None:
                    msg_counts[r["ZCHATSESSION"]] = r["cnt"]
                    last_msg_by_sess[r["ZCHATSESSION"]] = {"date": r["max_date"], "text": ""}

            # Busca texto da última mensagem por conversa quando ZLASTMESSAGETEXT não vem preenchido (ex: Android)
            if self.db_platform in ("android_modern", "android_legacy"):
                try:
                    for r in cur.execute("""
                        SELECT ZCHATSESSION, ZTEXT, ZMESSAGEDATE
                        FROM ZWAMESSAGE
                        WHERE Z_PK IN (
                            SELECT MAX(Z_PK) FROM ZWAMESSAGE GROUP BY ZCHATSESSION
                        )
                    """).fetchall():
                        s_pk = r["ZCHATSESSION"]
                        if s_pk is not None:
                            last_msg_by_sess[s_pk] = {
                                "date": r["ZMESSAGEDATE"] or (last_msg_by_sess.get(s_pk) or {}).get("date"),
                                "text": r["ZTEXT"] or "",
                            }
                except Exception:
                    pass

            for r in cur.execute("""
                SELECT m.ZCHATSESSION, mi.ZMEDIALOCALPATH
                FROM ZWAMESSAGE m
                JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
                WHERE mi.ZMEDIALOCALPATH IS NOT NULL
            """).fetchall():
                sess_pk = r["ZCHATSESSION"]
                if sess_pk is None:
                    continue
                media_db_counts[sess_pk] = media_db_counts.get(sess_pk, 0) + 1
                if self.resolve_media_path(r["ZMEDIALOCALPATH"]):
                    media_disk_counts[sess_pk] = media_disk_counts.get(sess_pk, 0) + 1

            for r in cur.execute("""
                SELECT
                    Z_PK, ZCONTACTJID, ZPARTNERNAME, ZMESSAGECOUNTER,
                    ZLASTMESSAGEDATE, ZLASTMESSAGETEXT, ZGROUPINFO, ZSESSIONTYPE, ZARCHIVED
                FROM ZWACHATSESSION
            """).fetchall():
                pk = r["Z_PK"]
                jid = r["ZCONTACTJID"] or ""
                c_jid = clean_jid(jid)
                is_group = "@g.us" in jid or r["ZGROUPINFO"] is not None or r["ZSESSIONTYPE"] == 1
                contact_info = self.contacts_by_whatsapp_id.get(c_jid, {})
                partner_name = (
                    r["ZPARTNERNAME"]
                    or contact_info.get("full_name")
                    or self.pushnames_by_jid.get(jid)
                    or self.pushnames_by_jid.get(c_jid)
                    or jid
                )
                fallback_last = last_msg_by_sess.get(pk, {})
                raw_last_date = r["ZLASTMESSAGEDATE"] or fallback_last.get("date")
                date_info = convert_apple_timestamp(raw_last_date)
                last_txt = r["ZLASTMESSAGETEXT"] or fallback_last.get("text") or ""

                self.sessions_by_pk[pk] = {
                    "pk": pk,
                    "jid": jid,
                    "clean_jid": c_jid,
                    "name": partner_name,
                    "contact_full_name": contact_info.get("full_name", ""),
                    "contact_status": contact_info.get("status_text", ""),
                    "is_group": is_group,
                    "message_count": msg_counts.get(pk, r["ZMESSAGECOUNTER"] or 0),
                    "media_db_count": media_db_counts.get(pk, 0),
                    "media_disk_count": media_disk_counts.get(pk, 0),
                    "last_message_text": last_txt,
                    "last_message_date": date_info,
                    "archived": bool(r["ZARCHIVED"]),
                }

            # Vincula session_pk aos group_participants do Android Legacy se necessário
            if self.group_members_by_pk:
                jid_to_sess_pk = {s["jid"]: s["pk"] for s in self.sessions_by_pk.values() if s.get("jid")}
                for gm in self.group_members_by_pk.values():
                    if gm.get("session_pk") is None and gm.get("group_jid") in jid_to_sess_pk:
                        gm["session_pk"] = jid_to_sess_pk[gm["group_jid"]]
        finally:
            conn.close()

    def resolve_sender_name(self, row: sqlite3.Row) -> str:
        if row["ZISFROMME"] == 1:
            return "Você"
        gm_pk = row["ZGROUPMEMBER"]
        if gm_pk and gm_pk in self.group_members_by_pk:
            return self.group_members_by_pk[gm_pk]["display_name"]
        if row["ZPUSHNAME"]:
            return row["ZPUSHNAME"]
        from_jid = row["ZFROMJID"] or ""
        c_jid = clean_jid(from_jid)
        if c_jid in self.contacts_by_whatsapp_id and self.contacts_by_whatsapp_id[c_jid]["full_name"]:
            return self.contacts_by_whatsapp_id[c_jid]["full_name"]
        if from_jid in self.pushnames_by_jid:
            return self.pushnames_by_jid[from_jid]
        if c_jid in self.pushnames_by_jid:
            return self.pushnames_by_jid[c_jid]
        sess = self.sessions_by_pk.get(row["ZCHATSESSION"])
        if sess and not sess["is_group"]:
            return sess["name"]
        return c_jid or from_jid or "Desconhecido"

    def format_message_row(self, row: sqlite3.Row) -> Dict[str, Any]:
        sess_pk = row["ZCHATSESSION"]
        sess = self.sessions_by_pk.get(sess_pk, {})
        row_keys = row.keys()
        media_local_path = row["ZMEDIALOCALPATH"] if "ZMEDIALOCALPATH" in row_keys else None
        resolved_disk_path = self.resolve_media_path(media_local_path)
        media_info = None

        if row["ZMEDIAITEM"] is not None or media_local_path:
            filename = os.path.basename(resolved_disk_path or media_local_path or "")
            msg_type = row["ZMESSAGETYPE"]
            media_type = self._classify_media_ext(filename) if filename else ("location" if msg_type == 5 else "unknown")
            rel_disk = (
                os.path.relpath(resolved_disk_path, self.media_dir_path).replace("\\", "/")
                if resolved_disk_path and self.media_dir_path
                else None
            )
            disk_props = self.get_file_properties(resolved_disk_path) if resolved_disk_path else {}
            sha256_hex = disk_props.get("sha256") or (self.get_file_sha256(resolved_disk_path) if resolved_disk_path else None)
            android_db_sha256 = (
                decode_android_b64_sha256(row["ZANDROIDFILEHASH"])
                if "ZANDROIDFILEHASH" in row_keys and row["ZANDROIDFILEHASH"]
                else None
            )
            if not sha256_hex and android_db_sha256:
                sha256_hex = android_db_sha256
            vcard_str = row["ZVCARDSTRING"] if "ZVCARDSTRING" in row_keys else None
            if not sha256_hex and vcard_str:
                sha256_hex = hashlib.sha256(str(vcard_str).encode("utf-8", errors="ignore")).hexdigest()

            raw_lat = row["ZLATITUDE"] if "ZLATITUDE" in row_keys else None
            raw_lon = row["ZLONGITUDE"] if "ZLONGITUDE" in row_keys else None
            raw_acc = row["ZHACCURACY"] if "ZHACCURACY" in row_keys else None

            # Verifica se ZLATITUDE / ZLONGITUDE são coordenadas GPS reais (-90..90, -180..180) ou dimensões em pixels salvas pelo WhatsApp iOS
            db_gps_lat: Optional[float] = None
            db_gps_lon: Optional[float] = None
            db_dimensions: Optional[str] = None

            if raw_lat is not None and raw_lon is not None:
                try:
                    lat_f = float(raw_lat)
                    lon_f = float(raw_lon)
                    if (lat_f != 0.0 or lon_f != 0.0):
                        if msg_type == 5 or (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
                            db_gps_lat = lat_f
                            db_gps_lon = lon_f
                        elif lat_f > 0 and lon_f > 0:
                            db_dimensions = f"{int(lon_f)} × {int(lat_f)} px"
                except (ValueError, TypeError):
                    pass

            exif_gps = disk_props.get("exif_gps")
            final_lat = exif_gps["latitude"] if exif_gps else db_gps_lat
            final_lon = exif_gps["longitude"] if exif_gps else db_gps_lon
            gps_source = (
                "Metadados EXIF da Foto"
                if exif_gps
                else ("Banco de Dados WhatsApp (ZWAMEDIAITEM)" if db_gps_lat is not None else None)
            )

            gps_info = None
            if final_lat is not None and final_lon is not None:
                delta = 0.005
                bbox = f"{final_lon - delta},{final_lat - delta},{final_lon + delta},{final_lat + delta}"
                gps_info = {
                    "has_gps": True,
                    "latitude": final_lat,
                    "longitude": final_lon,
                    "accuracy": raw_acc,
                    "source": gps_source,
                    "maps_url": f"https://www.google.com/maps?q={final_lat},{final_lon}",
                    "osm_embed_url": f"https://www.openstreetmap.org/export/embed.html?bbox={bbox}&layer=mapnik&marker={final_lat},{final_lon}",
                }

            db_file_size = row["ZFILESIZE"] if "ZFILESIZE" in row_keys else None
            media_url = row["ZMEDIAURL"] if "ZMEDIAURL" in row_keys else None
            media_url_date = convert_apple_timestamp(row["ZMEDIAURLDATE"])["formatted"] if "ZMEDIAURLDATE" in row_keys and row["ZMEDIAURLDATE"] else ""

            properties = {
                "filename": filename or (f"Localização GPS #{row['ZMEDIAITEM']}" if msg_type == 5 else ""),
                "media_type": media_type,
                "on_disk": bool(resolved_disk_path),
                "abs_path": resolved_disk_path or "",
                "disk_rel_path": rel_disk or "",
                "db_local_path": media_local_path or "",
                "media_url": media_url or "",
                "media_url_date": media_url_date,
                "sha256": sha256_hex or "",
                "md5": disk_props.get("md5", ""),
                "size_bytes": disk_props.get("size_bytes") or db_file_size or 0,
                "size_human": disk_props.get("size_human") or (format_file_size(db_file_size) if db_file_size else ""),
                "modified_at": disk_props.get("modified_at", ""),
                "image_format": disk_props.get("image_format", ""),
                "color_mode": disk_props.get("color_mode", ""),
                "dimensions": disk_props.get("dimensions") or db_dimensions or "",
                "db_dimensions": db_dimensions or "",
                "megapixels": disk_props.get("megapixels", ""),
                "aspect_ratio": disk_props.get("aspect_ratio") or (round(float(row["ZASPECTRATIO"]), 3) if "ZASPECTRATIO" in row_keys and row["ZASPECTRATIO"] else None),
                "dpi": disk_props.get("dpi", ""),
                "is_progressive": disk_props.get("is_progressive", False),
                "exif": disk_props.get("exif", {}),
                "gps": gps_info,
            }

            media_info = {
                "media_pk": row["ZMEDIAITEM"],
                "db_path": media_local_path,
                "on_disk": bool(resolved_disk_path),
                "disk_rel_path": rel_disk,
                "url": f"/api/media/file?path={rel_disk}" if rel_disk else None,
                "filename": filename,
                "media_type": media_type,
                "sha256": sha256_hex,
                "title": row["ZTITLE"] if "ZTITLE" in row_keys else None,
                "duration": row["ZMOVIEDURATION"] if "ZMOVIEDURATION" in row_keys else None,
                "file_size": db_file_size,
                "vcard_name": row["ZVCARDNAME"] if "ZVCARDNAME" in row_keys else None,
                "vcard_string": vcard_str,
                "latitude": final_lat,
                "longitude": final_lon,
                "gps": gps_info,
                "properties": properties,
            }

        return {
            "pk": row["Z_PK"],
            "session_pk": sess_pk,
            "session_name": sess.get("name", f"Chat #{sess_pk}"),
            "is_group": sess.get("is_group", False),
            "is_from_me": bool(row["ZISFROMME"]),
            "sender_name": self.resolve_sender_name(row),
            "from_jid": row["ZFROMJID"],
            "to_jid": row["ZTOJID"],
            "text": row["ZTEXT"] or "",
            "message_type": row["ZMESSAGETYPE"],
            "group_event_type": row["ZGROUPEVENTTYPE"],
            "sort": row["ZSORT"],
            "starred": bool(row["ZSTARRED"]),
            "stanza_id": row["ZSTANZAID"] if "ZSTANZAID" in row_keys else None,
            "message_status": row["ZMESSAGESTATUS"] if "ZMESSAGESTATUS" in row_keys else None,
            "flags": row["ZFLAGS"] if "ZFLAGS" in row_keys else None,
            "date": convert_apple_timestamp(row["ZMESSAGEDATE"]),
            "sent_date": convert_apple_timestamp(row["ZSENTDATE"]) if "ZSENTDATE" in row_keys else None,
            "media": media_info,
        }

    def _compute_db_integrity(self, db_path: str) -> Optional[Dict[str, Any]]:
        if not db_path or not os.path.isfile(db_path):
            return None
        try:
            st = os.stat(db_path)
            h_sha = hashlib.sha256()
            h_md5 = hashlib.md5()
            with open(db_path, "rb") as fp:
                for chunk in iter(lambda: fp.read(65536), b""):
                    h_sha.update(chunk)
                    h_md5.update(chunk)
            return {
                "filename": os.path.basename(db_path),
                "abs_path": db_path,
                "size_bytes": st.st_size,
                "size_human": format_file_size(st.st_size),
                "modified_at": _safe_dt_from_unix(st.st_mtime).strftime("%d/%m/%Y %H:%M:%S (UTC-3)"),
                "sha256": h_sha.hexdigest(),
                "md5": h_md5.hexdigest(),
                "access_mode": "SQLite URI Read-Only (file:...?mode=ro)",
            }
        except Exception:
            return None

    def _load_forensic_metadata(self):
        chat_integrity = self._compute_db_integrity(self.chat_db_path)
        contacts_integrity = self._compute_db_integrity(self.contacts_db_path)

        z_metadata_info: Dict[str, Any] = {}
        temporal_bounds: Dict[str, Any] = {}
        direction_stats: Dict[str, Any] = {}

        conn = self._get_chat_conn()
        try:
            cur = conn.cursor()
            if self.db_platform == "ios":
                try:
                    meta_row = cur.execute("SELECT Z_VERSION, Z_UUID, Z_PLIST FROM Z_METADATA LIMIT 1").fetchone()
                    if meta_row:
                        z_metadata_info["z_version"] = meta_row["Z_VERSION"]
                        z_metadata_info["z_uuid"] = meta_row["Z_UUID"]
                        if meta_row["Z_PLIST"]:
                            plist_data = plistlib.loads(meta_row["Z_PLIST"])
                            z_metadata_info["store_type"] = plist_data.get("NSStoreType", "SQLite (iOS CoreData)")
                            z_metadata_info["model_versions"] = plist_data.get("NSStoreModelVersionIdentifiers", [])
                            z_metadata_info["persistence_framework_version"] = plist_data.get("NSPersistenceFrameworkVersion")
                            z_metadata_info["auto_vacuum"] = plist_data.get("_NSAutoVacuumLevel")
                except Exception:
                    pass
            else:
                z_metadata_info["store_type"] = (
                    "Android SQLite (msgstore.db — Schema Normalizado Moderno)"
                    if self.db_platform == "android_modern"
                    else "Android SQLite (msgstore.db — Schema Clássico messages)"
                )
                try:
                    uv = cur.execute("PRAGMA user_version").fetchone()[0]
                    z_metadata_info["z_version"] = uv
                    props_dict = {}
                    for pr in cur.execute("SELECT key, value FROM props LIMIT 30").fetchall():
                        props_dict[str(pr[0])] = str(pr[1])
                    if props_dict:
                        z_metadata_info["android_props"] = props_dict
                        z_metadata_info["z_uuid"] = props_dict.get("fts_index_start") or props_dict.get("version") or f"Android user_version={uv}"
                except Exception:
                    z_metadata_info["z_uuid"] = f"Android ({self.db_platform})"

            try:
                bounds_row = cur.execute("""
                    SELECT
                        MIN(CASE WHEN ZMESSAGEDATE >= 1000000 THEN ZMESSAGEDATE WHEN ZMESSAGEDATE > 0 THEN ZMESSAGEDATE * 10000 ELSE NULL END) AS min_ts,
                        MAX(CASE WHEN ZMESSAGEDATE >= 1000000 THEN ZMESSAGEDATE WHEN ZMESSAGEDATE > 0 THEN ZMESSAGEDATE * 10000 ELSE NULL END) AS max_ts,
                        SUM(CASE WHEN ZISFROMME = 1 THEN 1 ELSE 0 END) AS sent_count,
                        SUM(CASE WHEN ZISFROMME = 0 THEN 1 ELSE 0 END) AS received_count,
                        SUM(CASE WHEN ZSTARRED = 1 THEN 1 ELSE 0 END) AS starred_count,
                        SUM(CASE WHEN ZMEDIAITEM IS NOT NULL THEN 1 ELSE 0 END) AS media_msg_count,
                        COUNT(*) AS total_count
                    FROM ZWAMESSAGE
                """).fetchone()
                if bounds_row:
                    temporal_bounds = {
                        "first_message": convert_apple_timestamp(bounds_row["min_ts"]),
                        "last_message": convert_apple_timestamp(bounds_row["max_ts"]),
                    }
                    direction_stats = {
                        "total_messages": bounds_row["total_count"] or 0,
                        "sent_by_owner": bounds_row["sent_count"] or 0,
                        "received_by_owner": bounds_row["received_count"] or 0,
                        "starred_messages": bounds_row["starred_count"] or 0,
                        "media_messages_db": bounds_row["media_msg_count"] or 0,
                    }
            except Exception:
                pass
        finally:
            conn.close()

        platform_label = (
            "iOS (ChatStorage.sqlite + Contacts.sqlite)"
            if self.db_platform == "ios"
            else (
                "Android Moderno (msgstore.db + wa.db)"
                if self.db_platform == "android_modern"
                else "Android Legado (msgstore.db + wa.db)"
            )
        )

        # Verifica arquivos auxiliares SQLite (-wal, -shm, -journal) para auditoria pericial de transações pendentes
        wal_journal_files: List[Dict[str, Any]] = []
        for db_p in [self.chat_db_path, self.contacts_db_path]:
            if not db_p:
                continue
            for suffix in ("-wal", "-shm", "-journal"):
                aux_p = db_p + suffix
                if os.path.isfile(aux_p):
                    aux_int = self._compute_db_integrity(aux_p)
                    if aux_int:
                        aux_int["aux_type"] = suffix.lstrip("-").upper()
                        wal_journal_files.append(aux_int)

        self.forensic_metadata = {
            "examiner_tool": "WhatsApp Forensic SQLite & Media Workstation",
            "creator": "Rafael Brown",
            "platform": self.db_platform,
            "platform_label": platform_label,
            "access_guarantee": "Read-Only (SQLite URI mode=ro — Nenhuma escrita realizada na evidência)",
            "chat_db_integrity": chat_integrity,
            "contacts_db_integrity": contacts_integrity,
            "wal_journal_files": wal_journal_files,
            "coredata_metadata": z_metadata_info,
            "temporal_bounds": temporal_bounds,
            "direction_stats": direction_stats,
        }

    def _capture_baseline_manifest(self):
        """Registra um snapshot criptográfico de todos os arquivos no momento do carregamento inicial."""
        files_map: Dict[str, Dict[str, Any]] = {}
        chat_int = self.forensic_metadata.get("chat_db_integrity")
        if chat_int and chat_int.get("abs_path"):
            files_map[chat_int["abs_path"]] = {
                "role": "Banco ChatStorage / msgstore",
                "filename": chat_int["filename"],
                "sha256": chat_int["sha256"],
                "size_bytes": chat_int["size_bytes"],
                "modified_at": chat_int["modified_at"],
            }
        contacts_int = self.forensic_metadata.get("contacts_db_integrity")
        if contacts_int and contacts_int.get("abs_path"):
            files_map[contacts_int["abs_path"]] = {
                "role": "Banco Contacts / wa.db",
                "filename": contacts_int["filename"],
                "sha256": contacts_int["sha256"],
                "size_bytes": contacts_int["size_bytes"],
                "modified_at": contacts_int["modified_at"],
            }
        for aux_f in self.forensic_metadata.get("wal_journal_files", []):
            if aux_f.get("abs_path"):
                files_map[aux_f["abs_path"]] = {
                    "role": f"SQLite Auxiliar ({aux_f.get('aux_type', 'WAL/Journal')})",
                    "filename": aux_f["filename"],
                    "sha256": aux_f["sha256"],
                    "size_bytes": aux_f["size_bytes"],
                    "modified_at": aux_f["modified_at"],
                }
        for df in self.all_disk_files:
            ap = df["abs_path"]
            files_map[ap] = {
                "role": f"Mídia ({df['media_type']})",
                "filename": df["filename"],
                "rel_path": df["rel_path"],
                "sha256": df.get("sha256"),
                "size_bytes": df.get("size", 0),
                "modified_at": (df.get("properties") or {}).get("modified_at", ""),
            }
        self.baseline_manifest = {
            "captured_at": datetime.now(tz=BRT_TZ).strftime("%d/%m/%Y %H:%M:%S (UTC-3)"),
            "total_monitored_files": len(files_map),
            "files": files_map,
        }

    def verify_live_baseline(self) -> Dict[str, Any]:
        """Re-calcula os hashes SHA-256 em tempo real no disco e compara com o baseline inicial para detectar se algum arquivo foi modificado, substituído, adicionado ou apagado."""
        baseline_files = self.baseline_manifest.get("files", {})
        modified_files = []
        missing_files = []
        added_files = []
        intact_count = 0

        for abs_p, meta in baseline_files.items():
            if not os.path.isfile(abs_p):
                missing_files.append({
                    "abs_path": abs_p,
                    "filename": meta["filename"],
                    "role": meta["role"],
                    "expected_sha256": meta["sha256"],
                })
                continue
            try:
                st = os.stat(abs_p)
                h = hashlib.sha256()
                with open(abs_p, "rb") as fp:
                    for chunk in iter(lambda: fp.read(65536), b""):
                        h.update(chunk)
                curr_sha = h.hexdigest()
                if curr_sha != meta["sha256"] or st.st_size != meta["size_bytes"]:
                    modified_files.append({
                        "abs_path": abs_p,
                        "filename": meta["filename"],
                        "role": meta["role"],
                        "expected_sha256": meta["sha256"],
                        "current_sha256": curr_sha,
                        "expected_size": meta["size_bytes"],
                        "current_size": st.st_size,
                    })
                else:
                    intact_count += 1
            except OSError:
                missing_files.append({
                    "abs_path": abs_p,
                    "filename": meta["filename"],
                    "role": meta["role"],
                    "expected_sha256": meta["sha256"],
                })

        # Verifica se surgiram arquivos novos na pasta Media
        if self.media_dir_path and os.path.isdir(self.media_dir_path):
            for root, _, files in os.walk(self.media_dir_path):
                for f in sorted(files):
                    f_low = f.lower()
                    if (
                        f.endswith(":Zone.Identifier")
                        or f.startswith(".")
                        or f_low.endswith((".sqlite", ".db", ".sqlite3", "-wal", "-shm", "-journal"))
                    ):
                        continue
                    ap = os.path.join(root, f)
                    if ap not in baseline_files:
                        added_files.append({
                            "abs_path": ap,
                            "filename": f,
                            "rel_path": os.path.relpath(ap, self.media_dir_path).replace("\\", "/"),
                        })

        is_clean = (len(modified_files) == 0 and len(missing_files) == 0 and len(added_files) == 0)
        return {
            "verified_at": datetime.now(tz=BRT_TZ).strftime("%d/%m/%Y %H:%M:%S (UTC-3)"),
            "baseline_captured_at": self.baseline_manifest.get("captured_at", ""),
            "total_monitored": len(baseline_files),
            "intact_count": intact_count,
            "is_intact": is_clean,
            "modified_files": modified_files,
            "missing_files": missing_files,
            "added_files": added_files,
        }

    def get_status(self) -> Dict[str, Any]:
        audio_cnt = sum(1 for f in self.all_disk_files if f["media_type"] == "audio")
        image_cnt = sum(1 for f in self.all_disk_files if f["media_type"] == "image")
        other_cnt = len(self.all_disk_files) - audio_cnt - image_cnt
        total_msgs = sum(s["message_count"] for s in self.sessions_by_pk.values())
        group_chats = sum(1 for s in self.sessions_by_pk.values() if s["is_group"])
        return {
            "base_dir": self.base_dir,
            "chat_db": self.chat_db_path,
            "contacts_db": self.contacts_db_path,
            "media_dir": self.media_dir_path,
            "platform": self.db_platform,
            "platform_label": self.forensic_metadata.get("platform_label", "iOS"),
            "forensic": self.forensic_metadata,
            "stats": {
                "total_chats": len(self.sessions_by_pk),
                "group_chats": group_chats,
                "individual_chats": len(self.sessions_by_pk) - group_chats,
                "total_messages": total_msgs,
                "total_contacts": len(self.contacts_by_whatsapp_id),
                "disk_media_total": len(self.all_disk_files),
                "disk_audio_count": audio_cnt,
                "disk_image_count": image_cnt,
                "disk_other_count": other_cnt,
            },
        }


# Instância global do gerenciador de dados
data_manager = DataManager()

app = FastAPI(title="WhatsApp SQLite & Media Viewer")


class ConfigPayload(BaseModel):
    base_dir: Optional[str] = ""
    chat_db: Optional[str] = ""
    contacts_db: Optional[str] = ""
    media_dir: Optional[str] = ""


@app.get("/", response_class=HTMLResponse)
def index_page():
    html_path = Path(__file__).parent / "static" / "index.html"
    if not html_path.exists():
        raise HTTPException(status_code=404, detail="Arquivo static/index.html não encontrado.")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    svg_icon = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect width="64" height="64" rx="14" fill="#00a884"/>'
        '<circle cx="28" cy="28" r="14" fill="none" stroke="#0b141a" stroke-width="5"/>'
        '<line x1="38" y1="38" x2="52" y2="52" stroke="#0b141a" stroke-width="6" stroke-linecap="round"/>'
        '</svg>'
    )
    return Response(content=svg_icon, media_type="image/svg+xml")


@app.get("/api/status")
def api_status():
    return data_manager.get_status()


@app.post("/api/shutdown")
def api_shutdown():
    """Desliga o servidor FastAPI/Uvicorn de forma limpa (compatível com Windows, Linux e macOS)."""
    def _do_shutdown():
        if _uvicorn_server is not None:
            _uvicorn_server.should_exit = True
            # Fallback de segurança caso alguma conexão keep-alive impeça o encerramento imediato
            threading.Timer(2.5, lambda: os._exit(0)).start()
        elif os.name == "nt":
            os._exit(0)
        else:
            import signal
            os.kill(os.getpid(), signal.SIGTERM)

    threading.Timer(0.4, _do_shutdown).start()
    return {"ok": True, "message": "Servidor encerrado com segurança."}


@app.post("/api/config")
def api_update_config(payload: ConfigPayload):
    try:
        status = data_manager.configure(
            base_dir=payload.base_dir or "",
            chat_db=payload.chat_db or "",
            contacts_db=payload.contacts_db or "",
            media_dir=payload.media_dir or "",
        )
        return {"ok": True, "status": status}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/browse-folder")
def api_browse_folder():
    """Abre um seletor de pasta nativo (Tkinter ou Zenity) quando solicitado pela interface Web."""
    selected = open_native_folder_dialog(initial_dir=data_manager.base_dir or os.getcwd())
    if not selected:
        return {"ok": False, "cancelled": True}
    detected = auto_detect_paths(selected)
    return {"ok": True, "detected": detected}


@app.get("/api/chats")
def api_list_chats(
    q: str = Query("", description="Filtro por nome ou JID"),
    only_with_media: bool = Query(False, description="Apenas conversas com mídia no disco"),
    only_groups: bool = Query(False, description="Apenas grupos"),
):
    chats = list(data_manager.sessions_by_pk.values())
    if q.strip():
        q_norm = normalize_search_text(q.strip())
        chats = [
            c for c in chats
            if q_norm in normalize_search_text(c["name"])
            or q_norm in normalize_search_text(c["jid"])
            or q_norm in normalize_search_text(c["contact_full_name"])
            or q_norm in normalize_search_text(c["last_message_text"])
        ]
    if only_with_media:
        chats = [c for c in chats if c["media_disk_count"] > 0]
    if only_groups:
        chats = [c for c in chats if c["is_group"]]

    chats.sort(key=lambda c: (c["last_message_date"]["unix"] or 0, c["message_count"]), reverse=True)
    return {"total": len(chats), "chats": chats}


@app.get("/api/chats/{session_pk}/info")
def api_chat_info(session_pk: int):
    sess = data_manager.sessions_by_pk.get(session_pk)
    if not sess:
        raise HTTPException(status_code=404, detail="Conversa não encontrada")

    members = [
        m for m in data_manager.group_members_by_pk.values()
        if m["session_pk"] == session_pk
    ]
    contact = data_manager.contacts_by_whatsapp_id.get(sess["clean_jid"])
    return {
        "session": sess,
        "contact": contact,
        "members": members,
    }


@app.get("/api/chats/{session_pk}/messages")
def api_chat_messages(
    session_pk: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(150, ge=1, le=2000),
    around_pk: Optional[int] = Query(None, description="Centralizar em torno de uma mensagem específica"),
):
    if session_pk not in data_manager.sessions_by_pk:
        raise HTTPException(status_code=404, detail="Conversa não encontrada")

    conn = data_manager._get_chat_conn()
    try:
        cur = conn.cursor()
        total = cur.execute(
            "SELECT COUNT(*) FROM ZWAMESSAGE WHERE ZCHATSESSION = ?",
            (session_pk,),
        ).fetchone()[0]

        if around_pk is not None:
            # Usa índice em cache por conversa ou consulta rápida para achar a posição 0-based de around_pk
            cache_key = ("chat_pks", session_pk)
            all_pks = data_manager.query_cache.get(cache_key)
            if all_pks is None:
                all_pks = [
                    r[0]
                    for r in cur.execute(
                        "SELECT Z_PK FROM ZWAMESSAGE WHERE ZCHATSESSION = ? ORDER BY ZSORT ASC, Z_PK ASC",
                        (session_pk,),
                    ).fetchall()
                ]
                data_manager.query_cache[cache_key] = all_pks
            if around_pk in all_pks:
                idx = all_pks.index(around_pk)
                offset = max(0, idx - (limit // 2))

        rows = cur.execute("""
            SELECT
                m.*,
                mi.ZMEDIALOCALPATH,
                mi.ZTITLE,
                mi.ZMOVIEDURATION,
                mi.ZFILESIZE,
                mi.ZVCARDNAME,
                mi.ZVCARDSTRING,
                mi.ZLATITUDE,
                mi.ZLONGITUDE,
                mi.ZHACCURACY,
                mi.ZASPECTRATIO,
                mi.ZMEDIAURL,
                mi.ZMEDIAURLDATE,
                mi.ZMEDIAORIGIN
            FROM ZWAMESSAGE m
            LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
            WHERE m.ZCHATSESSION = ?
            ORDER BY m.ZSORT ASC, m.Z_PK ASC
            LIMIT ? OFFSET ?
        """, (session_pk, limit, offset)).fetchall()

        messages = [data_manager.format_message_row(r) for r in rows]
        return {
            "session": data_manager.sessions_by_pk[session_pk],
            "total": total,
            "offset": offset,
            "limit": limit,
            "around_pk": around_pk,
            "messages": messages,
        }
    finally:
        conn.close()


@app.get("/api/search/messages")
def api_search_messages(
    q: str = Query("", description="Texto para pesquisar nas mensagens (insensível a acentos e maiúsculas/minúsculas)"),
    session_pk: Optional[int] = Query(None, description="Filtrar por conversa"),
    limit: int = Query(200, ge=1, le=1000),
):
    q_clean = q.strip()
    if not q_clean:
        return {"total": 0, "results": []}

    q_norm = normalize_search_text(q_clean)
    conn = data_manager._get_chat_conn()
    try:
        cur = conn.cursor()
        # Índice normalizado em memória (NFD sem acentos) para busca instantânea e 100% insensível a acentuação
        msg_idx = data_manager.query_cache.get("msg_search_index")
        if msg_idx is None:
            raw_idx_rows = cur.execute("""
                SELECT
                    m.Z_PK,
                    m.ZCHATSESSION,
                    m.ZMESSAGEDATE,
                    COALESCE(m.ZTEXT, '') || ' ' || COALESCE(mi.ZTITLE, '') || ' ' || COALESCE(mi.ZVCARDNAME, '') AS full_txt
                FROM ZWAMESSAGE m
                LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
                WHERE (m.ZTEXT IS NOT NULL OR mi.ZTITLE IS NOT NULL OR mi.ZVCARDNAME IS NOT NULL)
                ORDER BY m.ZMESSAGEDATE DESC, m.Z_PK DESC
            """).fetchall()
            msg_idx = [
                (r["Z_PK"], r["ZCHATSESSION"], normalize_search_text(r["full_txt"]))
                for r in raw_idx_rows
            ]
            data_manager.query_cache["msg_search_index"] = msg_idx

        matched_pks: List[int] = []
        for pk, s_pk, norm_txt in msg_idx:
            if session_pk is not None and s_pk != session_pk:
                continue
            if q_norm in norm_txt:
                matched_pks.append(pk)
                if len(matched_pks) >= limit:
                    break

        if not matched_pks:
            return {"query": q_clean, "total": 0, "results": []}

        placeholders = ",".join("?" for _ in matched_pks)
        rows = cur.execute(f"""
            SELECT
                m.*,
                mi.ZMEDIALOCALPATH,
                mi.ZTITLE,
                mi.ZMOVIEDURATION,
                mi.ZFILESIZE,
                mi.ZVCARDNAME,
                mi.ZVCARDSTRING,
                mi.ZLATITUDE,
                mi.ZLONGITUDE,
                mi.ZHACCURACY,
                mi.ZASPECTRATIO,
                mi.ZMEDIAURL,
                mi.ZMEDIAURLDATE,
                mi.ZMEDIAORIGIN
            FROM ZWAMESSAGE m
            LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
            WHERE m.Z_PK IN ({placeholders})
            ORDER BY m.ZMESSAGEDATE DESC, m.Z_PK DESC
        """, matched_pks).fetchall()

        results = [data_manager.format_message_row(r) for r in rows]
        return {"query": q_clean, "total": len(results), "results": results}
    finally:
        conn.close()


def _get_cached_text_rows(cur: sqlite3.Cursor) -> List[ sqlite3.Row]:
    """Retorna apenas (Z_PK, ZTEXT) em cache para evitar JOINs de 30 colunas nas 29 mil mensagens durante varreduras de regex."""
    rows = data_manager.query_cache.get("raw_text_rows")
    if rows is None:
        rows = cur.execute(
            "SELECT Z_PK, ZTEXT FROM ZWAMESSAGE WHERE ZTEXT IS NOT NULL ORDER BY Z_PK ASC"
        ).fetchall()
        data_manager.query_cache["raw_text_rows"] = rows
    return rows


def _fetch_joined_rows_by_pks(cur: sqlite3.Cursor, pks: List[int], desc: bool = False) -> Dict[int, sqlite3.Row]:
    """Busca as colunas completas de ZWAMESSAGE + ZWAMEDIAITEM apenas para os Z_PKs que deram match nas regexes."""
    if not pks:
        return {}
    out: Dict[int, sqlite3.Row] = {}
    # Divide em lotes de 900 para respeitar SQLITE_MAX_VARIABLE_NUMBER
    for i in range(0, len(pks), 900):
        chunk = pks[i:i + 900]
        placeholders = ",".join("?" for _ in chunk)
        rows = cur.execute(f"""
            SELECT
                m.*,
                mi.ZMEDIALOCALPATH,
                mi.ZTITLE,
                mi.ZMOVIEDURATION,
                mi.ZFILESIZE,
                mi.ZVCARDNAME,
                mi.ZVCARDSTRING,
                mi.ZLATITUDE,
                mi.ZLONGITUDE,
                mi.ZHACCURACY,
                mi.ZASPECTRATIO,
                mi.ZMEDIAURL,
                mi.ZMEDIAURLDATE,
                mi.ZMEDIAORIGIN
            FROM ZWAMESSAGE m
            LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
            WHERE m.Z_PK IN ({placeholders})
        """, chunk).fetchall()
        for r in rows:
            out[r["Z_PK"]] = r
    return out


@app.get("/api/search/cpf")
def api_search_cpf(
    mode: str = Query("smart", description="smart (CPFs validados + menções a CPF), strict (apenas CPFs válidos), all_11 (qualquer 11 dígitos ou menção)"),
    q: str = Query("", description="Filtro opcional de texto/número/conversa"),
    session_pk: Optional[int] = Query(None),
):
    """
    Busca especializada de números de CPF e menções a CPF nas conversas.
    Detecta padrões como 000.000.000-00, 000000000-00, 000 000 000 00 ou 11 dígitos seguidos,
    validando dígitos verificadores para eliminar falsos positivos.
    """
    cache_key = ("cpf_base", mode)
    base_results = data_manager.query_cache.get(cache_key)

    if base_results is None:
        cpf_pattern = re.compile(r"(?<!\d)\d{3}[\s.\-]?\d{3}[\s.\-]?\d{3}[\s.\-/]?\d{2}(?!\d)")
        cpf_word_pattern = re.compile(r"\bcpf\b", re.IGNORECASE)

        conn = data_manager._get_chat_conn()
        try:
            cur = conn.cursor()
            text_rows = _get_cached_text_rows(cur)
            matched_meta: List[ Any] = []

            for r in text_rows:
                text = r["ZTEXT"] or ""
                raw_candidates = cpf_pattern.findall(text)
                valid_cpfs = [c for c in raw_candidates if is_valid_cpf(c)]
                has_cpf_keyword = bool(cpf_word_pattern.search(text))

                matched = False
                match_reason = []
                extracted_cpfs = []

                if mode == "strict":
                    if valid_cpfs:
                        matched = True
                        extracted_cpfs = [format_cpf(c) for c in valid_cpfs]
                        match_reason.append("CPF válido (dígito verificador confirmado)")
                elif mode == "all_11":
                    if raw_candidates or has_cpf_keyword:
                        matched = True
                        extracted_cpfs = [format_cpf(c) for c in (valid_cpfs or raw_candidates)]
                        if valid_cpfs:
                            match_reason.append("CPF válido")
                        elif raw_candidates:
                            match_reason.append("Sequência de 11 dígitos")
                        if has_cpf_keyword:
                            match_reason.append("Menção à palavra CPF")
                else:  # mode == "smart"
                    if valid_cpfs or has_cpf_keyword:
                        matched = True
                        extracted_cpfs = [format_cpf(c) for c in valid_cpfs]
                        if valid_cpfs:
                            match_reason.append("CPF válido (dígito verificador confirmado)")
                        if has_cpf_keyword:
                            match_reason.append("Menção explícita a CPF")

                if matched:
                    matched_meta.append((r["Z_PK"], extracted_cpfs, raw_candidates, has_cpf_keyword, " + ".join(match_reason)))

            joined_map = _fetch_joined_rows_by_pks(cur, [m[0] for m in matched_meta])
            base_results = []
            for pk, extracted_cpfs, raw_candidates, has_cpf_keyword, reason_str in matched_meta:
                full_row = joined_map.get(pk)
                if not full_row:
                    continue
                item = data_manager.format_message_row(full_row)
                item["cpf_matches"] = extracted_cpfs
                item["raw_candidates"] = raw_candidates
                item["has_cpf_keyword"] = has_cpf_keyword
                item["match_reason"] = reason_str
                item["_norm_haystack"] = normalize_search_text(
                    f"{item['text']} {item['session_name']} {item['sender_name']} {' '.join(extracted_cpfs)}"
                )
                base_results.append(item)

            data_manager.query_cache[cache_key] = base_results
        finally:
            conn.close()

    q_norm = normalize_search_text(q.strip()) if q.strip() else ""
    results = [
        item for item in base_results
        if (session_pk is None or item["session_pk"] == session_pk)
        and (not q_norm or q_norm in item.get("_norm_haystack", ""))
    ]

    return {
        "mode": mode,
        "total": len(results),
        "results": results,
    }


@app.get("/api/messages/{message_pk}/raw")
def api_message_raw_forensic(message_pk: int):
    """
    Inspeção Forense Bruta (SQLite Row Inspector):
    Retorna todas as colunas originais da mensagem, mídia e sessão (iOS: ZWAMESSAGE / ZWAMEDIAITEM / ZWACHATSESSION;
    Android: message / message_media / message_location / chat / jid ou messages / chat_list)
    para auditoria pericial e comprovação técnica em laudos.
    """
    conn = data_manager._get_chat_conn()
    try:
        cur = conn.cursor()

        def _clean_row_dict(r: sqlite3.Row) -> Dict[str, Any]:
            out: Dict[str, Any] = {}
            for k in r.keys():
                v = r[k]
                if isinstance(v, bytes):
                    out[k] = f"<BLOB {len(v)} bytes | SHA256: {hashlib.sha256(v).hexdigest()[:24]}...>"
                else:
                    out[k] = v
            return out

        msg_row = cur.execute("SELECT * FROM ZWAMESSAGE WHERE Z_PK = ?", (message_pk,)).fetchone()
        if not msg_row:
            raise HTTPException(status_code=404, detail=f"Mensagem PK={message_pk} não encontrada no banco.")

        if data_manager.db_platform == "android_modern":
            orig_msg = cur.execute("SELECT * FROM message WHERE _id = ?", (message_pk,)).fetchone()
            raw_msg = _clean_row_dict(orig_msg) if orig_msg else _clean_row_dict(msg_row)
            raw_media = None
            tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "message_media" in tables:
                mm = cur.execute("SELECT * FROM message_media WHERE message_row_id = ?", (message_pk,)).fetchone()
                if mm:
                    raw_media = _clean_row_dict(mm)
            if not raw_media and "message_location" in tables:
                ml = cur.execute("SELECT * FROM message_location WHERE message_row_id = ?", (message_pk,)).fetchone()
                if ml:
                    raw_media = _clean_row_dict(ml)
            raw_session = None
            if orig_msg and "chat_row_id" in orig_msg.keys() and orig_msg["chat_row_id"] is not None:
                ch = cur.execute(
                    "SELECT c.*, j.raw_string AS jid_raw_string FROM chat c LEFT JOIN jid j ON c.jid_row_id = j._id WHERE c._id = ?",
                    (orig_msg["chat_row_id"],),
                ).fetchone()
                if ch:
                    raw_session = _clean_row_dict(ch)
        elif data_manager.db_platform == "android_legacy":
            orig_msg = cur.execute("SELECT * FROM messages WHERE _id = ?", (message_pk,)).fetchone()
            raw_msg = _clean_row_dict(orig_msg) if orig_msg else _clean_row_dict(msg_row)
            raw_media = None
            if msg_row["ZMEDIAITEM"] is not None:
                med_row = cur.execute("SELECT * FROM ZWAMEDIAITEM WHERE Z_PK = ?", (msg_row["ZMEDIAITEM"],)).fetchone()
                if med_row:
                    raw_media = _clean_row_dict(med_row)
            raw_session = None
            if msg_row["ZCHATSESSION"] is not None:
                sess_row = cur.execute("SELECT * FROM ZWACHATSESSION WHERE Z_PK = ?", (msg_row["ZCHATSESSION"],)).fetchone()
                if sess_row:
                    raw_session = _clean_row_dict(sess_row)
        else:
            raw_msg = _clean_row_dict(msg_row)
            raw_media = None
            if msg_row["ZMEDIAITEM"] is not None:
                med_row = cur.execute("SELECT * FROM ZWAMEDIAITEM WHERE Z_PK = ?", (msg_row["ZMEDIAITEM"],)).fetchone()
                if med_row:
                    raw_media = _clean_row_dict(med_row)

            raw_session = None
            if msg_row["ZCHATSESSION"] is not None:
                sess_row = cur.execute("SELECT * FROM ZWACHATSESSION WHERE Z_PK = ?", (msg_row["ZCHATSESSION"],)).fetchone()
                if sess_row:
                    raw_session = _clean_row_dict(sess_row)

        # Busca também a linha unificada formatada para contexto rápido
        joined_row = cur.execute("""
            SELECT
                m.*,
                mi.ZMEDIALOCALPATH,
                mi.ZTITLE,
                mi.ZMOVIEDURATION,
                mi.ZFILESIZE,
                mi.ZVCARDNAME,
                mi.ZVCARDSTRING,
                mi.ZLATITUDE,
                mi.ZLONGITUDE,
                mi.ZHACCURACY,
                mi.ZASPECTRATIO,
                mi.ZMEDIAURL,
                mi.ZMEDIAURLDATE,
                mi.ZMEDIAORIGIN
            FROM ZWAMESSAGE m
            LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
            WHERE m.Z_PK = ?
        """, (message_pk,)).fetchone()

        return {
            "pk": message_pk,
            "platform": data_manager.db_platform,
            "chat_db_sha256": (data_manager.forensic_metadata.get("chat_db_integrity") or {}).get("sha256"),
            "formatted": data_manager.format_message_row(joined_row) if joined_row else None,
            "raw_zwamessage": raw_msg,
            "raw_zwamediaitem": raw_media,
            "raw_zwachatsession": raw_session,
        }
    finally:
        conn.close()


@app.get("/api/search/forensic")
def api_search_forensic(
    category: str = Query("cpf", description="cpf, docs, financial, emails, all"),
    cpf_mode: str = Query("smart", description="smart, strict, all_11"),
    q: str = Query("", description="Filtro adicional por texto, documento, valor ou conversa"),
    session_pk: Optional[int] = Query(None),
):
    """
    Scanner Forense de Entidades e Dados Sensíveis (PII / Financeiro / Documentos):
    - cpf: CPFs validados pelo algoritmo oficial + menções a CPF
    - docs: RG, CNH, Habilitação, DETRAN, Passaporte, CNPJ (validado pelo Módulo 11), Identidade
    - financial: Valores em R$, Contas/Agências bancárias, Bancos, Boleto, Fatura, Pix, Chaves Pix EVP
    - emails: Endereços de e-mail reais no corpo das mensagens
    """
    if category == "cpf":
        return api_search_cpf(mode=cpf_mode, q=q, session_pk=session_pk)

    cache_key = ("forensic_base", category)
    base_results = data_manager.query_cache.get(cache_key)

    if base_results is None:
        cpf_pattern = re.compile(r"(?<!\d)\d{3}[\s.\-]?\d{3}[\s.\-]?\d{3}[\s.\-/]?\d{2}(?!\d)")
        cnpj_pattern = re.compile(r"(?<!\d)\d{2}[\s.\-]?\d{3}[\s.\-]?\d{3}[\s./\-]?\d{4}[\s.\-]?\d{2}(?!\d)")
        cpf_word_re = re.compile(r"\bcpf\b", re.IGNORECASE)
        docs_re = re.compile(r"\b(?:rg|cnh|habilita[cç][aã]o|passaporte|identidade|detran|cnpj|oab|crea|crm)\b", re.IGNORECASE)
        money_re = re.compile(r"R\$\s*\d+(?:[.,]\d{1,3})*(?:[.,]\d{2})?", re.IGNORECASE)
        pix_evp_re = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b", re.IGNORECASE)
        bank_re = re.compile(
            r"(?:\b(?:ag[eê]ncia|conta\s*corrente|conta\s*poupan[cç]a|banco\s+do\s+brasil|ita[uú]|bradesco|santander|caixa\s+econ[oô]mica|boleto|fatura|pix|transfer[eê]ncia|dep[oó]sito|comprovante)\b|\b(?:ag|c/c)\s*[:.]?\s*\d{3,5})",
            re.IGNORECASE,
        )
        email_re = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")

        conn = data_manager._get_chat_conn()
        try:
            cur = conn.cursor()
            text_rows = _get_cached_text_rows(cur)
            matched_meta = []

            for r in reversed(text_rows):
                text = r["ZTEXT"] or ""
                badges: List[Dict[str, str]] = []
                reasons: List[str] = []

                if category in ("docs", "all"):
                    raw_cpfs = cpf_pattern.findall(text)
                    valid_cpfs = [format_cpf(c) for c in raw_cpfs if is_valid_cpf(c)]
                    for c_val in valid_cpfs:
                        badges.append({"type": "cpf", "label": f"🪪 CPF: {c_val}"})
                    if valid_cpfs:
                        reasons.append("CPF válido")
                    elif cpf_word_re.search(text):
                        badges.append({"type": "cpf", "label": "🪪 Menção a CPF"})
                        reasons.append("Menção a CPF")

                    raw_cnpjs = cnpj_pattern.findall(text)
                    valid_cnpjs = [format_cnpj(c) for c in raw_cnpjs if is_valid_cnpj(c)]
                    for cnpj_val in valid_cnpjs:
                        badges.append({"type": "cnpj", "label": f"🏢 CNPJ: {cnpj_val}"})
                    if valid_cnpjs:
                        reasons.append("CNPJ válido")

                    doc_hits = list(dict.fromkeys(m.upper() for m in docs_re.findall(text)))
                    for dh in doc_hits:
                        badges.append({"type": "doc", "label": f"📄 Doc: {dh}"})
                    if doc_hits:
                        reasons.append(f"Documento ({', '.join(doc_hits)})")

                if category in ("financial", "all"):
                    money_hits = list(dict.fromkeys(money_re.findall(text)))
                    for mh in money_hits[:4]:
                        badges.append({"type": "money", "label": f"💰 {mh}"})
                    pix_evp_hits = list(dict.fromkeys(pix_evp_re.findall(text)))
                    for pk_evp in pix_evp_hits[:2]:
                        badges.append({"type": "pix", "label": f"🔑 Chave Pix EVP: {pk_evp[:13]}…"})
                    bank_hits = list(dict.fromkeys(m.strip() for m in bank_re.findall(text)))
                    for bh in bank_hits[:4]:
                        badges.append({"type": "bank", "label": f"🏦 {bh.upper()}"})
                    if money_hits or pix_evp_hits or bank_hits:
                        reasons.append("Indício Financeiro / Bancário")

                if category in ("emails", "all"):
                    raw_emails = email_re.findall(text)
                    clean_emails = [
                        e.rstrip(".,;:!?)")
                        for e in raw_emails
                        if not e.lower().endswith(("whatsapp.net", "@g.us"))
                    ]
                    for em in dict.fromkeys(clean_emails):
                        badges.append({"type": "email", "label": f"📧 {em}"})
                    if clean_emails:
                        reasons.append("E-mail identificado")

                if not badges:
                    continue

                matched_meta.append((r["Z_PK"], badges, " • ".join(reasons)))

            joined_map = _fetch_joined_rows_by_pks(cur, [m[0] for m in matched_meta])
            base_results = []
            for pk, badges, reason_str in matched_meta:
                full_row = joined_map.get(pk)
                if not full_row:
                    continue
                item = data_manager.format_message_row(full_row)
                item["forensic_badges"] = badges
                item["match_reason"] = reason_str
                badges_str = " ".join(b["label"] for b in badges)
                item["_norm_haystack"] = normalize_search_text(
                    f"{item['text']} {badges_str} {item['session_name']} {item['sender_name']}"
                )
                base_results.append(item)

            data_manager.query_cache[cache_key] = base_results
        finally:
            conn.close()

    q_norm = normalize_search_text(q.strip()) if q.strip() else ""
    results = [
        item for item in base_results
        if (session_pk is None or item["session_pk"] == session_pk)
        and (not q_norm or q_norm in item.get("_norm_haystack", ""))
    ]

    return {
        "category": category,
        "total": len(results),
        "results": results,
    }


@app.get("/api/search/links")
def api_search_links(
    q: str = Query("", description="Filtrar links por domínio, URL, texto ou conversa"),
    session_pk: Optional[int] = Query(None),
):
    """Extrai e pesquisa todos os links/URLs compartilhados nas conversas."""
    base_results = data_manager.query_cache.get("links_all")

    if base_results is None:
        url_pattern = re.compile(
            r"((?:https?://|www\.)[^\s<>\"'()]+|(?:[a-zA-Z0-9-]+\.)+(?:com|br|org|net|gov|edu|io|me|ly|gl|co|info|tv|app|Jus)(?:/[^\s<>\"'()]*)?)",
            re.IGNORECASE,
        )

        conn = data_manager._get_chat_conn()
        try:
            cur = conn.cursor()
            text_rows = _get_cached_text_rows(cur)
            matched_meta = []

            for r in reversed(text_rows):
                text = r["ZTEXT"] or ""
                raw_urls = url_pattern.findall(text)
                cleaned_urls = []
                for u in raw_urls:
                    u_clean = u.rstrip(".,;:!?)\"]'")
                    # Evita capturar abreviações comuns sem barra como "Dra.Lina" ou "s.whatsapp.net"
                    if "@" in u_clean or u_clean.lower().endswith("whatsapp.net"):
                        continue
                    if not u_clean.lower().startswith(("http://", "https://", "www.")) and "/" not in u_clean:
                        parts = u_clean.split(".")
                        if len(parts) < 2 or len(parts[0]) < 3:
                            continue
                    href = u_clean if u_clean.lower().startswith(("http://", "https://")) else f"http://{u_clean}"
                    cleaned_urls.append({"display": u_clean, "href": href})

                if not cleaned_urls:
                    continue

                matched_meta.append((r["Z_PK"], cleaned_urls))

            joined_map = _fetch_joined_rows_by_pks(cur, [m[0] for m in matched_meta])
            base_results = []
            for pk, cleaned_urls in matched_meta:
                full_row = joined_map.get(pk)
                if not full_row:
                    continue
                item = data_manager.format_message_row(full_row)
                item["links"] = cleaned_urls
                links_str = " ".join(l["display"] for l in cleaned_urls)
                item["_norm_haystack"] = normalize_search_text(
                    f"{item['text']} {links_str} {item['session_name']} {item['sender_name']}"
                )
                base_results.append(item)

            data_manager.query_cache["links_all"] = base_results
        finally:
            conn.close()

    q_norm = normalize_search_text(q.strip()) if q.strip() else ""
    results = [
        item for item in base_results
        if (session_pk is None or item["session_pk"] == session_pk)
        and (not q_norm or q_norm in item.get("_norm_haystack", ""))
    ]

    return {"total": len(results), "results": results}


@app.get("/api/search/media")
def api_search_media(
    media_type: str = Query("all", description="all, audio, image, video, location"),
    availability: str = Query("on_disk", description="on_disk (arquivos presentes na pasta Media) ou all_db (todos os registros do banco)"),
    q: str = Query("", description="Filtro por nome do arquivo, conversa, remetente ou legenda"),
    session_pk: Optional[int] = Query(None),
):
    """
    Pesquisa e lista as mídias vinculadas às mensagens (e também arquivos na pasta Media e localizações GPS).
    """
    cache_key = ("media_base", media_type, availability, session_pk)
    base_results = data_manager.query_cache.get(cache_key)

    if base_results is None:
        conn = data_manager._get_chat_conn()
        try:
            cur = conn.cursor()
            sql = """
                SELECT
                    m.*,
                    mi.ZMEDIALOCALPATH,
                    mi.ZTITLE,
                    mi.ZMOVIEDURATION,
                    mi.ZFILESIZE,
                    mi.ZVCARDNAME,
                    mi.ZVCARDSTRING,
                    mi.ZLATITUDE,
                    mi.ZLONGITUDE,
                    mi.ZHACCURACY,
                    mi.ZASPECTRATIO,
                    mi.ZMEDIAURL,
                    mi.ZMEDIAURLDATE,
                    mi.ZMEDIAORIGIN
                FROM ZWAMESSAGE m
                JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
                WHERE (mi.ZMEDIALOCALPATH IS NOT NULL OR m.ZMESSAGETYPE = 5)
            """
            params: List[Any] = []
            if session_pk is not None:
                sql += " AND m.ZCHATSESSION = ?"
                params.append(session_pk)
            sql += " ORDER BY m.Z_PK DESC"

            rows = cur.execute(sql, params).fetchall()
            base_results = []
            seen_disk_paths = set()

            for r in rows:
                item = data_manager.format_message_row(r)
                med = item.get("media")
                if not med:
                    continue

                has_gps = bool(med.get("gps") and med["gps"].get("has_gps"))

                if media_type == "location":
                    if not has_gps:
                        continue
                else:
                    if availability == "on_disk" and not med["on_disk"]:
                        continue
                    if media_type != "all" and med["media_type"] != media_type:
                        continue

                if med.get("disk_rel_path"):
                    seen_disk_paths.add(med["disk_rel_path"])

                item["_norm_haystack"] = normalize_search_text(
                    f"{med.get('filename', '')} {med.get('sha256', '')} {med.get('title', '')} "
                    f"{item.get('text', '')} {item.get('session_name', '')} {item.get('sender_name', '')}"
                )
                base_results.append(item)

            # Inclui eventuais arquivos físicos da pasta Media que não estavam referenciados no filtro acima (ex: mídias avulsas)
            if availability == "on_disk" and session_pk is None and media_type != "location":
                for disk_file in data_manager.all_disk_files:
                    if disk_file["rel_path"] in seen_disk_paths:
                        continue
                    if media_type != "all" and disk_file["media_type"] != media_type:
                        continue
                    f_props = disk_file.get("properties", {})
                    orphan_item = {
                        "pk": None,
                        "session_pk": None,
                        "session_name": "Arquivo Avulso na Pasta Media",
                        "is_group": False,
                        "is_from_me": False,
                        "sender_name": "Pasta Media",
                        "text": "",
                        "date": {"formatted": "", "date_only": "", "time_only": ""},
                        "media": {
                            "media_pk": None,
                            "db_path": disk_file["rel_path"],
                            "on_disk": True,
                            "disk_rel_path": disk_file["rel_path"],
                            "url": f"/api/media/file?path={disk_file['rel_path']}",
                            "filename": disk_file["filename"],
                            "media_type": disk_file["media_type"],
                            "file_size": disk_file["size"],
                            "sha256": disk_file.get("sha256"),
                            "gps": None,
                            "properties": f_props,
                        },
                        "_norm_haystack": normalize_search_text(
                            f"{disk_file['filename']} {disk_file.get('sha256', '')} Arquivo Avulso na Pasta Media"
                        ),
                    }
                    base_results.append(orphan_item)

            data_manager.query_cache[cache_key] = base_results
        finally:
            conn.close()

    q_norm = normalize_search_text(q.strip()) if q.strip() else ""
    results = [
        item for item in base_results
        if not q_norm or q_norm in item.get("_norm_haystack", "")
    ]

    return {"total": len(results), "results": results}


@app.get("/api/contacts")
def api_list_contacts(q: str = Query("", description="Pesquisar contato por nome, telefone ou status")):
    base_contacts = data_manager.query_cache.get("contacts_all")

    if base_contacts is None:
        conn = data_manager._get_contacts_conn()
        if not conn:
            return {"total": 0, "contacts": []}
        try:
            cur = conn.cursor()
            tables = {
                r[0]
                for r in cur.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
            }

            jid_to_session = {
                s["clean_jid"]: s["pk"]
                for s in data_manager.sessions_by_pk.values()
                if s["clean_jid"]
            }

            if "wa_contacts" in tables:
                cols = {r[1] for r in cur.execute("PRAGMA table_info(wa_contacts)").fetchall()}
                disp_col = "display_name" if "display_name" in cols else "NULL"
                given_col = "given_name" if "given_name" in cols else "NULL"
                wa_name_col = "wa_name" if "wa_name" in cols else "NULL"
                num_col = "number" if "number" in cols else "NULL"
                stat_col = "status" if "status" in cols else "NULL"

                rows = cur.execute(f"""
                    SELECT
                        _id AS Z_PK,
                        {disp_col} AS ZFULLNAME,
                        {given_col} AS ZFIRSTNAME,
                        {wa_name_col} AS ZNICKNAME,
                        {num_col} AS ZPHONE,
                        jid AS ZWHATSAPPID,
                        {stat_col} AS status_text
                    FROM wa_contacts
                    WHERE jid IS NOT NULL
                    ORDER BY COALESCE({disp_col}, {wa_name_col}, jid) ASC
                """).fetchall()
            else:
                rows = cur.execute("""
                    SELECT
                        c.Z_PK,
                        c.ZFULLNAME,
                        c.ZFIRSTNAME,
                        c.ZNICKNAME,
                        p.ZPHONE,
                        p.ZWHATSAPPID,
                        p.ZLABEL,
                        s.ZTEXT AS status_text
                    FROM ZWACONTACT c
                    LEFT JOIN ZWAPHONE p ON p.ZCONTACT = c.Z_PK
                    LEFT JOIN ZWASTATUS s ON p.ZSTATUS = s.Z_PK
                    ORDER BY c.ZFULLNAME ASC, c.ZFIRSTNAME ASC
                """).fetchall()

            base_contacts = []
            for r in rows:
                wa_id = clean_jid(r["ZWHATSAPPID"])
                item = {
                    "pk": r["Z_PK"],
                    "full_name": r["ZFULLNAME"] or r["ZFIRSTNAME"] or r["ZNICKNAME"] or "(Sem nome)",
                    "first_name": r["ZFIRSTNAME"] or "",
                    "nickname": r["ZNICKNAME"] or "",
                    "phone": r["ZPHONE"] or wa_id or "",
                    "whatsapp_id": r["ZWHATSAPPID"] or "",
                    "status_text": r["status_text"] or "",
                    "session_pk": jid_to_session.get(wa_id),
                }
                item["_norm_haystack"] = normalize_search_text(
                    f"{item['full_name']} {item['phone']} {item['whatsapp_id']} {item['status_text']}"
                )
                base_contacts.append(item)

            data_manager.query_cache["contacts_all"] = base_contacts
        finally:
            conn.close()

    q_norm = normalize_search_text(q.strip()) if q.strip() else ""
    contacts = [
        item for item in base_contacts
        if not q_norm or q_norm in item.get("_norm_haystack", "")
    ]

    return {"total": len(contacts), "contacts": contacts}


@app.get("/api/rankings")
def api_rankings(
    session_pk: Optional[int] = Query(None, description="Filtrar ranking por uma conversa específica"),
    include_owner: bool = Query(True, description="Incluir 'Você' (titular do aparelho, ZISFROMME=1) no ranking de remetentes"),
):
    """
    Calcula o Ranking Forense de Remetentes e de Conversas:
    - Quem mandou mais mensagens
    - Quem mandou mais mídias no total (no banco e disponíveis na pasta Media)
    - Sub-áreas detalhadas por tipo de mídia:
      * Imagens / Fotos (🖼️)
      * Áudios / Voz (🎵)
      * Vídeos (🎬)
      * Localizações GPS (📍)
      * Contatos vCard (👤)
      * Links / Documentos / Outros (📎)
    """
    cache_key = ("rankings", session_pk, include_owner)
    cached_rk = data_manager.query_cache.get(cache_key)
    if cached_rk is not None:
        return cached_rk

    conn = data_manager._get_chat_conn()
    try:
        cur = conn.cursor()
        sql = """
            SELECT
                m.Z_PK,
                m.ZCHATSESSION,
                m.ZISFROMME,
                m.ZGROUPMEMBER,
                m.ZPUSHNAME,
                m.ZFROMJID,
                m.ZTOJID,
                m.ZMESSAGETYPE,
                m.ZMESSAGEDATE,
                m.ZMEDIAITEM,
                mi.ZMEDIALOCALPATH,
                mi.ZVCARDNAME,
                mi.ZVCARDSTRING,
                mi.ZLATITUDE,
                mi.ZLONGITUDE
            FROM ZWAMESSAGE m
            LEFT JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
        """
        params: List[Any] = []
        if session_pk is not None:
            sql += " WHERE m.ZCHATSESSION = ?"
            params.append(session_pk)

        rows = cur.execute(sql, params).fetchall()

        senders_map: Dict[str, Dict[str, Any]] = {}
        chats_map: Dict[int, Dict[str, Any]] = {}

        totals = {
            "total_messages": 0,
            "text_messages": 0,
            "media_total": 0,
            "media_on_disk": 0,
            "image": 0,
            "image_on_disk": 0,
            "audio": 0,
            "audio_on_disk": 0,
            "video": 0,
            "video_on_disk": 0,
            "location": 0,
            "vcard": 0,
            "other_media": 0,
        }

        def _init_bucket(key: str, display_name: str, jid_str: str, is_owner: bool, default_session_pk: Optional[int]) -> Dict[str, Any]:
            return {
                "key": key,
                "name": display_name,
                "jid": jid_str,
                "is_owner": is_owner,
                "session_pk": default_session_pk,
                "chats_set": set(),
                "total_messages": 0,
                "text_messages": 0,
                "media_total": 0,
                "media_on_disk": 0,
                "image": 0,
                "image_on_disk": 0,
                "audio": 0,
                "audio_on_disk": 0,
                "video": 0,
                "video_on_disk": 0,
                "location": 0,
                "vcard": 0,
                "other_media": 0,
            }

        for r in rows:
            is_from_me = r["ZISFROMME"] == 1
            if is_from_me and not include_owner:
                continue

            s_pk = r["ZCHATSESSION"]
            sess = data_manager.sessions_by_pk.get(s_pk, {})

            # Identifica o remetente de forma consistente
            if is_from_me:
                sender_key = "__OWNER__"
                sender_name = "Você (Titular do Aparelho)"
                sender_jid = "Titular (ZISFROMME=1)"
            else:
                gm_pk = r["ZGROUPMEMBER"]
                if gm_pk and gm_pk in data_manager.group_members_by_pk:
                    gm = data_manager.group_members_by_pk[gm_pk]
                    sender_jid = gm["jid"] or ""
                    sender_name = gm["display_name"]
                else:
                    sender_jid = r["ZFROMJID"] or sess.get("jid") or ""
                    sender_name = data_manager.resolve_sender_name(r)
                c_jid = clean_jid(sender_jid)
                sender_key = c_jid or sender_name

            if sender_key not in senders_map:
                senders_map[sender_key] = _init_bucket(
                    key=sender_key,
                    display_name=sender_name,
                    jid_str=sender_jid,
                    is_owner=is_from_me,
                    default_session_pk=s_pk if not sess.get("is_group") else None,
                )
            sb = senders_map[sender_key]
            if s_pk is not None:
                sb["chats_set"].add(s_pk)
                if sb["session_pk"] is None:
                    sb["session_pk"] = s_pk

            if s_pk is not None:
                if s_pk not in chats_map:
                    chats_map[s_pk] = {
                        "session_pk": s_pk,
                        "name": sess.get("name", f"Chat #{s_pk}"),
                        "jid": sess.get("jid", ""),
                        "is_group": sess.get("is_group", False),
                        "total_messages": 0,
                        "sent_by_owner": 0,
                        "received": 0,
                        "media_total": 0,
                        "media_on_disk": 0,
                        "image": 0,
                        "image_on_disk": 0,
                        "audio": 0,
                        "audio_on_disk": 0,
                        "video": 0,
                        "video_on_disk": 0,
                        "location": 0,
                        "vcard": 0,
                        "other_media": 0,
                    }
                cb = chats_map[s_pk]
            else:
                cb = None

            # Classifica tipo de mensagem / mídia
            msg_type = r["ZMESSAGETYPE"]
            media_local = r["ZMEDIALOCALPATH"]
            has_media_item = r["ZMEDIAITEM"] is not None or bool(media_local)
            resolved_disk = data_manager.resolve_media_path(media_local) if media_local else None
            on_disk = bool(resolved_disk)

            m_cat: Optional[str] = None
            if has_media_item or msg_type in (1, 2, 3, 4, 5, 7, 8):
                if media_local:
                    ext_type = data_manager._classify_media_ext(media_local)
                    if ext_type in ("image", "audio", "video"):
                        m_cat = ext_type
                    else:
                        m_cat = "other_media"
                elif msg_type == 1:
                    m_cat = "image"
                elif msg_type == 3:
                    m_cat = "audio"
                elif msg_type == 2:
                    m_cat = "video"
                elif msg_type == 5:
                    m_cat = "location"
                elif msg_type == 4 or r["ZVCARDSTRING"] or r["ZVCARDNAME"]:
                    m_cat = "vcard"
                elif has_media_item:
                    m_cat = "other_media"

            # Atualiza contadores globais, por remetente e por chat
            totals["total_messages"] += 1
            sb["total_messages"] += 1
            if cb is not None:
                cb["total_messages"] += 1
                if is_from_me:
                    cb["sent_by_owner"] += 1
                else:
                    cb["received"] += 1

            if m_cat:
                totals["media_total"] += 1
                sb["media_total"] += 1
                if cb is not None:
                    cb["media_total"] += 1

                if on_disk:
                    totals["media_on_disk"] += 1
                    sb["media_on_disk"] += 1
                    if cb is not None:
                        cb["media_on_disk"] += 1

                totals[m_cat] = totals.get(m_cat, 0) + 1
                sb[m_cat] = sb.get(m_cat, 0) + 1
                if cb is not None:
                    cb[m_cat] = cb.get(m_cat, 0) + 1

                if on_disk and m_cat in ("image", "audio", "video"):
                    disk_key = f"{m_cat}_on_disk"
                    totals[disk_key] += 1
                    sb[disk_key] += 1
                    if cb is not None:
                        cb[disk_key] += 1
            else:
                totals["text_messages"] += 1
                sb["text_messages"] += 1

        senders_list = []
        for s_item in senders_map.values():
            s_item["chats_count"] = len(s_item.pop("chats_set"))
            senders_list.append(s_item)

        chats_list = list(chats_map.values())

        out = {
            "session_pk": session_pk,
            "include_owner": include_owner,
            "totals": totals,
            "senders": senders_list,
            "chats": chats_list,
        }
        data_manager.query_cache[cache_key] = out
        return out
    finally:
        conn.close()


def _calc_percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(sorted_vals[int(k)])
    return float(sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f))


@app.get("/api/analytics/temporal")
def api_analytics_temporal(
    session_pk: Optional[int] = Query(None, description="Filtrar análise estatística por uma conversa específica"),
    direction: str = Query("all", description="all (todas), sent (apenas enviadas pelo titular ZISFROMME=1), received (apenas recebidas ZISFROMME=0)"),
    only_exact_ts: bool = Query(False, description="Usar apenas timestamps de alta precisão (ignorar truncados por anonimização)"),
):
    """
    Módulo de Ciência de Dados e Inteligência Temporal Forense:
    - Estatísticas descritivas (Média, Mediana, Desvio Padrão, Percentis P25/P75/P95, Z-Score de Anomalias Diárias)
    - Série Temporal Mensal (Quando mais mensagens foram enviadas + Top destinatários de cada mês)
    - Top 20 Dias de Pico / Outliers Estatísticos (Z-Score + Para quem foram enviadas naquele dia)
    - Distribuição Horária (00h–23h), Por Dia da Semana (Seg–Dom), Por Turno e Matriz Heatmap 7×24 (Pattern-of-Life)
    - Matriz Analítica de Destinatários × Tempo ("Para Quem e Quando": período de vínculo, mês/dia de pico, turno preferencial e tempo mediano de resposta)
    """
    cache_key = ("analytics_temporal", session_pk, direction, only_exact_ts)
    cached = data_manager.query_cache.get(cache_key)
    if cached is not None:
        return cached

    weekday_names = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
    shift_names = [
        "Madrugada (00h–05h)",
        "Manhã (06h–11h)",
        "Tarde (12h–17h)",
        "Noite (18h–23h)",
    ]

    conn = data_manager._get_chat_conn()
    try:
        cur = conn.cursor()
        sql = """
            SELECT
                m.Z_PK,
                m.ZCHATSESSION,
                m.ZISFROMME,
                m.ZMESSAGEDATE,
                m.ZMEDIAITEM,
                LENGTH(COALESCE(m.ZTEXT, '')) AS text_len
            FROM ZWAMESSAGE m
            WHERE m.ZMESSAGEDATE IS NOT NULL AND m.ZMESSAGEDATE > 0
        """
        params: List[Any] = []
        if session_pk is not None:
            sql += " AND m.ZCHATSESSION = ?"
            params.append(session_pk)
        sql += " ORDER BY m.ZCHATSESSION ASC, m.ZSORT ASC, m.Z_PK ASC"

        rows = cur.execute(sql, params).fetchall()

        total_msgs = 0
        sent_count = 0
        received_count = 0
        exact_ts_count = 0
        approx_ts_count = 0
        total_chars = 0
        text_msgs_count = 0

        # Estruturas temporais
        months_map: Dict[str, Dict[str, Any]] = {}
        days_map: Dict[str, Dict[str, Any]] = {}
        hours_map: Dict[int, Dict[str, Any]] = {
            h: {"hour": h, "label": f"{h:02d}h", "total": 0, "sent": 0, "received": 0, "by_chat": {}}
            for h in range(24)
        }
        weekdays_map: Dict[int, Dict[str, Any]] = {
            w: {"weekday": w, "label": weekday_names[w], "total": 0, "sent": 0, "received": 0, "by_chat": {}}
            for w in range(7)
        }
        shifts_map: Dict[int, Dict[str, Any]] = {
            s: {"shift_id": s, "label": shift_names[s], "total": 0, "sent": 0, "received": 0, "by_chat": {}}
            for s in range(4)
        }
        heatmap_7x24: List[List[int]] = [[0 for _ in range(24)] for _ in range(7)]

        # Matriz por Destinatário / Conversa ("Para Quem e Quando")
        recipients_map: Dict[int, Dict[str, Any]] = {}

        # Latência de resposta (em segundos) usando pares consecutivos com timestamps exatos
        global_response_deltas: List[float] = []
        prev_by_chat: Dict[int, Tuple[int, float]] = {}

        min_unix: Optional[float] = None
        max_unix: Optional[float] = None

        for r in rows:
            s_pk = r["ZCHATSESSION"]
            if s_pk is None:
                continue
            is_from_me = 1 if r["ZISFROMME"] == 1 else 0
            raw_ts = float(r["ZMESSAGEDATE"])

            # Verifica se é timestamp truncado (iOS < 1.000.000)
            is_approx = 10000 <= raw_ts < 1000000
            if only_exact_ts and is_approx:
                continue

            # Calcula unix_ts rápido
            if raw_ts >= 100_000_000_000:
                unix_ts = raw_ts / 1000.0
            elif 1_000_000_000 <= raw_ts <= 4_500_000_000:
                unix_ts = raw_ts
            else:
                val = raw_ts * 10000.0 if is_approx else raw_ts
                unix_ts = val + APPLE_EPOCH_OFFSET

            # Latência conversacional (calculada antes do filtro de direção para medir trocas reais entre titular e interlocutor)
            if not is_approx:
                prev_info = prev_by_chat.get(s_pk)
                if prev_info is not None:
                    prev_dir, prev_u = prev_info
                    if prev_dir != is_from_me:
                        delta = unix_ts - prev_u
                        if 1.0 <= delta <= 14400.0:  # Respostas dentro de até 4 horas
                            global_response_deltas.append(delta)
                            if s_pk in recipients_map:
                                recipients_map[s_pk]["reply_deltas"].append(delta)
                prev_by_chat[s_pk] = (is_from_me, unix_ts)

            # Aplica filtro de direção (all | sent | received)
            if direction == "sent" and not is_from_me:
                continue
            if direction == "received" and is_from_me:
                continue

            try:
                dt = _safe_dt_from_unix(unix_ts)
            except Exception:
                continue

            # Filtra datas espúrias fora de 2009..2035
            if dt.year < 2009 or dt.year > 2035:
                continue

            total_msgs += 1
            if is_from_me:
                sent_count += 1
            else:
                received_count += 1

            if is_approx:
                approx_ts_count += 1
            else:
                exact_ts_count += 1

            t_len = r["text_len"] or 0
            if t_len > 0:
                total_chars += t_len
                text_msgs_count += 1

            if min_unix is None or unix_ts < min_unix:
                min_unix = unix_ts
            if max_unix is None or unix_ts > max_unix:
                max_unix = unix_ts

            m_key = f"{dt.year:04d}-{dt.month:02d}"
            m_label = f"{dt.month:02d}/{dt.year:04d}"
            d_iso = f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
            d_br = f"{dt.day:02d}/{dt.month:02d}/{dt.year:04d}"
            hr = dt.hour
            wd = dt.weekday()  # 0=Seg .. 6=Dom
            shift_idx = 0 if hr < 6 else (1 if hr < 12 else (2 if hr < 18 else 3))
            has_med = 1 if r["ZMEDIAITEM"] is not None else 0

            # 1. Agrega Mês
            mb = months_map.get(m_key)
            if mb is None:
                mb = {
                    "month_key": m_key,
                    "label": m_label,
                    "total": 0,
                    "sent": 0,
                    "received": 0,
                    "media_count": 0,
                    "by_chat": {},
                }
                months_map[m_key] = mb
            mb["total"] += 1
            mb["sent"] += is_from_me
            mb["received"] += (1 - is_from_me)
            mb["media_count"] += has_med
            chat_m = mb["by_chat"].get(s_pk)
            if chat_m is None:
                mb["by_chat"][s_pk] = [1, is_from_me]
            else:
                chat_m[0] += 1
                chat_m[1] += is_from_me

            # 2. Agrega Dia
            db = days_map.get(d_iso)
            if db is None:
                db = {
                    "date_iso": d_iso,
                    "date_br": d_br,
                    "weekday": weekday_names[wd],
                    "total": 0,
                    "sent": 0,
                    "received": 0,
                    "by_chat": {},
                }
                days_map[d_iso] = db
            db["total"] += 1
            db["sent"] += is_from_me
            db["received"] += (1 - is_from_me)
            chat_d = db["by_chat"].get(s_pk)
            if chat_d is None:
                db["by_chat"][s_pk] = [1, is_from_me]
            else:
                chat_d[0] += 1
                chat_d[1] += is_from_me

            # 3. Agrega Hora, Dia da Semana, Turno e Heatmap 7x24
            hb = hours_map[hr]
            hb["total"] += 1
            hb["sent"] += is_from_me
            hb["received"] += (1 - is_from_me)
            hb["by_chat"][s_pk] = hb["by_chat"].get(s_pk, 0) + 1

            wb = weekdays_map[wd]
            wb["total"] += 1
            wb["sent"] += is_from_me
            wb["received"] += (1 - is_from_me)
            wb["by_chat"][s_pk] = wb["by_chat"].get(s_pk, 0) + 1

            sb_shift = shifts_map[shift_idx]
            sb_shift["total"] += 1
            sb_shift["sent"] += is_from_me
            sb_shift["received"] += (1 - is_from_me)
            sb_shift["by_chat"][s_pk] = sb_shift["by_chat"].get(s_pk, 0) + 1

            heatmap_7x24[wd][hr] += 1

            # 4. Agrega Destinatário / Interlocutor
            rb = recipients_map.get(s_pk)
            if rb is None:
                sess = data_manager.sessions_by_pk.get(s_pk, {})
                rb = {
                    "session_pk": s_pk,
                    "name": sess.get("name", f"Chat #{s_pk}"),
                    "jid": sess.get("jid", ""),
                    "is_group": sess.get("is_group", False),
                    "total": 0,
                    "sent": 0,
                    "received": 0,
                    "media_count": 0,
                    "first_unix": unix_ts,
                    "last_unix": unix_ts,
                    "first_date": d_br,
                    "last_date": d_br,
                    "days_counts": {},
                    "months_counts": {},
                    "hours_counts": [0] * 24,
                    "shifts_counts": [0] * 4,
                    "reply_deltas": [],
                }
                recipients_map[s_pk] = rb
            rb["total"] += 1
            rb["sent"] += is_from_me
            rb["received"] += (1 - is_from_me)
            rb["media_count"] += has_med
            if unix_ts < rb["first_unix"]:
                rb["first_unix"] = unix_ts
                rb["first_date"] = d_br
            if unix_ts > rb["last_unix"]:
                rb["last_unix"] = unix_ts
                rb["last_date"] = d_br
            rb["days_counts"][d_br] = rb["days_counts"].get(d_br, 0) + 1
            rb["months_counts"][m_label] = rb["months_counts"].get(m_label, 0) + 1
            rb["hours_counts"][hr] += 1
            rb["shifts_counts"][shift_idx] += 1

        def _chat_name(c_pk: int) -> str:
            s = data_manager.sessions_by_pk.get(c_pk)
            return s["name"] if s else f"Chat #{c_pk}"

        def _top_chats_from_pair_dict(by_chat_dict: Dict[int, List[int]], top_n: int = 3) -> List[Dict[str, Any]]:
            sorted_items = sorted(by_chat_dict.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)[:top_n]
            return [
                {
                    "session_pk": k,
                    "name": _chat_name(k),
                    "total": v[0],
                    "sent": v[1],
                    "received": v[0] - v[1],
                }
                for k, v in sorted_items
            ]

        def _top_chat_from_int_dict(by_chat_dict: Dict[int, int]) -> Optional[Dict[str, Any]]:
            if not by_chat_dict:
                return None
            best_pk, best_cnt = max(by_chat_dict.items(), key=lambda kv: kv[1])
            return {"session_pk": best_pk, "name": _chat_name(best_pk), "count": best_cnt}

        # Processa Série Temporal Mensal
        monthly_timeline = []
        for m_key in sorted(months_map.keys()):
            mb = months_map[m_key]
            by_c = mb.pop("by_chat")
            mb["unique_chats"] = len(by_c)
            mb["top_recipients"] = _top_chats_from_pair_dict(by_c, top_n=4)
            monthly_timeline.append(mb)

        # Estatísticas Descritivas Diárias (Média, Mediana, Desvio Padrão, Percentis, Z-Score)
        daily_counts = sorted(d["total"] for d in days_map.values())
        active_days = len(daily_counts)
        if active_days > 0:
            mean_day = sum(daily_counts) / active_days
            median_day = _calc_percentile(daily_counts, 50)
            p25_day = _calc_percentile(daily_counts, 25)
            p75_day = _calc_percentile(daily_counts, 75)
            p95_day = _calc_percentile(daily_counts, 95)
            std_day = statistics.pstdev(daily_counts) if active_days > 1 else 0.0
        else:
            mean_day = median_day = p25_day = p75_day = p95_day = std_day = 0.0

        for db in days_map.values():
            by_c = db.pop("by_chat")
            db["z_score"] = round((db["total"] - mean_day) / std_day, 2) if std_day > 0 else 0.0
            db["top_recipients"] = _top_chats_from_pair_dict(by_c, top_n=3)

        top_peak_days = sorted(days_map.values(), key=lambda d: d["total"], reverse=True)[:20]

        # Distribuição por Hora (00h–23h), Dia da Semana e Turno
        hourly_distribution = []
        for h in range(24):
            hb = hours_map[h]
            by_c = hb.pop("by_chat")
            hb["pct"] = round((hb["total"] / total_msgs) * 100, 1) if total_msgs > 0 else 0.0
            hb["top_recipient"] = _top_chat_from_int_dict(by_c)
            hourly_distribution.append(hb)

        weekday_distribution = []
        for w in range(7):
            wb = weekdays_map[w]
            by_c = wb.pop("by_chat")
            wb["pct"] = round((wb["total"] / total_msgs) * 100, 1) if total_msgs > 0 else 0.0
            wb["top_recipient"] = _top_chat_from_int_dict(by_c)
            weekday_distribution.append(wb)

        shifts_distribution = []
        for s_idx in range(4):
            sb_s = shifts_map[s_idx]
            by_c = sb_s.pop("by_chat")
            sb_s["pct"] = round((sb_s["total"] / total_msgs) * 100, 1) if total_msgs > 0 else 0.0
            sb_s["top_recipient"] = _top_chat_from_int_dict(by_c)
            shifts_distribution.append(sb_s)

        # Matriz de Destinatários × Tempo ("Para Quem e Quando")
        recipients_matrix = []
        for rb in sorted(recipients_map.values(), key=lambda x: (x["sent"] if direction == "sent" else x["total"]), reverse=True)[:40]:
            d_cnts = rb.pop("days_counts")
            m_cnts = rb.pop("months_counts")
            h_cnts = rb.pop("hours_counts")
            s_cnts = rb.pop("shifts_counts")
            r_deltas = sorted(rb.pop("reply_deltas"))
            rb.pop("first_unix", None)
            rb.pop("last_unix", None)

            act_d = len(d_cnts)
            pk_day_lbl, pk_day_cnt = max(d_cnts.items(), key=lambda kv: kv[1]) if d_cnts else ("-", 0)
            pk_mon_lbl, pk_mon_cnt = max(m_cnts.items(), key=lambda kv: kv[1]) if m_cnts else ("-", 0)
            pk_hr_idx = max(range(24), key=lambda i: h_cnts[i]) if any(h_cnts) else 0
            dom_shift_idx = max(range(4), key=lambda i: s_cnts[i]) if any(s_cnts) else 0

            rb["active_days"] = act_d
            rb["mean_per_active_day"] = round(rb["total"] / act_d, 1) if act_d > 0 else 0.0
            rb["pct_of_total"] = round((rb["total"] / total_msgs) * 100, 1) if total_msgs > 0 else 0.0
            rb["peak_day"] = {"date_br": pk_day_lbl, "count": pk_day_cnt}
            rb["peak_month"] = {"label": pk_mon_lbl, "count": pk_mon_cnt}
            rb["peak_hour"] = {"label": f"{pk_hr_idx:02d}h", "count": h_cnts[pk_hr_idx]}
            rb["dominant_shift"] = shift_names[dom_shift_idx]
            rb["median_reply_sec"] = round(_calc_percentile(r_deltas, 50), 1) if r_deltas else None
            recipients_matrix.append(rb)

        # KPIs Gerais de Ciência de Dados
        span_days = max(1, int((max_unix - min_unix) // 86400) + 1) if (min_unix and max_unix) else 0
        sorted_global_deltas = sorted(global_response_deltas)
        peak_month_obj = max(monthly_timeline, key=lambda m: m["total"]) if monthly_timeline else None
        peak_day_obj = top_peak_days[0] if top_peak_days else None
        peak_hour_obj = max(hourly_distribution, key=lambda h: h["total"]) if hourly_distribution else None
        peak_weekday_obj = max(weekday_distribution, key=lambda w: w["total"]) if weekday_distribution else None
        dom_shift_obj = max(shifts_distribution, key=lambda s: s["total"]) if shifts_distribution else None

        max_heatmap_val = max((max(row) for row in heatmap_7x24), default=0)

        chats_selector = [
            {"pk": s["pk"], "name": s["name"], "message_count": s["message_count"], "is_group": s["is_group"]}
            for s in sorted(data_manager.sessions_by_pk.values(), key=lambda c: c["message_count"], reverse=True)
            if s["message_count"] > 0
        ]

        result_payload = {
            "filters": {
                "session_pk": session_pk,
                "session_name": _chat_name(session_pk) if session_pk is not None else "Todas as Conversas (Global)",
                "direction": direction,
                "only_exact_ts": only_exact_ts,
            },
            "kpis": {
                "total_messages": total_msgs,
                "sent_count": sent_count,
                "received_count": received_count,
                "sent_pct": round((sent_count / total_msgs) * 100, 1) if total_msgs > 0 else 0.0,
                "received_pct": round((received_count / total_msgs) * 100, 1) if total_msgs > 0 else 0.0,
                "exact_ts_count": exact_ts_count,
                "approx_ts_count": approx_ts_count,
                "first_date": convert_apple_timestamp(min_unix)["date_only"] if min_unix else "-",
                "last_date": convert_apple_timestamp(max_unix)["date_only"] if max_unix else "-",
                "span_days": span_days,
                "active_days": active_days,
                "activity_density_pct": round((active_days / span_days) * 100, 1) if span_days > 0 else 0.0,
                "mean_per_active_day": round(mean_day, 2),
                "median_per_active_day": round(median_day, 2),
                "std_per_active_day": round(std_day, 2),
                "p25_per_active_day": round(p25_day, 1),
                "p75_per_active_day": round(p75_day, 1),
                "p95_per_active_day": round(p95_day, 1),
                "avg_chars_per_msg": round(total_chars / text_msgs_count, 1) if text_msgs_count > 0 else 0.0,
                "median_response_time_sec": round(_calc_percentile(sorted_global_deltas, 50), 1) if sorted_global_deltas else None,
                "mean_response_time_sec": round(sum(sorted_global_deltas) / len(sorted_global_deltas), 1) if sorted_global_deltas else None,
                "peak_month": peak_month_obj,
                "peak_day": peak_day_obj,
                "peak_hour": peak_hour_obj,
                "peak_weekday": peak_weekday_obj,
                "dominant_shift": dom_shift_obj,
            },
            "monthly_timeline": monthly_timeline,
            "top_peak_days": top_peak_days,
            "hourly_distribution": hourly_distribution,
            "weekday_distribution": weekday_distribution,
            "shifts_distribution": shifts_distribution,
            "heatmap_7x24": {
                "weekdays": weekday_names,
                "matrix": heatmap_7x24,
                "max_value": max_heatmap_val,
            },
            "recipients_matrix": recipients_matrix,
            "chats_selector": chats_selector,
        }
        data_manager.query_cache[cache_key] = result_payload
        return result_payload
    finally:
        conn.close()


@app.get("/api/forensic/tamper-check")
def api_forensic_tamper_check():
    """
    Identificador Forense de Alterações, Exclusões e Anomalias (Tamper & Anomaly Detector):
    Realiza 5 camadas de auditoria técnica:
    1. Verificação de Integridade em Tempo Real (Baseline SHA-256 dos bancos e mídias no disco)
    2. Cabeçalho Binário SQLite (File Change Counter, Freelist pages, SQLite Version, PRAGMA integrity_check)
    3. Auditoria de Exclusões / Lacunas de Chave Primária (Z_PRIMARYKEY.Z_MAX vs COUNT(*) e intervalos de Z_PK apagados)
    4. Divergências Físicas de Mídia (Tamanho em bytes ZFILESIZE no banco vs arquivo físico no disco, e Resolução ZLATITUDE/ZLONGITUDE vs pixels reais)
    5. Anomalias de Timestamp / Manipulação Pós-Extração (ex.: timestamps truncados por anonimização ou inversões cronológicas entre ZSORT e ZMESSAGEDATE)
    """
    live_verification = data_manager.verify_live_baseline()

    cached_static = data_manager.query_cache.get("tamper_static")
    if cached_static is not None and live_verification.get("is_intact"):
        return {
            "live_baseline": live_verification,
            **cached_static,
        }

    # 1. Cabeçalho Binário SQLite (primeiros 100 bytes de ChatStorage)
    sqlite_header_info: Dict[str, Any] = {}
    if data_manager.chat_db_path and os.path.isfile(data_manager.chat_db_path):
        try:
            with open(data_manager.chat_db_path, "rb") as fp:
                hdr = fp.read(100)
            if len(hdr) >= 100 and hdr[:15] == b"SQLite format 3":
                page_size = struct.unpack(">H", hdr[16:18])[0]
                if page_size == 1:
                    page_size = 65536
                change_counter = struct.unpack(">I", hdr[24:28])[0]
                page_count = struct.unpack(">I", hdr[28:32])[0]
                freelist_trunk = struct.unpack(">I", hdr[32:36])[0]
                freelist_count = struct.unpack(">I", hdr[36:40])[0]
                schema_cookie = struct.unpack(">I", hdr[40:44])[0]
                user_version = struct.unpack(">I", hdr[60:64])[0]
                version_valid_for = struct.unpack(">I", hdr[92:96])[0]
                sqlite_ver_num = struct.unpack(">I", hdr[96:100])[0]
                v_maj = sqlite_ver_num // 1000000
                v_min = (sqlite_ver_num // 1000) % 1000
                v_rel = sqlite_ver_num % 1000
                sqlite_header_info = {
                    "magic": "SQLite format 3",
                    "page_size": page_size,
                    "page_count": page_count,
                    "file_change_counter": change_counter,
                    "version_valid_for": version_valid_for,
                    "header_counter_match": change_counter == version_valid_for,
                    "freelist_pages": freelist_count,
                    "freelist_trunk_page": freelist_trunk,
                    "schema_cookie": schema_cookie,
                    "user_version": user_version,
                    "sqlite_engine_version": f"{v_maj}.{v_min}.{v_rel} ({sqlite_ver_num})",
                    "was_vacuumed_or_rebuilt": freelist_count == 0,
                }
        except Exception:
            pass

    conn = data_manager._get_chat_conn()
    try:
        cur = conn.cursor()

        # PRAGMA quick_check
        try:
            pragma_res = cur.execute("PRAGMA quick_check(1)").fetchone()[0]
        except Exception as e:
            pragma_res = str(e)
        sqlite_header_info["pragma_quick_check"] = pragma_res

        # 2. Auditoria Z_PRIMARYKEY (iOS) ou sqlite_sequence (Android) vs Registros Atuais (Estimativa de Registros Apagados)
        table_deletions = []
        if data_manager.db_platform == "ios":
            try:
                for r in cur.execute("SELECT Z_ENT, Z_NAME, Z_MAX FROM Z_PRIMARYKEY ORDER BY Z_ENT ASC").fetchall():
                    tbl_name = f"Z{r['Z_NAME'].upper()}"
                    z_max = r["Z_MAX"] or 0
                    try:
                        cnt, min_pk, max_pk = cur.execute(
                            f"SELECT COUNT(*), COALESCE(MIN(Z_PK), 0), COALESCE(MAX(Z_PK), 0) FROM {tbl_name}"
                        ).fetchone()
                        missing_count = max(0, z_max - cnt)
                        table_deletions.append({
                            "entity": r["Z_NAME"],
                            "table": tbl_name,
                            "current_rows": cnt,
                            "min_pk": min_pk,
                            "max_pk": max_pk,
                            "z_max_watermark": z_max,
                            "estimated_deleted_rows": missing_count,
                            "deletion_ratio_pct": round((missing_count / z_max) * 100, 1) if z_max > 0 else 0.0,
                        })
                    except Exception:
                        pass
            except Exception:
                pass
        else:
            # Android: verifica sqlite_sequence e tabelas principais (message, chat, jid, message_media, messages, chat_list)
            seq_map: Dict[str, int] = {}
            try:
                for sr in cur.execute("SELECT name, seq FROM sqlite_sequence").fetchall():
                    seq_map[str(sr[0])] = int(sr[1] or 0)
            except Exception:
                pass
            candidate_tables = ["message", "chat", "jid", "message_media", "message_location", "message_vcard", "messages", "chat_list"]
            existing_tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for tbl_name in candidate_tables:
                if tbl_name not in existing_tables:
                    continue
                try:
                    cols = {r[1] for r in cur.execute(f"PRAGMA table_info({tbl_name})").fetchall()}
                    pk_col = "_id" if "_id" in cols else ("message_row_id" if "message_row_id" in cols else None)
                    if not pk_col:
                        continue
                    cnt, min_pk, max_pk = cur.execute(
                        f"SELECT COUNT(*), COALESCE(MIN({pk_col}), 0), COALESCE(MAX({pk_col}), 0) FROM {tbl_name} WHERE {pk_col} > 0"
                    ).fetchone()
                    watermark = max(seq_map.get(tbl_name, 0), max_pk or 0)
                    missing_count = max(0, watermark - cnt)
                    table_deletions.append({
                        "entity": f"Android ({tbl_name})",
                        "table": tbl_name,
                        "current_rows": cnt,
                        "min_pk": min_pk,
                        "max_pk": max_pk,
                        "z_max_watermark": watermark,
                        "estimated_deleted_rows": missing_count,
                        "deletion_ratio_pct": round((missing_count / watermark) * 100, 1) if watermark > 0 else 0.0,
                    })
                except Exception:
                    pass

        # 3. Lacunas de Z_PK / _id em ZWAMESSAGE (Intervalos de mensagens apagadas)
        pks = [r[0] for r in cur.execute("SELECT Z_PK FROM ZWAMESSAGE WHERE Z_PK > 0 ORDER BY Z_PK ASC").fetchall()]
        pk_gaps = []
        total_missing_pks = 0
        if pks:
            if pks[0] > 1:
                gap_sz = pks[0] - 1
                total_missing_pks += gap_sz
                pk_gaps.append({
                    "start_pk": 1,
                    "end_pk": pks[0] - 1,
                    "missing_count": gap_sz,
                    "before_pk": None,
                    "after_pk": pks[0],
                    "note": "Bloco inicial de mensagens removido antes do primeiro registro remanescente",
                })
            for i in range(1, len(pks)):
                prev_pk = pks[i - 1]
                curr_pk = pks[i]
                if curr_pk - prev_pk > 1:
                    gap_sz = (curr_pk - prev_pk) - 1
                    total_missing_pks += gap_sz
                    pk_gaps.append({
                        "start_pk": prev_pk + 1,
                        "end_pk": curr_pk - 1,
                        "missing_count": gap_sz,
                        "before_pk": prev_pk,
                        "after_pk": curr_pk,
                    })

        # Ordena os maiores blocos de lacunas para exibição pericial
        largest_gaps = sorted(pk_gaps, key=lambda g: g["missing_count"], reverse=True)[:35]
        # Enriquece os maiores blocos com a conversa e data imediatamente posterior
        for g in largest_gaps:
            if g.get("after_pk"):
                after_row = cur.execute(
                    "SELECT ZCHATSESSION, ZMESSAGEDATE FROM ZWAMESSAGE WHERE Z_PK = ?",
                    (g["after_pk"],),
                ).fetchone()
                if after_row:
                    sess = data_manager.sessions_by_pk.get(after_row["ZCHATSESSION"], {})
                    g["session_pk"] = after_row["ZCHATSESSION"]
                    g["session_name"] = sess.get("name", f"Chat #{after_row['ZCHATSESSION']}")
                    g["context_date"] = convert_apple_timestamp(after_row["ZMESSAGEDATE"])["formatted"]

        # 4. Divergências entre Metadados do Banco (ZWAMEDIAITEM / message_media) e Arquivo Físico na pasta Media
        mi_cols = {r[1] for r in cur.execute("PRAGMA table_info(ZWAMEDIAITEM)").fetchall()}
        hash_select = ", mi.ZANDROIDFILEHASH" if "ZANDROIDFILEHASH" in mi_cols else ", NULL AS ZANDROIDFILEHASH"
        media_rows = cur.execute(f"""
            SELECT
                m.Z_PK AS msg_pk,
                m.ZCHATSESSION,
                m.ZMESSAGETYPE,
                m.ZMESSAGEDATE,
                m.ZISFROMME,
                m.ZFROMJID,
                m.ZGROUPMEMBER,
                m.ZPUSHNAME,
                mi.Z_PK AS media_pk,
                mi.ZMEDIALOCALPATH,
                mi.ZFILESIZE,
                mi.ZLATITUDE,
                mi.ZLONGITUDE
                {hash_select}
            FROM ZWAMESSAGE m
            JOIN ZWAMEDIAITEM mi ON m.ZMEDIAITEM = mi.Z_PK
            WHERE mi.ZMEDIALOCALPATH IS NOT NULL
            ORDER BY m.Z_PK ASC
        """).fetchall()

        media_discrepancies = []
        for r in media_rows:
            resolved_p = data_manager.resolve_media_path(r["ZMEDIALOCALPATH"])
            if not resolved_p:
                continue
            props = data_manager.get_file_properties(resolved_p)
            disk_sz = props.get("size_bytes", 0)
            db_sz = r["ZFILESIZE"] or 0

            issues = []
            if db_sz > 0 and disk_sz != db_sz:
                diff_bytes = disk_sz - db_sz
                issues.append(
                    f"Tamanho divergente: Banco registra {format_file_size(db_sz)}, mas arquivo no disco possui {format_file_size(disk_sz)} (diferença de {diff_bytes:+,} bytes)"
                )

            # No Android, compara também o file_hash (SHA-256 Base64 gravado pelo WhatsApp no banco) com o SHA-256 real do arquivo no disco
            if r["ZANDROIDFILEHASH"] and props.get("sha256"):
                expected_android_sha = decode_android_b64_sha256(r["ZANDROIDFILEHASH"])
                if expected_android_sha and expected_android_sha.lower() != props["sha256"].lower():
                    issues.append(
                        f"Hash SHA-256 divergente do banco Android (file_hash): Banco registra {expected_android_sha[:16]}..., mas arquivo no disco possui {props['sha256'][:16]}..."
                    )

            if r["ZMESSAGETYPE"] == 1 and r["ZLATITUDE"] and r["ZLONGITUDE"] and props.get("width") and props.get("height"):
                try:
                    db_h = int(float(r["ZLATITUDE"]))
                    db_w = int(float(r["ZLONGITUDE"]))
                    if db_w > 180 and (db_w != props["width"] or db_h != props["height"]):
                        issues.append(
                            f"Resolução divergente: Banco registra {db_w}×{db_h} px, mas imagem no disco possui {props['width']}×{props['height']} px"
                        )
                except (ValueError, TypeError):
                    pass

            if issues:
                sess = data_manager.sessions_by_pk.get(r["ZCHATSESSION"], {})
                media_discrepancies.append({
                    "msg_pk": r["msg_pk"],
                    "media_pk": r["media_pk"],
                    "session_pk": r["ZCHATSESSION"],
                    "session_name": sess.get("name", f"Chat #{r['ZCHATSESSION']}"),
                    "sender_name": data_manager.resolve_sender_name(r),
                    "date": convert_apple_timestamp(r["ZMESSAGEDATE"])["formatted"],
                    "filename": os.path.basename(resolved_p),
                    "sha256": props.get("sha256"),
                    "db_size": db_sz,
                    "disk_size": disk_sz,
                    "issues": issues,
                })

        # 5. Anomalias de Timestamp e Sinais de Edição Pós-Extração (Anonimização / Truncamento)
        truncated_ts_count = cur.execute(
            "SELECT COUNT(*) FROM ZWAMESSAGE WHERE ZMESSAGEDATE IS NOT NULL AND ZMESSAGEDATE > 0 AND ZMESSAGEDATE < 1000000"
        ).fetchone()[0]
        truncated_samples = []
        for r in cur.execute("""
            SELECT Z_PK, ZCHATSESSION, ZMESSAGEDATE, ZSENTDATE, ZTEXT
            FROM ZWAMESSAGE
            WHERE ZMESSAGEDATE IS NOT NULL AND ZMESSAGEDATE > 0 AND ZMESSAGEDATE < 1000000
            ORDER BY Z_PK DESC LIMIT 20
        """).fetchall():
            sess = data_manager.sessions_by_pk.get(r["ZCHATSESSION"], {})
            truncated_samples.append({
                "msg_pk": r["Z_PK"],
                "session_pk": r["ZCHATSESSION"],
                "session_name": sess.get("name", f"Chat #{r['ZCHATSESSION']}"),
                "raw_zmessagedate": r["ZMESSAGEDATE"],
                "raw_zsentdate": r["ZSENTDATE"],
                "reconstructed_date": convert_apple_timestamp(r["ZMESSAGEDATE"])["formatted"],
                "text_preview": (r["ZTEXT"] or "")[:120],
            })

        # Verifica inversões cronológicas severas (> 10 min) dentro da mesma conversa em timestamps não truncados
        # No Android, ZMESSAGEDATE está em milissegundos (600.000 ms = 10 min); no iOS está em segundos (600 s = 10 min)
        inv_threshold = 600_000 if data_manager.db_platform in ("android_modern", "android_legacy") else 600
        ts_inversions = []
        valid_ts_rows = cur.execute("""
            SELECT Z_PK, ZCHATSESSION, ZSORT, ZMESSAGEDATE, ZTEXT
            FROM ZWAMESSAGE
            WHERE ZMESSAGEDATE >= 1000000
            ORDER BY ZCHATSESSION ASC, ZSORT ASC, Z_PK ASC
        """).fetchall()
        for idx in range(1, len(valid_ts_rows)):
            curr = valid_ts_rows[idx]
            prev = valid_ts_rows[idx - 1]
            if curr["ZCHATSESSION"] == prev["ZCHATSESSION"]:
                if curr["ZMESSAGEDATE"] < prev["ZMESSAGEDATE"] - inv_threshold:
                    sess = data_manager.sessions_by_pk.get(curr["ZCHATSESSION"], {})
                    ts_inversions.append({
                        "msg_pk": curr["Z_PK"],
                        "prev_pk": prev["Z_PK"],
                        "session_pk": curr["ZCHATSESSION"],
                        "session_name": sess.get("name", f"Chat #{curr['ZCHATSESSION']}"),
                        "prev_date": convert_apple_timestamp(prev["ZMESSAGEDATE"])["formatted"],
                        "curr_date": convert_apple_timestamp(curr["ZMESSAGEDATE"])["formatted"],
                    })

        static_payload = {
            "sqlite_header": sqlite_header_info,
            "table_deletions": table_deletions,
            "message_pk_gaps": {
                "total_gap_blocks": len(pk_gaps),
                "total_missing_pks": total_missing_pks,
                "largest_gaps": largest_gaps,
            },
            "media_discrepancies": {
                "total": len(media_discrepancies),
                "items": media_discrepancies,
            },
            "timestamp_anomalies": {
                "truncated_timestamps_count": truncated_ts_count,
                "truncated_samples": truncated_samples,
                "chronological_inversions_count": len(ts_inversions),
                "chronological_inversions": ts_inversions[:20],
            },
        }
        data_manager.query_cache["tamper_static"] = static_payload
        return {
            "live_baseline": live_verification,
            **static_payload,
        }
    finally:
        conn.close()


@app.get("/api/media/file")
def api_serve_media_file(path: str = Query(..., description="Caminho relativo dentro da pasta Media")):
    if not data_manager.media_dir_path:
        raise HTTPException(status_code=404, detail="Pasta Media não configurada")

    media_root = Path(data_manager.media_dir_path).resolve()
    rel_clean = path.replace("\\", "/").lstrip("/")
    target = (media_root / rel_clean).resolve()

    if not target.is_relative_to(media_root) or not target.is_file():
        raise HTTPException(status_code=404, detail="Arquivo de mídia não encontrado")

    ext = target.suffix.lower()
    media_type_map = {
        ".opus": "audio/ogg",
        ".ogg": "audio/ogg",
        ".aac": "audio/aac",
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
    }
    mime = media_type_map.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return FileResponse(
        str(target),
        media_type=mime,
        filename=target.name,
        headers={"Cache-Control": "public, max-age=3600"},
    )


# ==============================================================================
# SELETOR DESKTOP (TKINTER COM FALLBACK NATIVO WINDOWS POWERSHELL / GTK / ZENITY)
# ==============================================================================

def _enable_windows_dpi_awareness():
    """Evita interface Tkinter borrada em telas High-DPI (125%/150%/200%) no Windows."""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                import ctypes
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def open_native_folder_dialog(initial_dir: str) -> Optional[str]:
    """
    Abre seletor de pasta nativo compatível com Windows, Linux e macOS.
    Executa Tkinter em subprocesso isolado para evitar conflitos de thread (Tcl_AsyncDelete no Windows)
    quando acionado a partir de endpoints FastAPI.
    """
    safe_init = initial_dir if initial_dir and os.path.isdir(initial_dir) else os.getcwd()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    # 1. Tkinter em subprocesso dedicado (seguro em threads no Windows/Linux/macOS)
    tk_snippet = (
        "import os, sys, tkinter as tk; from tkinter import filedialog; "
        "init = sys.argv[1] if len(sys.argv) > 1 and os.path.isdir(sys.argv[1]) else os.getcwd(); "
        "r = tk.Tk(); r.withdraw(); "
        "r.attributes('-topmost', True); "
        "d = filedialog.askdirectory(initialdir=init, title='Selecione a pasta com os arquivos do WhatsApp'); "
        "r.destroy(); "
        "sys.stdout.buffer.write((d or '').encode('utf-8'))"
    )
    try:
        res = subprocess.run(
            [sys.executable, "-c", tk_snippet, safe_init],
            capture_output=True,
            timeout=180,
            creationflags=creationflags,
        )
        if res.returncode == 0:
            chosen = res.stdout.decode("utf-8", errors="replace").strip()
            return chosen or None
    except Exception:
        pass

    # 2. Fallback nativo Windows (PowerShell + Windows Forms FolderBrowserDialog)
    if os.name == "nt":
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$dlg.Description = 'Selecione a pasta com os arquivos do WhatsApp'; "
            "$dlg.SelectedPath = $env:WF_INIT_DIR; "
            "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }"
        )
        try:
            env = os.environ.copy()
            env["WF_INIT_DIR"] = safe_init
            res = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
                capture_output=True,
                timeout=180,
                env=env,
                creationflags=creationflags,
            )
            if res.returncode == 0:
                chosen = res.stdout.decode("utf-8", errors="replace").strip()
                if chosen:
                    return chosen
        except Exception:
            pass
        return None

    # 3. Fallback macOS (AppleScript)
    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["osascript", "-e", 'POSIX path of (choose folder with prompt "Selecione a pasta com os arquivos do WhatsApp")'],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except Exception:
            pass

    # 4. Fallback Linux (Zenity)
    try:
        res = subprocess.run(
            ["zenity", "--file-selection", "--directory", f"--filename={safe_init}/", "--title=Selecione a pasta com os arquivos do WhatsApp"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return None


def launch_selector_gui(default_dir: str) -> Optional[Dict[str, Any]]:
    """
    Exibe a janela inicial para o usuário assinalar/confirmar os caminhos antes de subir o localhost.
    1. Tenta usar Tkinter completo (nativo no Windows, macOS e Linux com python3-tk).
    2. No Linux sem python3-tk, tenta GTK3 (PyGObject).
    3. Se não houver display gráfico ativo, retorna os caminhos auto-detectados na pasta atual.
    """
    detected = auto_detect_paths(default_dir)

    # 1. Tenta Tkinter
    tk_started = False
    try:
        _enable_windows_dpi_awareness()
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox

        result: Dict[str, Any] = {"confirmed": False}

        root = tk.Tk()
        root.title("WhatsApp Forensic Workstation - Configuração de Arquivos")
        root.geometry("760x420")
        root.minsize(680, 380)
        root.resizable(True, True)

        style = ttk.Style(root)
        preferred_themes = ("vista", "xpnative", "clam") if os.name == "nt" else ("clam", "default")
        for th in preferred_themes:
            if th in style.theme_names():
                try:
                    style.theme_use(th)
                    break
                except Exception:
                    pass

        frame = ttk.Frame(root, padding=18)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text="Visualizador de Conversas e Mídias do WhatsApp",
            font=("Segoe UI", 13, "bold"),
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))

        ttk.Label(
            frame,
            text="Selecione a pasta base ou assinale individualmente os arquivos SQLite e a pasta Media:",
            foreground="#555555",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 14))

        base_var = tk.StringVar(value=detected["base_dir"])
        chat_var = tk.StringVar(value=detected["chat_db"])
        contacts_var = tk.StringVar(value=detected["contacts_db"])
        media_var = tk.StringVar(value=detected["media_dir"])
        port_var = tk.StringVar(value="8000")
        open_browser_var = tk.BooleanVar(value=True)

        def on_browse_base():
            d = filedialog.askdirectory(initialdir=base_var.get() or default_dir, title="Selecionar Pasta Base")
            if d:
                det = auto_detect_paths(d)
                base_var.set(det["base_dir"])
                if det["chat_db"]:
                    chat_var.set(det["chat_db"])
                if det["contacts_db"]:
                    contacts_var.set(det["contacts_db"])
                if det["media_dir"]:
                    media_var.set(det["media_dir"])

        def on_browse_chat():
            f = filedialog.askopenfilename(
                initialdir=base_var.get() or default_dir,
                title="Selecionar ChatStorage (.sqlite)",
                filetypes=[("SQLite Database", "*.sqlite *.db *.sqlite3"), ("Todos os arquivos", "*.*")],
            )
            if f:
                chat_var.set(f)

        def on_browse_contacts():
            f = filedialog.askopenfilename(
                initialdir=base_var.get() or default_dir,
                title="Selecionar Contacts (.sqlite)",
                filetypes=[("SQLite Database", "*.sqlite *.db *.sqlite3"), ("Todos os arquivos", "*.*")],
            )
            if f:
                contacts_var.set(f)

        def on_browse_media():
            d = filedialog.askdirectory(initialdir=media_var.get() or base_var.get() or default_dir, title="Selecionar Pasta Media")
            if d:
                media_var.set(d)

        rows_cfg = [
            ("Pasta Base:", base_var, on_browse_base),
            ("Banco de Conversas (ChatStorage / msgstore.db):", chat_var, on_browse_chat),
            ("Banco de Contatos (Contacts / wa.db):", contacts_var, on_browse_contacts),
            ("Pasta de Mídias (Media):", media_var, on_browse_media),
        ]

        for idx, (label_text, var, cmd) in enumerate(rows_cfg, start=2):
            ttk.Label(frame, text=label_text).grid(row=idx, column=0, sticky="w", pady=6, padx=(0, 8))
            entry = ttk.Entry(frame, textvariable=var, width=52)
            entry.grid(row=idx, column=1, sticky="ew", pady=6)
            ttk.Button(frame, text="Procurar...", command=cmd).grid(row=idx, column=2, sticky="e", padx=(8, 0), pady=6)

        opts_frame = ttk.Frame(frame)
        opts_frame.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(12, 6))
        ttk.Label(opts_frame, text="Porta Localhost:").pack(side=tk.LEFT)
        ttk.Entry(opts_frame, textvariable=port_var, width=8).pack(side=tk.LEFT, padx=(6, 20))
        ttk.Checkbutton(opts_frame, text="Abrir navegador automaticamente ao iniciar", variable=open_browser_var).pack(side=tk.LEFT)

        def on_start():
            c_path = chat_var.get().strip()
            if not c_path or not os.path.isfile(c_path):
                messagebox.showerror("Arquivo obrigatório", "Por favor, selecione um banco de conversas válido (iOS ChatStorage.sqlite ou Android msgstore.db).")
                return
            result["confirmed"] = True
            result["base_dir"] = base_var.get().strip()
            result["chat_db"] = c_path
            result["contacts_db"] = contacts_var.get().strip()
            result["media_dir"] = media_var.get().strip()
            try:
                result["port"] = int(port_var.get().strip())
            except ValueError:
                result["port"] = 8000
            result["open_browser"] = bool(open_browser_var.get())
            root.destroy()

        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=7, column=0, columnspan=3, sticky="e", pady=(18, 0))
        ttk.Button(btn_frame, text="Cancelar", command=root.destroy).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(btn_frame, text="Iniciar Servidor Localhost", command=on_start).pack(side=tk.RIGHT)

        frame.columnconfigure(1, weight=1)
        tk_started = True
        root.mainloop()
        return result if result.get("confirmed") else None

    except Exception:
        if tk_started:
            return None
        # Caso python3-tk não esteja instalado no sistema (ex.: Linux), tenta janela GTK3 (PyGObject)
        if os.name != "nt":
            try:
                import gi
                gi.require_version("Gtk", "3.0")
                from gi.repository import Gtk

                result = {"confirmed": False}

                win = Gtk.Window(title="WhatsApp Forensic Workstation - Configuração de Arquivos")
                win.set_default_size(680, 360)
                win.set_border_width(16)
                win.set_position(Gtk.WindowPosition.CENTER)

                vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
                win.add(vbox)

                title_lbl = Gtk.Label()
                title_lbl.set_markup("<b><big>Visualizador de Conversas e Mídias do WhatsApp</big></b>")
                title_lbl.set_xalign(0)
                vbox.pack_start(title_lbl, False, False, 0)

                sub_lbl = Gtk.Label(label="Confirme ou selecione a pasta e os arquivos SQLite antes de iniciar o localhost:")
                sub_lbl.set_xalign(0)
                vbox.pack_start(sub_lbl, False, False, 4)

                grid = Gtk.Grid(column_spacing=8, row_spacing=8)
                vbox.pack_start(grid, True, True, 0)

                entries = {}
                fields = [
                    ("base_dir", "Pasta Base:", detected["base_dir"], True),
                    ("chat_db", "Banco Conversas (ChatStorage / msgstore.db):", detected["chat_db"], False),
                    ("contacts_db", "Banco Contatos (Contacts / wa.db):", detected["contacts_db"], False),
                    ("media_dir", "Pasta de Mídias (Media):", detected["media_dir"], True),
                ]

                for row_idx, (key, label_text, initial_val, is_folder) in enumerate(fields):
                    lbl = Gtk.Label(label=label_text)
                    lbl.set_xalign(0)
                    ent = Gtk.Entry()
                    ent.set_hexpand(True)
                    ent.set_text(initial_val or "")
                    entries[key] = ent

                    btn = Gtk.Button(label="Procurar...")

                    def make_handler(k=key, folder_mode=is_folder):
                        def _handler(_btn):
                            action = Gtk.FileChooserAction.SELECT_FOLDER if folder_mode else Gtk.FileChooserAction.OPEN
                            dlg = Gtk.FileChooserDialog(
                                title="Selecionar caminho",
                                parent=win,
                                action=action,
                            )
                            dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL, Gtk.STOCK_OPEN, Gtk.ResponseType.OK)
                            cur_val = entries[k].get_text().strip()
                            if cur_val:
                                if os.path.isdir(cur_val):
                                    dlg.set_current_folder(cur_val)
                                elif os.path.isfile(cur_val):
                                    dlg.set_current_folder(os.path.dirname(cur_val))
                            if dlg.run() == Gtk.ResponseType.OK:
                                chosen = dlg.get_filename()
                                if chosen:
                                    entries[k].set_text(chosen)
                                    if k == "base_dir":
                                        det = auto_detect_paths(chosen)
                                        if det["chat_db"]:
                                            entries["chat_db"].set_text(det["chat_db"])
                                        if det["contacts_db"]:
                                            entries["contacts_db"].set_text(det["contacts_db"])
                                        if det["media_dir"]:
                                            entries["media_dir"].set_text(det["media_dir"])
                            dlg.destroy()
                        return _handler

                    btn.connect("clicked", make_handler())
                    grid.attach(lbl, 0, row_idx, 1, 1)
                    grid.attach(ent, 1, row_idx, 1, 1)
                    grid.attach(btn, 2, row_idx, 1, 1)

                hbox_opts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
                port_lbl = Gtk.Label(label="Porta Localhost:")
                port_ent = Gtk.Entry()
                port_ent.set_text("8000")
                port_ent.set_width_chars(6)
                chk_browser = Gtk.CheckButton(label="Abrir navegador automaticamente")
                chk_browser.set_active(True)
                hbox_opts.pack_start(port_lbl, False, False, 0)
                hbox_opts.pack_start(port_ent, False, False, 0)
                hbox_opts.pack_start(chk_browser, False, False, 0)
                vbox.pack_start(hbox_opts, False, False, 4)

                hbox_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                btn_start = Gtk.Button(label="Iniciar Servidor Localhost")
                btn_cancel = Gtk.Button(label="Cancelar")

                def on_start_clicked(_b):
                    result["confirmed"] = True
                    result["base_dir"] = entries["base_dir"].get_text().strip()
                    result["chat_db"] = entries["chat_db"].get_text().strip()
                    result["contacts_db"] = entries["contacts_db"].get_text().strip()
                    result["media_dir"] = entries["media_dir"].get_text().strip()
                    try:
                        result["port"] = int(port_ent.get_text().strip())
                    except ValueError:
                        result["port"] = 8000
                    result["open_browser"] = chk_browser.get_active()
                    Gtk.main_quit()

                def on_cancel_clicked(_b):
                    Gtk.main_quit()

                btn_start.connect("clicked", on_start_clicked)
                btn_cancel.connect("clicked", on_cancel_clicked)
                win.connect("destroy", lambda _w: Gtk.main_quit())

                hbox_btns.pack_end(btn_start, False, False, 0)
                hbox_btns.pack_end(btn_cancel, False, False, 0)
                vbox.pack_end(hbox_btns, False, False, 0)

                win.show_all()
                Gtk.main()
                return result if result.get("confirmed") else None
            except Exception:
                pass

    # Fallback final caso executado em modo headless (--no-gui)
    return {
        "confirmed": True,
        "base_dir": detected["base_dir"],
        "chat_db": detected["chat_db"],
        "contacts_db": detected["contacts_db"],
        "media_dir": detected["media_dir"],
        "port": 8000,
        "open_browser": False,
    }


def main():
    global _uvicorn_server
    import argparse
    import uvicorn

    _configure_windows_console()

    parser = argparse.ArgumentParser(description="Visualizador WhatsApp SQLite + Mídias (FastAPI + Tkinter)")
    parser.add_argument("--dir", default=os.getcwd(), help="Pasta base inicial contendo os arquivos SQLite e Media")
    parser.add_argument("--port", type=int, default=8000, help="Porta do servidor HTTP (padrão: 8000)")
    parser.add_argument("--no-gui", action="store_true", help="Inicia diretamente sem abrir a janela seletora inicial")
    args = parser.parse_args()

    if args.no_gui:
        det = auto_detect_paths(args.dir)
        cfg = {
            "base_dir": det["base_dir"],
            "chat_db": det["chat_db"],
            "contacts_db": det["contacts_db"],
            "media_dir": det["media_dir"],
            "port": args.port,
            "open_browser": False,
        }
    else:
        cfg = launch_selector_gui(args.dir)
        if not cfg:
            print("Inicialização cancelada pelo usuário.")
            sys.exit(0)

    status = data_manager.configure(
        base_dir=cfg.get("base_dir", ""),
        chat_db=cfg.get("chat_db", ""),
        contacts_db=cfg.get("contacts_db", ""),
        media_dir=cfg.get("media_dir", ""),
    )

    port = cfg.get("port", args.port)
    url = f"http://127.0.0.1:{port}"
    print("=" * 65)
    print(f" WhatsApp Forensic Workstation ativo em: {url}")
    print(f" - Plataforma  : {status['platform_label']}")
    print(f" - Chat DB     : {status['chat_db']}")
    print(f" - Contacts DB : {status['contacts_db'] or '(Não informado)'}")
    print(f" - Pasta Media : {status['media_dir'] or '(Não informada)'}")
    print(f" - Estatísticas: {status['stats']['total_chats']} chats | "
          f"{status['stats']['total_messages']} msgs | "
          f"{status['stats']['disk_media_total']} mídias no disco")
    print("=" * 65)

    if cfg.get("open_browser"):
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info")
    _uvicorn_server = uvicorn.Server(config)
    _uvicorn_server.run()


if __name__ == "__main__":
    main()
