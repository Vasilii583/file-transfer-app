import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import psycopg
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse

MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 MB
MAX_TOTAL_STORAGE = 250 * 1024 * 1024  # Prune oldest if existing > 250 MB (keeps total <= ~300 MB)
CHUNK_SIZE = 1024 * 1024  # 1 MB chunks
DEFAULT_TTL_HOURS = 24
MAX_TTL_HOURS = 72
RELEASE_URL = "https://github.com/Vasilii583/file-transfer-app/releases/latest"


def get_database_url() -> str:
    raw = os.environ.get("DATABASE_URL", "").strip()
    m = re.search(r"""postgres(?:ql)?://[^\s"']+""", raw)
    if not m:
        raise RuntimeError("DATABASE_URL environment variable is not set or invalid")
    return m.group(0)


def get_conn() -> psycopg.Connection:
    return psycopg.connect(get_database_url(), autocommit=False)


def init_db() -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS file_transfer;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS file_transfer.transfers (
                    code VARCHAR(16) PRIMARY KEY,
                    filename TEXT NOT NULL,
                    content_type TEXT,
                    file_size BIGINT NOT NULL,
                    chunk_count INT NOT NULL,
                    one_time BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    expires_at TIMESTAMPTZ NOT NULL,
                    downloads INT NOT NULL DEFAULT 0
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS file_transfer.chunks (
                    code VARCHAR(16) REFERENCES file_transfer.transfers(code) ON DELETE CASCADE,
                    chunk_index INT NOT NULL,
                    data BYTEA NOT NULL,
                    PRIMARY KEY (code, chunk_index)
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_transfers_expires_at
                ON file_transfer.transfers(expires_at);
                """
            )
        conn.commit()


def normalize_code(raw: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z]", "", raw or "").strip()
    return cleaned


def cleanup_expired(cur: psycopg.Cursor) -> None:
    cur.execute("DELETE FROM file_transfer.transfers WHERE expires_at < NOW();")


def prune_if_needed(cur: psycopg.Cursor, incoming_limit: int = MAX_TOTAL_STORAGE) -> None:
    cur.execute("SELECT COALESCE(SUM(file_size), 0) FROM file_transfer.transfers;")
    total = int(cur.fetchone()[0])
    while total > incoming_limit:
        cur.execute(
            """
            DELETE FROM file_transfer.transfers
            WHERE code = (
                SELECT code FROM file_transfer.transfers
                ORDER BY created_at ASC
                LIMIT 1
            )
            RETURNING file_size;
            """
        )
        row = cur.fetchone()
        if not row:
            break
        total -= int(row[0])


def generate_unique_code(cur: psycopg.Cursor) -> str:
    for _ in range(30):
        code = f"{secrets.randbelow(900000) + 100000}"
        cur.execute("SELECT 1 FROM file_transfer.transfers WHERE code = %s;", (code,))
        if cur.fetchone() is None:
            return code
    raise RuntimeError("Could not generate a unique transfer code")


def build_content_disposition(filename: str) -> str:
    safe_name = (filename or "file").replace("\r", "").replace("\n", "").strip()
    if not safe_name:
        safe_name = "file"
    ascii_fallback = re.sub(r'[^A-Za-z0-9._ -]', "_", safe_name).strip()
    stem_ascii = os.path.splitext(ascii_fallback)[0].replace("_", "").strip()
    if not stem_ascii:
        ext = os.path.splitext(safe_name)[1]
        ext_ascii = re.sub(r"[^A-Za-z0-9.]", "", ext)
        ascii_fallback = f"download{ext_ascii}"
    ascii_fallback = ascii_fallback.replace('"', "")
    utf8_encoded = quote(safe_name, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\x27\x27{utf8_encoded}'


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="File Transfer Service", version="1.0.0", lifespan=lifespan)


@app.get("/health")
def health():
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                cur.fetchone()
        return {"status": "ok"}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}")


@app.get("/", response_class=HTMLResponse)
def index():
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Передача файлов по коду</title>
  <style>
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: #0f172a;
      color: #e2e8f0;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      margin: 0;
      padding: 24px;
    }}
    .card {{
      background: #1e293b;
      border: 1px solid #334155;
      border-radius: 16px;
      padding: 32px;
      max-width: 480px;
      width: 100%;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.35);
    }}
    h1 {{ margin: 0 0 12px; font-size: 24px; color: #f8fafc; }}
    p {{ color: #94a3b8; line-height: 1.5; margin: 0 0 16px; }}
    .badge {{
      display: inline-block;
      background: #064e3b;
      color: #6ee7b7;
      padding: 4px 12px;
      border-radius: 999px;
      font-size: 13px;
      font-weight: 600;
      margin-bottom: 16px;
    }}
    ul {{ color: #cbd5e1; padding-left: 20px; line-height: 1.7; margin: 0 0 24px; }}
    a.btn {{
      display: inline-block;
      background: #3b82f6;
      color: #ffffff;
      text-decoration: none;
      padding: 12px 20px;
      border-radius: 10px;
      font-weight: 600;
    }}
    a.btn:hover {{ background: #2563eb; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">● Сервер работает</div>
    <h1>Передача файлов по коду</h1>
    <p>Сервис для быстрого обмена файлами между двумя компьютерами по 6-значному коду.</p>
    <ul>
      <li>Максимальный размер файла: 50 МБ</li>
      <li>Срок хранения: 24 часа (автоудаление)</li>
      <li>Поддержка одноразового скачивания</li>
    </ul>
    <a class="btn" href="{RELEASE_URL}">Скачать FileTransfer.exe для Windows</a>
  </div>
</body>
</html>"""


@app.post("/api/upload")
async def upload_file(
    file: UploadFile = File(...),
    one_time: bool = Form(False),
    ttl_hours: int = Form(DEFAULT_TTL_HOURS),
):
    ttl = max(1, min(int(ttl_hours), MAX_TTL_HOURS))
    filename = os.path.basename(file.filename or "file").strip() or "file"
    content_type = file.content_type or "application/octet-stream"
    expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl)

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cleanup_expired(cur)
            prune_if_needed(cur)
            code = generate_unique_code(cur)

            cur.execute(
                """
                INSERT INTO file_transfer.transfers
                    (code, filename, content_type, file_size, chunk_count, one_time, expires_at)
                VALUES (%s, %s, %s, 0, 0, %s, %s);
                """,
                (code, filename, content_type, bool(one_time), expires_at),
            )

            total_size = 0
            chunk_index = 0
            while True:
                data = await file.read(CHUNK_SIZE)
                if not data:
                    break
                total_size += len(data)
                if total_size > MAX_FILE_SIZE:
                    conn.rollback()
                    raise HTTPException(
                        status_code=413,
                        detail=f"Файл слишком большой. Максимальный размер — {MAX_FILE_SIZE // (1024 * 1024)} МБ.",
                    )
                cur.execute(
                    """
                    INSERT INTO file_transfer.chunks (code, chunk_index, data)
                    VALUES (%s, %s, %s);
                    """,
                    (code, chunk_index, psycopg.Binary(data)),
                )
                chunk_index += 1

            cur.execute(
                """
                UPDATE file_transfer.transfers
                SET file_size = %s, chunk_count = %s
                WHERE code = %s;
                """,
                (total_size, chunk_index, code),
            )

        conn.commit()
    except HTTPException:
        raise
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка сохранения файла: {exc}")
    finally:
        await file.close()
        conn.close()

    return {
        "code": code,
        "filename": filename,
        "file_size": total_size,
        "one_time": bool(one_time),
        "expires_at": expires_at.isoformat(),
    }


@app.get("/api/info/{code}")
def get_file_info(code: str):
    clean = normalize_code(code)
    if not clean:
        raise HTTPException(status_code=400, detail="Некорректный код")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cleanup_expired(cur)
            cur.execute(
                """
                SELECT code, filename, content_type, file_size, one_time, expires_at, downloads
                FROM file_transfer.transfers
                WHERE code = %s AND expires_at >= NOW();
                """,
                (clean,),
            )
            row = cur.fetchone()
        conn.commit()

    if not row:
        raise HTTPException(status_code=404, detail="Файл не найден или срок хранения истёк")

    return {
        "code": row[0],
        "filename": row[1],
        "content_type": row[2] or "application/octet-stream",
        "file_size": int(row[3]),
        "one_time": bool(row[4]),
        "expires_at": row[5].isoformat(),
        "downloads": int(row[6]),
    }


@app.get("/api/download/{code}")
def download_file(code: str):
    clean = normalize_code(code)
    if not clean:
        raise HTTPException(status_code=400, detail="Некорректный код")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cleanup_expired(cur)
            cur.execute(
                """
                SELECT filename, content_type, file_size, chunk_count, one_time
                FROM file_transfer.transfers
                WHERE code = %s AND expires_at >= NOW();
                """,
                (clean,),
            )
            row = cur.fetchone()
        conn.commit()

    if not row:
        raise HTTPException(status_code=404, detail="Файл не найден или срок хранения истёк")

    filename, content_type, file_size, chunk_count, one_time = row

    def iter_chunks():
        completed = False
        conn_stream = get_conn()
        try:
            with conn_stream.cursor() as cur_stream:
                for idx in range(int(chunk_count)):
                    cur_stream.execute(
                        """
                        SELECT data FROM file_transfer.chunks
                        WHERE code = %s AND chunk_index = %s;
                        """,
                        (clean, idx),
                    )
                    chunk_row = cur_stream.fetchone()
                    if chunk_row and chunk_row[0]:
                        yield bytes(chunk_row[0])
            completed = True
        finally:
            try:
                if completed:
                    with conn_stream.cursor() as cur_fin:
                        if one_time:
                            cur_fin.execute(
                                "DELETE FROM file_transfer.transfers WHERE code = %s;",
                                (clean,),
                            )
                        else:
                            cur_fin.execute(
                                "UPDATE file_transfer.transfers SET downloads = downloads + 1 WHERE code = %s;",
                                (clean,),
                            )
                    conn_stream.commit()
            finally:
                conn_stream.close()

    headers = {
        "Content-Disposition": build_content_disposition(filename),
        "Content-Length": str(int(file_size)),
        "Cache-Control": "no-store",
    }
    return StreamingResponse(
        iter_chunks(),
        media_type=content_type or "application/octet-stream",
        headers=headers,
    )
