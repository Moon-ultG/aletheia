"""
app.py
======
Compression service for Project Aletheia.

The Go gateway calls POST /compress when a session's Redis window exceeds
the byte threshold. This service:

  1. Runs the evicted raw blocks through extraction.compress() (pure SpaCy,
     no LLM calls).
  2. Prepends the resulting summary string onto the session's Redis
     "active window" list (so the next LLM call sees dense context instead
     of the raw history).
  3. Archives the raw blocks + the summary + run metadata into Postgres
     for permanent audit trail.

Environment variables:
  REDIS_URL       e.g. redis://redis:6379/0
  DATABASE_URL    e.g. postgresql://aletheia:aletheia@postgres:5432/aletheia
  SPACY_MODEL     default en_core_web_sm
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
import redis
from flask import Flask, jsonify, request

from extraction import compress, load_model

app = Flask(__name__)

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://aletheia:aletheia@localhost:5432/aletheia")
SPACY_MODEL = os.environ.get("SPACY_MODEL", "en_core_web_sm")
ACTIVE_WINDOW_KEY_FMT = "aletheia:window:{session_id}"  # Redis LIST, same key the Go gateway uses

_nlp = None  # lazy-loaded SpaCy model
_redis_client: redis.Redis | None = None


def get_nlp():
    global _nlp
    if _nlp is None:
        _nlp = load_model(SPACY_MODEL)
    return _nlp


def get_redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = redis.from_url(REDIS_URL, decode_responses=True)
    return _redis_client


def get_pg_conn():
    return psycopg2.connect(DATABASE_URL)


def ensure_session(conn, session_id: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO sessions (session_id)
            VALUES (%s)
            ON CONFLICT (session_id) DO UPDATE SET last_activity = now()
            """,
            (session_id,),
        )


def archive_blocks(conn, session_id: str, blocks: list[dict], run_id: str) -> None:
    with conn.cursor() as cur:
        rows = [
            (
                session_id,
                b["seq"],
                b["role"],
                b["text"],
                len(b["text"].encode("utf-8")),
                run_id,
            )
            for b in blocks
        ]
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO archived_blocks
                (session_id, block_seq, role, raw_text, byte_length, compression_run_id)
            VALUES %s
            """,
            rows,
        )


def record_compression_run(conn, session_id: str, run_id: str, result_dict: dict, blocks_evicted: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO compression_runs
                (compression_run_id, session_id, blocks_evicted, raw_bytes_in,
                 summary_bytes_out, compression_ratio, summary_json)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                session_id,
                blocks_evicted,
                result_dict["raw_byte_length"],
                result_dict["summary_byte_length"],
                result_dict["compression_ratio"],
                json.dumps(result_dict),
            ),
        )


@app.route("/healthz", methods=["GET"])
def healthz():
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()})


@app.route("/compress", methods=["POST"])
def compress_endpoint():
    """
    Request body (sent by the Go gateway):
    {
      "session_id": "abc123",
      "blocks": [
        {"seq": 0, "role": "user", "text": "..."},
        {"seq": 1, "role": "assistant", "text": "..."},
        ...
      ]
    }

    These are the OLDEST blocks the gateway is evicting from the active
    window, in order. We compress them into one summary string and
    prepend it back onto the active window ourselves (so the gateway
    doesn't need to know anything about NLP).
    """
    payload = request.get_json(force=True, silent=True) or {}
    session_id = payload.get("session_id")
    blocks = payload.get("blocks", [])

    if not session_id or not blocks:
        return jsonify({"error": "session_id and non-empty blocks[] are required"}), 400

    raw_text = "\n".join(b.get("text", "") for b in blocks)
    nlp = get_nlp()
    result, summary_text = compress(nlp, session_id, raw_text)
    result_dict = result.to_dict()
    run_id = str(uuid.uuid4())

    # 1. Archive raw + summary + metadata to Postgres (durable audit trail).
    conn = get_pg_conn()
    try:
        ensure_session(conn, session_id)
        archive_blocks(conn, session_id, blocks, run_id)
        record_compression_run(conn, session_id, run_id, result_dict, len(blocks))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # 2. Prepend the dense summary back onto the Redis active window.
    r = get_redis()
    key = ACTIVE_WINDOW_KEY_FMT.format(session_id=session_id)
    summary_entry = json.dumps({
        "role": "system",
        "text": summary_text,
        "type": "compressed_summary",
        "compression_run_id": run_id,
    })
    # RPUSH onto a side list that the gateway reads first; the gateway is
    # responsible for actually removing the evicted raw blocks (it already
    # did that before calling us), we just inject the replacement.
    r.lpush(key, summary_entry)

    return jsonify({
        "session_id": session_id,
        "compression_run_id": run_id,
        "blocks_evicted": len(blocks),
        "summary_text": summary_text,
        "stats": result_dict,
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001)
