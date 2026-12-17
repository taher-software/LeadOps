"""Agents run by async jobs: each one exposes `run(job_id, data)` and `clear(job_id)`.

Job handlers import the agent module only, never `app.llm`.
"""
