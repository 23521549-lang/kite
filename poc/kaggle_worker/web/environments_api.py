"""The Environments page's back end (trang Môi trường, UI rebuild).

The same routes ``app.py`` already serves inline (``GET/POST /api/environments``,
detail, sync, PAT set/delete, description PATCH, context, codemap rebuild):
this module owns them as one ``APIRouter`` so the page has a single back end
to mount, instead of route handlers scattered through ``create_app``. The
logic is the proven ``app.py`` implementation, carried over unchanged except
for the three gaps fixed here (see below); nothing is invented, and no other
page's routes live here.

Data sources (real only):

* environments are the ``repos`` table in ``web.sqlite3`` (``web/db.py``) —
  ``config.yaml`` is NOT a source for environments;
* a GitHub clone is a real ``git clone`` through ``github_env.py``
  (``clone_with_pat`` / ``pull_with_pat``) or plain git for a public repo;
* session/task counts and spend come from the scheduler store and the
  journal, exactly as ``app.py``'s ``env_card`` reads them. When the
  scheduler store is unavailable a count stays ``None`` — "chưa có dữ liệu
  thật" — never a fabricated zero.

Rules kept from ``app.py`` (Gói 2 / F4):

* 1 environment = 1 repo; the built-in ``Default`` (id ``"default``) has no
  repo and cannot be deleted, synced, given a PAT, or given a description;
* a GitHub clone goes to ``<state>/envs/clone-<12hex>/repo`` and its PAT is
  sealed at rest in ``secrets/github_pat_<id>`` (``workers.write_secret``);
  a failed clone rolls everything back (DB row + folder + PAT file);
* a chat session moves one way only, from Default to a repo environment
  (that route stays in ``app.py``);
* deleting an environment deletes the DB row + the PAT file + the clone
  folder — and nothing else (a local-path repo on disk is never touched,
  the codemap folder is left alone). The delete itself lives in
  ``environments_store.execute_environment_delete`` (guards first, then the
  clone folder, then the row, then the PAT); this router only maps its
  outcomes to HTTP. A duplicate environment name is a 409, never a 500:
  the unique-name ``IntegrityError`` from ``add_repo`` is caught here (the
  old inline route in ``app.py`` lets it escape).

Three gaps fixed here (thuộc phạm vi trang này):

1. Create by URL only (clone-from-URL): the body needs no ``path`` at all —
   ``{"name", "url"}`` (optionally ``branch`` / ``pat``) clones into a
   Kite-managed folder. ``app.py`` already accepted this shape; the router
   keeps it and the tests prove it, so the front end may stop requiring a
   path for a URL create.
2. Sync of a public GitHub repo without a PAT: ``app.py`` always called
   ``pull_with_pat``, which raises "không đọc được file PAT" when no PAT
   file exists — a public repo could never sync without a PAT. Here a
   missing PAT file means a plain ``git pull --ff-only`` (and a plain
   ``git clone`` when the folder is gone), with no credential anywhere;
   the PAT path is only used when a PAT file actually exists.
3. Delete removes the clone folder: ``app.py`` dropped the row and the PAT
   file but left ``<state>/envs/clone-xxx/repo`` on disk. Here the delete
   goes through ``environments_store.execute_environment_delete``: a managed
   clone (a path exactly under ``<state>/envs/clone-*/repo``) is removed
   with ``shutil.rmtree`` on its ``clone-*`` folder; a local-path
   environment's folder is never deleted. The guard is unchanged: an
   active session or a QUEUED/LEASED task blocks the delete with 409 and
   the reason.

The router also owns the v3 environment columns (``environments_store``):
``create_router`` applies them with ``ensure_environments_schema`` right
after ``Store.migrate()`` (startup order: ``cli.py`` migrates, then
``create_app`` builds the routers), and the create-by-URL path registers
the row as ``pending`` through the store before cloning. No delete/clone
logic is duplicated here — the store is the single implementation.

Secrets: a PAT is never logged and never returned to the client after it
is set — the set-PAT endpoint answers ``{"ok": true}`` and the card only
carries ``has_pat`` (whether a PAT file exists).

Mounting (wave tích hợp — this lane does NOT touch ``app.py``):

* in ``create_app`` (``poc/kaggle_worker/web/app.py``, next to the other
  routers around line 2103)::

      from .environments_api import create_router as create_environments_router
      app.include_router(create_environments_router(ctx, auth, audit))

* and remove the inline ``/api/environments*`` route definitions from
  ``app.py`` (the ``environments`` / ``environment`` / ``add_environment`` /
  ``clone_environment`` / ``sync_environment`` / ``remove_environment`` /
  ``set_env_pat`` / ``delete_env_pat`` / ``update_environment`` /
  ``environment_context`` / ``rebuild_environment_codemap`` handlers plus
  the ``EnvIn`` / ``EnvPatchIn`` / ``PatIn`` models) so the two
  registrations do not duplicate each other — the first-registered route
  wins in Starlette, so leaving the inline ones in place would silently
  shadow this router. ``app.py``'s ``KiteToolError`` -> 400 exception
  handler stays where it is; this router relies on it.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from . import codemap_job
from . import env_context
from . import environments_store as env_store
from . import knowledge as know
from . import workers as wk


class EnvIn(BaseModel):
    name: str = Field(max_length=100)
    path: str = Field(default="", max_length=500)
    url: str = Field(default="", max_length=500)
    branch: str | None = Field(default=None, max_length=200)
    pat: str | None = Field(default=None, max_length=500)


class EnvPatchIn(BaseModel):
    """F4: the owner's description of what a repo is for (written by the
    owner, never generated). Empty clears it."""
    description: str = Field(default="", max_length=2000)


class PatIn(BaseModel):
    pat: str = Field(max_length=500)


def _scheduler_store(ctx: Any):
    """The scheduler SQLite store: the chat_sessions registry lives there.
    KiteOps owns the database path; a caller without _store cannot serve the
    routes that need it."""
    ops = ctx.ops()
    factory = getattr(ops, "_store", None)
    if factory is None:
        raise HTTPException(501, "scheduler store chưa sẵn sàng cho session chat")
    return factory()


def _env_rows(ctx: Any) -> list[dict[str, Any]]:
    rows = [{"id": "default", "name": "Default", "path": "", "url": "", "kind": "default",
             "description": None}]
    for repo in ctx.store.repo_rows():
        rows.append({"id": str(repo["id"]), "name": repo["name"], "path": repo["path"],
                     "url": repo["url"], "kind": "github" if repo["url"] else "local",
                     "description": repo.get("description") or ""})
    return rows


def _require_env(ctx: Any, env_id: str) -> dict[str, Any]:
    for row in _env_rows(ctx):
        if row["id"] == env_id:
            return row
    raise HTTPException(404, "không có môi trường này")


def _pat_path(ctx: Any, env_id: str) -> Path:
    return ctx.state_dir / "secrets" / f"github_pat_{env_id}"


def _plain_clone(url: str, dest: Path) -> None:
    """``git clone`` a public repository: https, or a local file:// URL (a sample repo on this
    machine). No credentials of any kind: a URL carrying userinfo is refused, and the PAT path
    is for private repos only (see ``clone_with_pat``)."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "file"):
        raise HTTPException(400, "chỉ nhận URL https (repo công khai) hoặc file:// (repo mẫu trên máy)")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise HTTPException(400, "URL không được nhúng credential (dùng PAT riêng)")
    if parsed.scheme == "https" and (not parsed.netloc or not parsed.path.strip("/")):
        raise HTTPException(400, f"URL không hợp lệ: {url}")
    done = subprocess.run(["git", "clone", "--quiet", url, str(dest)], capture_output=True, text=True)
    if done.returncode != 0:
        raise HTTPException(400, "git clone lỗi: " + (done.stderr or done.stdout).strip()[-300:])


def _plain_pull(repo_path: str) -> str:
    """``git pull --ff-only`` on a public repository, with no credential.

    ``GIT_TERMINAL_PROMPT=0`` and no askpass: a remote that asks for a
    credential fails fast instead of hanging the request. Returns the new
    HEAD. Refuses a non-fast-forward update instead of merging, like
    ``pull_with_pat``.
    """
    repo = Path(repo_path).expanduser().resolve()
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if head.returncode != 0:
        raise HTTPException(400, f"{repo} không phải repo Git có ít nhất một commit")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    env.pop("GIT_ASKPASS", None)
    done = subprocess.run(["git", "-C", str(repo), "pull", "--ff-only", "--quiet"],
                          capture_output=True, text=True, env=env)
    if done.returncode != 0:
        raise HTTPException(400, "git pull lỗi: " + (done.stderr or done.stdout).strip()[-300:])
    after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                           capture_output=True, text=True, check=True)
    return after.stdout.strip()


async def _env_card(ctx: Any, env: dict[str, Any]) -> dict[str, Any]:
    """One environment's card: identity + live repo state + counts. Every source is
    best-effort (a missing repo, a store without the registry, or a lesson lookup that
    fails leaves that field null instead of failing the whole list). Cost counts only
    task-attributed spend (see ``env_cost_usd`` in ``app.py``); chat/pod/bench spend is
    excluded, so the number is a lower bound, never a fabrication. A count that stays
    ``None`` means the scheduler store was unavailable — "chưa có dữ liệu thật" —
    not zero."""
    from .app import env_cost_usd

    card: dict[str, Any] = {**env, "branch": None, "head": None, "clean": None,
                            "last_sync": None, "session_count": None, "task_count": None,
                            "cost_usd": None, "spend_month_usd": None,
                            "lesson_count": None, "recent_commits": [],
                            "has_pat": False, "managed_clone": False}
    if env["id"] != "default":
        card["has_pat"] = _pat_path(ctx, env["id"]).is_file()
    if env["path"]:
        card["managed_clone"] = env_store.managed_clone_parent(ctx.state_dir, env["path"]) is not None
        try:
            status = await ctx.ops().repo_status(env["path"])
            card["branch"] = status.get("branch")
            card["head"] = status.get("head")
            changes = status.get("changes") or ""
            card["clean"] = changes == "(không có thay đổi)"
            card["recent_commits"] = [line for line in (status.get("recent_commits") or "").splitlines()
                                      if line.strip()]
            # Last fetch, from .git/FETCH_HEAD (follows gitdir: pointers).
            card["last_sync"] = env_store.fetch_head_mtime(env["path"])
        except Exception:
            pass
        try:
            lessons = (await ctx.ops().memory_show(env["path"])).get("lessons")
            card["lesson_count"] = len(lessons) if isinstance(lessons, list) else None
        except Exception:
            pass
    try:
        with _scheduler_store(ctx) as store:
            card["session_count"] = len(store.list_chat_sessions(status="active",
                                                                 environment_id=env["id"]))
            tasks = store.list_tasks()
            card["task_count"] = len([t for t in tasks
                                      if t.get("environment_id") == env["id"]])
            card["cost_usd"] = env_cost_usd(ctx.journal(), tasks, str(env["id"]))
            # The card's "Chi tháng này" reads spend_month_usd: the same
            # task-attributed spend, restricted to the current UTC month
            # (env_cost_usd month_only). cost_usd stays the all-time
            # lower bound for any other consumer.
            card["spend_month_usd"] = env_cost_usd(ctx.journal(), tasks, str(env["id"]),
                                                    month_only=True, now=ctx.clock())
    except Exception:
        pass
    return card


async def _clone_environment(ctx: Any, name: str, url: str, branch: str | None,
                             pat: str | None) -> dict[str, Any]:
    """Clone a repo URL into a Kite-managed folder and register it as an environment.

    The row lives in ``environments_store``: registered as ``pending`` before
    the clone, flipped to ``ready`` after it succeeds, discarded when it
    fails. With a PAT the credentialed helper clones (PAT sealed at rest,
    never in the URL); without one the repo must be public and plain
    ``git clone`` runs. Either way the row, the folder and the PAT file are
    all removed again when the clone fails, so a failed clone leaves no
    half-registered environment behind. A taken name is a 409 (the store
    propagates the unique-name ``IntegrityError``); a bad URL is a 400."""
    from ..github_env import GitHubEnvError, clone_with_pat

    local = urlsplit(url)
    if local.scheme == "file":
        # A repository on this machine: only from the folders a path may be added from.
        await ctx.ops().repo_status(unquote(local.path))
    try:
        row = env_store.register_pending_environment(ctx.store, name=name, url=url,
                                                     state_dir=ctx.state_dir)
    except IntegrityError:
        raise HTTPException(409, "tên môi trường đã tồn tại") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    repo_id = int(row["id"])
    dest = Path(row["path"])
    pat_path = _pat_path(ctx, str(repo_id))
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if pat is not None:
            wk.write_secret(pat_path, pat, sealer=ctx.sealer)
            await asyncio.to_thread(clone_with_pat, url, str(dest), pat_path, sealer=ctx.sealer)
        else:
            _plain_clone(url, dest)
    except Exception as exc:
        env_store.discard_pending_environment(ctx.store, repo_id)
        shutil.rmtree(dest.parent, ignore_errors=True)
        try:
            pat_path.unlink()
        except OSError:
            pass
        if isinstance(exc, GitHubEnvError):
            raise HTTPException(400, str(exc)) from exc
        raise
    if branch is not None:
        done = subprocess.run(["git", "-C", str(dest), "checkout", branch, "--"],
                              capture_output=True, text=True)
        if done.returncode != 0:
            env_store.discard_pending_environment(ctx.store, repo_id)
            shutil.rmtree(dest.parent, ignore_errors=True)
            try:
                pat_path.unlink()
            except OSError:
                pass
            raise HTTPException(400, f"không checkout được branch {branch}: "
                                     + (done.stderr or done.stdout).strip()[-200:])
    env_store.mark_environment_ready(ctx.store, repo_id)
    return {"id": str(repo_id), "path": str(dest), "cloned": True}


def create_router(ctx: Any, auth: Any, audit: Any) -> APIRouter:
    """The Environments router; mounted into ``create_app`` by the wave tích hợp
    (see the module docstring for the mount point and what it removes).

    Applies the v3 environment columns (``environments_store``) on top of the
    ``Store.migrate()`` that already ran at startup; idempotent, safe to
    re-run on every startup."""
    env_store.ensure_environments_schema(ctx.store.engine)
    router = APIRouter()

    @router.get("/api/environments")
    async def environments(request: Request):
        auth(request)
        return {"environments": [await _env_card(ctx, env) for env in _env_rows(ctx)]}

    @router.get("/api/environments/{env_id}")
    async def environment(env_id: str, request: Request):
        auth(request)
        return await _env_card(ctx, _require_env(ctx, env_id))

    @router.post("/api/environments")
    async def add_environment(body: EnvIn, request: Request):
        session = auth(request)
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", body.name):
            raise HTTPException(400, "tên môi trường chỉ gồm chữ, số, '.', '_', '-'")
        name, url = body.name.strip(), (body.url or "").strip()
        path = (body.path or "").strip()
        branch = (body.branch or "").strip() or None
        pat = (body.pat or "").strip() or None
        # First character not '-': the branch goes on git's command line.
        if branch is not None and not re.fullmatch(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}", branch):
            raise HTTPException(400, "tên branch không hợp lệ")
        if branch is not None and not url:
            raise HTTPException(400, "branch chỉ dùng khi clone từ URL")
        if pat is not None and not url:
            raise HTTPException(400, "PAT chỉ dùng khi clone từ URL")
        if url and not path:
            # GAP 1 — create by URL only: no path is needed; the repo is
            # cloned into a Kite-managed folder (see _clone_environment).
            report = await _clone_environment(ctx, name, url, branch, pat)
            audit(session, "env_add", name, True, {"path": report["path"], "cloned": True})
            return report
        if not path:
            raise HTTPException(400, "cần path của repo đã có hoặc URL để clone")
        await ctx.ops().repo_status(path)          # inside the allowed folders, a Git repo with a commit
        resolved = str(Path(path).expanduser().resolve())
        try:
            repo_id = ctx.store.add_repo(name, resolved, url)
        except IntegrityError:
            # Unique name (repos.name): a duplicate is a 409, never a 500.
            raise HTTPException(409, "tên môi trường đã tồn tại") from None
        audit(session, "env_add", name, True, {"path": path})
        return {"id": str(repo_id), "path": resolved, "cloned": False}

    @router.post("/api/environments/{env_id}/sync")
    async def sync_environment(env_id: str, request: Request):
        session = auth(request)
        env = _require_env(ctx, env_id)
        if env_id == "default":
            raise HTTPException(409, "môi trường Default không có repo để đồng bộ")
        if not env["url"]:
            return await ctx.ops().repo_status(env["path"])
        pat_path = _pat_path(ctx, env_id)
        path = Path(env["path"])
        try:
            # GAP 2 — a public repo without a PAT syncs with plain git: the
            # PAT file is only consulted when it actually exists. (The old
            # inline route always called pull_with_pat, which raised
            # "không đọc được file PAT" for a public repo with no PAT.)
            if pat_path.is_file():
                from ..github_env import GitHubEnvError, clone_with_pat, pull_with_pat

                if path.is_dir():
                    result = pull_with_pat(str(path), pat_path, sealer=ctx.sealer)
                else:
                    result = clone_with_pat(env["url"], str(path), pat_path, sealer=ctx.sealer)
                if asyncio.iscoroutine(result):
                    result = await result
            elif path.is_dir():
                result = await asyncio.to_thread(_plain_pull, str(path))
            else:
                await asyncio.to_thread(_plain_clone, env["url"], path)
                result = {"ok": True, "result": "cloned"}
        except HTTPException:
            raise
        except Exception as exc:
            # GitHubEnvError from the PAT path (a sealed PAT that cannot be
            # read, a non-fast-forward pull, a failed clone): a 400 with the
            # message, never the PAT itself.
            from ..github_env import GitHubEnvError

            if isinstance(exc, GitHubEnvError):
                raise HTTPException(400, str(exc)) from exc
            raise
        audit(session, "env_sync", env_id, True)
        return result if isinstance(result, dict) else {"ok": True, "result": str(result)}

    @router.delete("/api/environments/{env_id}")
    async def remove_environment(env_id: str, request: Request):
        session = auth(request)
        _require_env(ctx, env_id)  # 404 when unknown; the row is read by the store below
        if env_id == "default":
            raise HTTPException(409, "không xóa được môi trường Default")
        # GAP 3 — the delete itself lives in environments_store: guards
        # first, then the managed clone folder, then the row, then the PAT.
        # A local-path environment's folder is the owner's repo: never
        # deleted. A failed folder removal leaves the row intact (409, so
        # the delete can be retried) instead of pretending the disk is clean.
        with _scheduler_store(ctx) as sched:
            try:
                result = env_store.execute_environment_delete(ctx.store, int(env_id),
                                                              ctx.state_dir, sched)
            except env_store.EnvironmentDeleteBlocked as exc:
                raise HTTPException(409, "; ".join(exc.reasons)) from exc
            except LookupError:
                raise HTTPException(404, "không có môi trường này") from None
            except OSError as exc:
                raise HTTPException(409, f"không xóa được thư mục clone: {exc}") from exc
        audit(session, "env_remove", env_id)
        return {"ok": True, "clone_removed": result["removed_clone_dir"] is not None}

    @router.post("/api/environments/{env_id}/pat")
    async def set_env_pat(env_id: str, body: PatIn, request: Request):
        session = auth(request)
        env = _require_env(ctx, env_id)
        if env_id == "default" or not env["url"]:
            raise HTTPException(409, "chỉ repo GitHub mới dùng PAT")
        pat = (body.pat or "").strip()
        if not pat:
            raise HTTPException(400, "PAT trống")
        # Sealed at rest with the web key; never returned to the browser.
        wk.write_secret(_pat_path(ctx, env_id), pat, sealer=ctx.sealer)
        audit(session, "env_pat_set", env_id)
        return {"ok": True}

    @router.delete("/api/environments/{env_id}/pat")
    async def delete_env_pat(env_id: str, request: Request):
        session = auth(request)
        _require_env(ctx, env_id)
        pat_path = _pat_path(ctx, env_id)
        try:
            pat_path.unlink()
        except FileNotFoundError:
            raise HTTPException(404, "môi trường này chưa có PAT") from None
        audit(session, "env_pat_delete", env_id)
        return {"ok": True}

    @router.patch("/api/environments/{env_id}")
    async def update_environment(env_id: str, body: EnvPatchIn, request: Request):
        """F4: save the owner's description of a repo. Only the description is
        editable here — the technical id never changes (Gói 1 rule)."""
        session = auth(request)
        env = _require_env(ctx, env_id)
        if env_id == "default":
            raise HTTPException(409, "môi trường Default không có mô tả riêng")
        description = (body.description or "").strip()
        if not ctx.store.set_repo_description(int(env_id), description):
            raise HTTPException(404, "không có môi trường này")
        audit(session, "env_update", env_id)
        return await _env_card(ctx, {**env, "description": description})

    @router.get("/api/environments/{env_id}/context")
    async def environment_context(env_id: str, request: Request):
        """F4 (Điểm 9): the four parts of the Context tab in one call — the
        owner's description, the codemap, the repo's AGENTS.md, and the
        "what Kite sees" preview assembled from the same sources the task
        pipeline loads (approved experience document, or approved lessons).
        Every source is best-effort: a missing piece leaves that part empty
        instead of failing the whole tab."""
        auth(request)
        env = _require_env(ctx, env_id)
        repo_path = env.get("path") or None
        description = env.get("description") or None
        codemap = await asyncio.to_thread(env_context.codemap_status, ctx.state_dir, env_id,
                                          repo_path,
                                          building=codemap_job.is_building(ctx.state_dir, env_id))
        # "Số node" = symbols.total, read through the store (the same
        # graph.json codemap_status just read, so the two can never
        # disagree). None when there is no graph yet — never a guess.
        try:
            nodes = await asyncio.to_thread(env_store.codemap_node_count, ctx.state_dir, env_id)
        except ValueError:
            nodes = None
        if nodes is not None:
            codemap["symbols"]["total"] = nodes
        agents_md = await asyncio.to_thread(env_context.read_agents_md, repo_path)
        experience_text, lessons_text = "", ""
        if repo_path:
            from .. import experience_store, memory

            experience_text = await asyncio.to_thread(experience_store.experience_note,
                                                     ctx.state_dir, repo_path)
            lessons_text = await asyncio.to_thread(memory.lessons_note, ctx.state_dir, repo_path)
        try:
            knowledge_docs = await asyncio.to_thread(know.list_documents, ctx.state_dir,
                                                     "environment", env_id, None)
        except Exception:
            knowledge_docs = []
        recent_tasks: list[dict[str, Any]] = []
        try:
            with _scheduler_store(ctx) as store:
                rows = [t for t in store.list_tasks() if t.get("environment_id") == env_id]
            rows.sort(key=lambda t: t.get("created_at") or 0, reverse=True)
            for row in rows[:5]:
                goal = ""
                try:
                    goal = str(json.loads(row.get("payload_json") or "{}").get("goal") or "")
                except (ValueError, AttributeError):
                    goal = ""
                recent_tasks.append({"task_id": row.get("task_id"), "state": row.get("state"),
                                     "goal": goal})
        except Exception:
            recent_tasks = []
        preview = env_context.assemble_preview(
            env_name=env.get("name") or env_id, description=description,
            experience_text=experience_text, lessons_text=lessons_text, codemap=codemap,
            agents_md=agents_md,
            knowledge_docs=[{"doc_id": d.get("doc_id"),
                             "title": d.get("title") or d.get("filename") or d.get("doc_id")}
                            for d in knowledge_docs],
            recent_tasks=recent_tasks)
        return {"env_id": env_id, "description": description, "codemap": codemap,
                "agents_md": agents_md, "preview": preview}

    @router.post("/api/environments/{env_id}/codemap/rebuild")
    async def rebuild_environment_codemap(env_id: str, request: Request):
        """F4: start a codemap rebuild in the background (graphify can take
        minutes on a big repo, so it never runs inline in the request)."""
        session = auth(request)
        env = _require_env(ctx, env_id)
        try:
            result = codemap_job.request_rebuild(ctx.state_dir, env_id, env.get("path") or None)
        except ValueError as exc:
            text = str(exc)
            if "chưa cài graphify" in text:
                raise HTTPException(503, text) from exc
            raise HTTPException(409, text) from exc
        audit(session, "env_codemap_rebuild", env_id)
        return result

    return router
