"""The publishing subsystem: durable, retryable delivery of approved clips.

Deliberately independent of the render pipeline:

* the render queue in ``app.py`` is an ``asyncio.PriorityQueue`` plus an
  in-memory ``jobs`` dict, so a queued render dies with the API process. A
  publish job must survive a restart, be retryable per destination and be
  worked by a process that is not the API;
* the clips themselves are swept (``JOB_RETENTION_SECONDS``), so a publish job
  copies its approved clip into a staging directory of its own the moment it is
  created (``publishing.media``).

Phase 1 has one platform adapter (Upload-Post, the only posting integration the
app has) and one store (SQLite over stdlib ``sqlite3``). Both are behind small
interfaces — ``publishing.adapters.base.PlatformAdapter`` and
``publishing.db.PublishStore`` — so a direct YouTube/TikTok adapter and a
PostgreSQL store can replace or join them without touching the API or the
worker's claim loop.

Nothing here imports ``app``: the worker runs in its own process and importing
the FastAPI module would boot the whole pipeline (torch, ffmpeg probes) for
nothing.
"""
