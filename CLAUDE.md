# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## กฎการทำงาน (ต้องทำตามเสมอ)

- สื่อสารกับผู้ใช้เป็นภาษาไทยเท่านั้น ทั้งข้อความและเอกสาร
- การแก้โค้ดให้แตก branch จาก `dev` และเปิด PR เข้า `dev` ไม่ใช่ `main`
- ถ้างานที่ทำทำให้เนื้อหาใน `CLAUDE.md` ไม่ตรงกับโค้ด ให้อัปเดตไฟล์ใน PR เดียวกัน

## Overview

Multi-user Django app (chat, image generation, video generation, data analysis, RAG) where every AI call goes through **OpenRouter** using each user's own API key. UI text, code comments, docstrings and `README.md` are in Thai; keep new user-facing strings and comments in Thai. The README is the end-user manual (setup, every page, env vars, production), so update it when user-visible behaviour or settings change.

The project's goal is an AI video editor: generate clips from a prompt or upload existing ones, have AI edit them into a finished video, and learn from earlier videos. The learning part does not exist in the code yet (only its data, `EditPlan`), and OpenRouter is the only AI provider.

## Commands

Use the project virtualenv (`venv/` on Linux here; `run.bat` creates `.venv/` on Windows).

```bash
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser            # first time only
python manage.py runserver 0.0.0.0:8000     # also starts the video worker thread
python manage.py run_video_worker           # standalone worker; pair with VIDEO_WORKER_AUTOSTART=0

python manage.py test                                    # all tests
python manage.py test videogen.tests_autoedit            # one module
python manage.py test videogen.tests.ClipUploadTests     # one class (append .test_name for one test)
DB_ENGINE=sqlite python manage.py test                   # force SQLite when .env selects Postgres
```

Tests exist only in `videogen/` and run real ffmpeg (bundled through `imageio-ffmpeg`). There is no linter or build step; frontend files are served as is.

**Never run Prettier on `templates/**/*.html`**: it wraps Django tags across lines and breaks them (hence `.prettierignore`).

### Database

SQLite (WAL mode) by default. `DB_ENGINE=postgres` in `.env` switches to the Postgres container from `docker compose up -d`; code must work on both. The container is `ai-super-gen-db`; its default database is `ai_super_gen` and user `sgadmin`, so pass the database explicitly: `docker exec -it ai-super-gen-db psql -U sgadmin -d ai_super_gen`.

`config/settings.py` loads `.env` partway through the file, *after* `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `SITE_URL` and `PASSWORD_RESET_LINK_HOURS` are read. Those only respond to real environment variables, not `.env`.

## Architecture

### Shared pieces the feature apps depend on

- `chat/openrouter.py` is the base OpenRouter client: headers, Thai-friendly error messages, cached model list, `is_free_model`, `stream_chat`. `imagegen/client.py`, `videogen/client.py`, `rag/indexer.py` and `analyst/engine.py` import its `_headers` / `_error_message` despite the underscore, so changing those affects every app.
- `docparse/` (not a Django app) extracts text and tables from uploads for both `analyst` and `rag`. It is deliberately pure Python: no pandas or numpy.
- Frontend is vanilla JS with no bundler. Templates pass URLs, CSRF token and flags through a page global, then load the page script: `window.APP` (chat, settings), `window.IMG` (images), `window.VG` (videos), `window.PAGE` (analyst, RAG). `static/js/convo.js` (`window.Convo`: toast, `postJSON`, markdown, charts, SSE, sidebar) is shared by analyst and RAG only; `static/js/models.js` (`ModelPicker`) by chat, settings, analyst and RAG. Images and videos have their own pickers and helpers. Third-party libraries are vendored in `static/vendor/`.

### Users, permissions and keys

- Capabilities come from `ROLE_PERMISSIONS` in settings, exposed as properties on `accounts.User` (`can_use_paid_models`, `daily_message_limit`, `can_manage_users`). Endpoints that call a model must enforce this on the server; the picker UI is not the gate. `daily_message_limit` counts and limits AI Chat messages only.
- `user.profile` is a get-or-create for `UserSettings`; its `api_key` property encrypts and decrypts with a key derived from `SECRET_KEY`. Changing the secret (`secret_key.txt` or `DJANGO_SECRET_KEY`) makes all stored keys silently decrypt to `""`, and so does changing the `"ai-super-generator:"` prefix in `accounts/crypto.py`.
- Media has no public URL. Files are served by views that check ownership, and queries are always scoped to `request.user`.
- Files on disk are removed by `post_delete` signals in `models.py` of the apps that store files (`imagegen`, `videogen`, `analyst`, `rag`).

### Background work (no Celery or external queue)

**Video**: `videogen/worker.py` polls the DB and advances each active `VideoProject`: submit pending `Scene`s, poll the OpenRouter jobs, download, then `_finalize` (generate music, stitch with ffmpeg). All state lives in the DB, so a restart resumes work. Views never render; they change statuses and the worker picks the project up. `VideogenConfig.ready()` starts the thread only under `runserver`; any other server needs `run_video_worker` as a separate process.

- Uploaded clips are also `Scene` rows (`source="upload"`, already completed), so generated and uploaded clips share ordering and merging. Projects made only of uploads have `model == UPLOAD_MODEL` and need no API key.
- Every successful render adds a `RenderedVideo` row (`worker._record_render`: version, `ai_edit` or `merge`, its `EditPlan`, poster, duration). `project.final_file` points to the same file as the current row, so never delete that file when replacing it; row deletion removes the file through `post_delete`, and `history.api_render_delete` refuses the current one. `videogen/history.py` serves the history page; the project page reuses `_render_card.html` and `static/js/renders.js`.
- Regenerating a scene archives the old clip as a `SceneVersion`.
- Auto-edit ("ตัดต่อด้วย AI") lives in the project page (`templates/videogen/_autoedit.html`, `static/js/autoedit.js`, data from `views._autoedit_context` via `json_script`). `POST /videos/api/projects/<id>/edit-plan/` has an LLM draft a JSON plan, which `editplan.py` validates; it is saved as an `EditPlan` draft (not rendered) and returned with its `plan_id`. `POST .../edit-plan/apply/` validates the (possibly edited) plan, stores it in `project.config["edit_plan"]` (plus `edit_plan_id`), then the worker renders it with `media.render_plan`. Before validating, apply runs `editplan.fit_plan`, which adapts a user-edited plan to its new timeline (drops items past the end, trims overlaps and over-long transitions). If that changes anything the user should know about, it answers 409 `needs_confirm` with `changes` until the page sends `{"fit": true}`. `{"check": true}` is the same validation without saving (always 200); the page calls it while the user edits. `problems` and `changes` are lists of `editplan._issue` dicts (where, what is wrong, how to fix it, and which submitted row), shown by `showIssues` in `autoedit.js`. Validator errors are English for the LLM; `editplan.thai_problems` translates them for the page, so add a pattern there when adding a check a user can trigger.
- On-screen texts (`plan["texts"]`: hook, selling points, tag) are separate from subtitles: `editplan._validate_texts` checks them and `videogen/textfx.py` turns the preset styles, positions and animations into an ASS file burned by ffmpeg with the bundled Kanit font (`videogen/fonts/`). The LLM only picks preset names. When the user lists selling points, `editplan._check_points` requires each AI "point" text to cite one of them. libass does not break Thai lines, so `textfx` wraps at spaces and shrinks the font to fit. Burned subtitles use the same bundled font unless `VIDEO_SUBTITLE_FONT` is set; never leave the font to libass, whose default has no Thai glyphs on many Linux machines (empty boxes).
- Sound effects: a text's `sfx` plays when it appears, `plan["sfx"]["items"]` are free-standing; `editplan.sound_events` merges both for `media.render_plan`. Refs are a built-in name (`SFX_BUILTIN`, files in `static/sfx/`, synthesised with ffmpeg) or `user:<SoundEffect id>`. `validate_plan` checks only the ref's shape; `videogen/sfx.py` resolves refs per user, and the worker skips deleted sounds with a warning.
- Speech subtitles (`videogen/stt.py`): the page calls `api_transcribe` per clip (OpenRouter `/audio/transcriptions`, cached in `ClipTranscript` by model, language and file name), then `place_speech` maps the timed words onto the edited timeline in Python. The planner LLM sees the speech but its own subtitle items are discarded, so spoken words and timing never come from the LLM. `METHODS` maps the user-facing choice (accurate, economy) to a model; its keys must match the choices of `UserSettings.stt_method`.
- `EditPlan` is the plan history and the raw data for the future style learning: `ai_plan` (the LLM draft) next to `final_plan` (what the user applied), `edited`, `brief`, `selling_points`, `scene_ids`, and a status of draft, applied, replaced or cleared. Applying a draft fills that row; applying any other `plan_id` or a hand-written plan creates a new row. Only one row per project is `applied`; `close_applied_plans` closes it on replace, clear and merge-drop. The worker still reads only `project.config`. `{"clear": true}` goes back to a plain stitch. Both endpoints are Pro/Admin only (`can_use_paid_models`); `{"clear": true}` is open to everyone. The plan's `clip` indexes map to the scene ids in `edit_plan_scenes`, in that order, not to the current clip order. When the clips no longer match the plan (reordered, added or removed), `clips.api_merge` answers 409 `needs_confirm` until the page sends `{"edit_plan": "keep"}` (only if every planned scene still exists) or `"drop"`. If a planned scene is gone or durations no longer fit, `_render_final` falls back to a plain `media.stitch` and returns a warning that is shown in `project.error`.
- Video Generator AI helpers use `views._helper_model`, which gives Members only free models (same rule as `chat._pick_model`).

**RAG**: `rag/indexer.py` runs one daemon thread per document (extract, chunk, embed). Documents stuck in `processing` after a restart are resumed when the chat is next opened or polled (`resume_stuck`).

The RAG search index, model-list cache (`LocMemCache`) and set of active indexing jobs are all per-process memory.

### Analyst and RAG answers

- **Analyst** (`analyst/engine.py`): the LLM returns a JSON analysis plan, `docparse/tables.py` computes it over all the real rows, then the LLM writes the answer from those results. Keep calculation in Python; the model must not produce the numbers itself.
- **RAG** (`rag/search.py`): BM25 plus embedding similarity, merged by reciprocal rank fusion. Thai is tokenised as character bigrams because it has no spaces between words. Without usable embeddings it falls back to keyword search.
- Chat, analyst and RAG stream replies as Server-Sent Events from `StreamingHttpResponse`, using `{"type": ...}` events consumed by the page JS.
