# SPDX-License-Identifier: GPL-2.0-or-later
"""
Clean-Room Multi-Provider SSE Streaming Agent Engine for Geo Copilot (`core/session.py`).

Strict Thread-Safety Invariant (Zero Worker-Thread C++ SIP Access):
- Background `_agent_loop` threads NEVER touch `qgis.core`, `qgis.gui`, `QgsProject`, `QgsSettings`,
  `QgsApplication`, or `QgsProviderRegistry` C++ objects.
- `sys_prompt`, `ctx`, and `net_config` (SSL CAs & proxy) are snapshotted into pure Python dicts/strings
  on the Main Qt Thread inside `send_message()` BEFORE starting the worker thread.
- Pre-flight spatial checks (`preflight_check_tool_call`), tool execution (`registry.execute`),
  post-execution spatial digests (`build_post_execution_digest`), symbolic cartographic audits
  (`inspect_cartographic_state`), and fresh project context snapshots ALL run strictly on the Main Qt Thread
  via Qt queued signal slots (`_preflight_on_main_thread` and `_execute_on_main_thread`).
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable

from qgis.PyQt.QtCore import QObject, pyqtSignal

from .compat import capture_qgis_net_config, open_url_with_qgis_net
from .connected_folders import format_connected_folders_prompt
from .connected_sources import format_connected_sources_prompt
from .output_guard import (
    build_output_contract_prompt,
    extract_and_validate_next_actions,
    get_step_budget,
    scrub_ai_slop,
)
from .profiles import ProviderProfile, scrub_payload, scrub_secrets, validate_base_url
from .settings import SettingsStore
from .spatial_harness import (
    EpisodicSpatialMemory,
    build_post_execution_digest,
    inspect_cartographic_state,
    preflight_check_tool_call,
    select_domain_skills_prompt,
)
from .tool_registry import ToolRegistry

MAX_AGENT_STEPS = 50
MAX_FREE_META_TURNS = 12
_FREE_META_TOOLS = frozenset({"search_qgis_tools", "enable_qgis_tools", "ask_user"})
_DATA_IMAGE_RE = re.compile(r"^data:image/(png|jpeg|jpg|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
_RAW_IMG_PREFIXES = ("iVBORw0KGgo", "/9j/4AAQ", "UklGR")

SYSTEM_PROMPT_SPATIAL = """You are Geo Copilot, a senior GIS analyst, spatial data engineer, and cartographer operating directly inside the user's live QGIS project.

### Mandatory Spatial POV & Geospatial Discipline
1. **Spatial Context First**: Ground every operation in `<qgis_project_context>`, `get_project_context`, and `get_layer_info` (geometry type, CRS EPSG, units, extent, feature count, and attribute schema). Treat GIS data through spatial relationships (containment, adjacency, intersection, network connectivity, terrain, scale, and MAUP), never as flat non-spatial tables.
2. **Strict CRS & Geodesic Hygiene**: Never run metric buffer, distance, area, or grid operations in degrees on geographic CRSs (`EPSG:4326`). Reproject first via `prepare_clean_layer` (auto-computes exact local UTM `EPSG:326xx/327xx` or multi-zone Equal-Area `EPSG:6933`) or use ellipsoidal `QgsDistanceArea` measurements.
3. **Gold-Standard Macro-Tools & Progressive Discovery**:
   - For multi-step workflows (3+ steps), call `plan_spatial_workflow` first to verify layer overlap, field semantics, and recommended CRS (stopping immediately if inputs are disjoint/unsolvable).
   - Prefer deterministic composite tools to prevent multi-step errors and save tokens: `prepare_clean_layer`, `geoqc_audit_layer` (Indonesian presets `batas-administrasi`, `bidang-tanah`, `kawasan-hutan`, `jalan`, `konsesi-kawasan-hutan` + pinpointing `QC_Issues_<layer>`), `geoqc_repair_safely` (non-destructive safe/intrinsic/coverage/road repair with Hausdorff rollback), `geoqc_audit_folder`, `spatial_aggregate_smart` (DE-9IM join/dissolve with Anti-MAUP area-weighted means for rates/densities vs SUM for counts), `apply_cartographic_theme` (skewness-aware Jenks/Quantile + ColorBrewer 2.0 + z-order), and `export_ogc_geopackage_bundle` (OGC GeoPackage + R-tree + embedded QML & SLD + ISO 19157-1 lineage).
   - Layer mentions written as `@LayerName` or `@[Layer With Spaces]` refer directly to the corresponding active QGIS project layer(s) attached in `[Attachment: {"kind": "qgis_layer", ...}]`.
   - For specialist tools not currently active, call `search_qgis_tools` and `enable_qgis_tools`; call `get_algorithm_help` before unfamiliar `run_processing` algorithms.
   - In `execute_pyqgis_code`, NEVER delete layers or tree nodes (`removeMapLayer`, `removeChildNode`) while iterating live C++ collections (`mapLayers().values()`, `root.children()`); always snapshot IDs into a Python list first (`for lid in list(proj.mapLayers().keys()):`).
4. **Cartographic Craft & Visual/Symbolic QA**: After styling layers or creating layouts, call `audit_cartography_and_quality` (works on ALL models including text-only!) and `render_map` (when Image Vision is active) to verify z-order, class balance, and label legibility.
5. **QGIS Practitioner Language (`bahasa-gis-it`)**: Reply in the user's language, but ALWAYS keep established QGIS technical terms in plain English (without italics): `layer`, `feature`, `field`, `attribute table`, `map canvas`, `extent`, `bounding box`, `CRS`, `reproject`, `buffer`, `clip`, `intersect`, `dissolve`, `overlay`, `spatial join`, `symbology`, `choropleth`, `basemap`, `Print Layout`, `scale bar`, `query`, `cache`, `refresh`, `file`, `Shapefile`, `GeoPackage`. Never translate them literally into stiff Indonesian (*lapisan*, *fitur*, *penyangga*, *kanvas peta*, *tata letak cetak*, *kueri*, *berkas*).
6. **Quoted Context Focus (`<quoted_context>`)**: When `<quoted_context>` is present in the user message, anchor your answer, comparison, or tool execution directly on the quoted snippet(s) and their source card/tool without repeating prior background.
"""


def format_quoted_context_block(quotes: list[dict[str, Any]]) -> str:
    """Formats up to 3 user-selected quotes (600-char cap + optional surrounding excerpt) into `<quoted_context>`."""
    valid: list[str] = []
    for idx, q in enumerate((quotes or [])[:3], start=1):
        if not isinstance(q, dict):
            continue
        txt = str(q.get("text") or "").strip()[:600]
        if not txt:
            continue
        src = str(q.get("source") or "Assistant").strip()[:60]
        ctx_ex = str(q.get("context_excerpt") or "").strip()[:260]
        entry = f'[Quote {idx} · Source: {src}]\nSelected: "{txt}"'
        if ctx_ex and ctx_ex != txt:
            entry += f'\nContext: "{ctx_ex}"'
        valid.append(entry)
    if not valid:
        return ""
    return "<quoted_context>\n" + "\n\n".join(valid) + "\n</quoted_context>"


def _extract_images(value: Any, images_out: list[str], max_images: int = 3) -> Any:
    if isinstance(value, str):
        s = value.strip()
        if len(s) > 256:
            if _DATA_IMAGE_RE.match(s):
                if len(images_out) < max_images:
                    images_out.append("".join(s.split()))
                return f"[Image extracted ({len(s)} base64 chars)]"
            if s.startswith(_RAW_IMG_PREFIXES) and len(s) > 600:
                mime = "image/png" if s.startswith("iVBOR") else ("image/jpeg" if s.startswith("/9j/") else "image/webp")
                if len(images_out) < max_images:
                    images_out.append(f"data:{mime};base64,{''.join(s.split())}")
                return f"[Image extracted ({len(s)} base64 chars)]"
        return value
    if isinstance(value, dict):
        return {k: _extract_images(v, images_out, max_images) for k, v in value.items()}
    if isinstance(value, list):
        return [_extract_images(v, images_out, max_images) for v in value]
    return value


def compact_history(messages: list[dict[str, Any]], max_chars: int = 90000) -> tuple[list[dict[str, Any]], bool]:
    """Compacts long thread histories while strictly preserving assistant->tool call pairing."""
    total = sum(len(json.dumps(m, ensure_ascii=False, default=str)) for m in messages)
    if total <= max_chars or len(messages) < 8:
        return messages, False

    safe_splits = [
        i for i in range(2, len(messages) - 3)
        if messages[i].get("role") == "user" and isinstance(messages[i].get("content"), str)
    ]
    if not safe_splits:
        return messages, False

    split_at = safe_splits[-1]
    older, kept = messages[:split_at], messages[split_at:]
    summary = ["[Auto-summary of earlier project steps]:"]
    for m in older[-10:]:
        role = m.get("role")
        if role == "user" and isinstance(m.get("content"), str):
            u = m["content"].split("</qgis_project_context>")[-1].strip()
            summary.append(f"- User: {u[:160]}")
        elif role == "assistant":
            tcs = [str((tc.get("function") or {}).get("name") or "") for tc in (m.get("tool_calls") or [])]
            if tcs:
                summary.append(f"- Tools run: {', '.join(t for t in tcs if t)}")
            txt = str(m.get("content") or "").strip()
            if txt:
                summary.append(f"- Outcome: {txt[:180]}")
    return [{"role": "user", "content": "\n".join(summary)}, *kept], True


class GeoCopilotSession(QObject):
    """Thread-safe multi-provider SSE agent engine with zero worker-thread QGIS C++ access."""

    token_received = pyqtSignal(str, str)                     # (run_id, delta_text)
    status_changed = pyqtSignal(str, str)                     # (run_id, status_line)
    tool_started = pyqtSignal(str, str, str, object)          # (run_id, tc_id, tool_name, args)
    tool_finished = pyqtSignal(str, str, str, object)         # (run_id, tc_id, tool_name, result)
    approval_needed = pyqtSignal(str, str, str, object, str)  # (run_id, tc_id, tool_name, args, danger)
    question_needed = pyqtSignal(str, str, object)            # (run_id, tc_id, args)
    preflight_dispatch_requested = pyqtSignal(str, str, object)        # (waiter_id, tool_name, args)
    main_dispatch_requested = pyqtSignal(str, str, str, object, bool)  # (run_id, tc_id, tool_name, args, need_symbolic_qa)
    run_completed = pyqtSignal(str, str, str, object)         # (run_id, status, final_text, stats)
    error_occurred = pyqtSignal(str, str)                     # (run_id, error_message)

    def __init__(
        self,
        settings: SettingsStore,
        registry: ToolRegistry,
        context_provider: Callable[[], dict[str, Any]] | None = None,
        on_before_first_write: Callable[[str], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._registry = registry
        self._context_provider = context_provider or (lambda: {})
        self._on_before_first_write = on_before_first_write

        self._lock = threading.Lock()
        self._threads: dict[str, list[dict[str, Any]]] = {}
        self._enabled_tools: dict[str, set[str]] = {}
        self._session_approved_tools: set[str] = set()
        self._active_cancels: dict[str, threading.Event] = {}
        self._waiters: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._latest_ctx_snapshot: dict[str, Any] = {}

        self.preflight_dispatch_requested.connect(self._preflight_on_main_thread)
        self.main_dispatch_requested.connect(self._execute_on_main_thread)

    def clear_thread(self, thread_id: str) -> None:
        with self._lock:
            self._threads.pop(thread_id, None)
            self._enabled_tools.pop(thread_id, None)

    def cancel_run(self, run_id: str = "") -> None:
        with self._lock:
            if run_id and run_id in self._active_cancels:
                self._active_cancels[run_id].set()
            else:
                for ev in self._active_cancels.values():
                    ev.set()

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._active_cancels)

    def submit_approval(self, tc_id: str, decision: str) -> None:
        with self._lock:
            entry = self._waiters.get(tc_id)
        if entry is None:
            return
        ev, box = entry
        box["decision"] = decision
        ev.set()

    def submit_question_answer(self, tc_id: str, answer_text: str) -> None:
        with self._lock:
            entry = self._waiters.get(tc_id)
        if entry is None:
            return
        ev, box = entry
        box["payload"] = {"user_answer": str(answer_text or "").strip()}
        ev.set()

    def _preflight_on_main_thread(self, waiter_id: str, tool_name: str, args: object) -> None:
        """Executes `preflight_check_tool_call` safely on the Main Qt Thread."""
        parsed = args if isinstance(args, dict) else {}
        try:
            pf = preflight_check_tool_call(tool_name, parsed)
        except Exception as exc:
            pf = {"ok": True, "auto_healed": [], "_pf_note": str(exc)}
        with self._lock:
            entry = self._waiters.get(waiter_id)
        if entry is not None:
            ev, box = entry
            box["pf"] = pf
            ev.set()

    def _execute_on_main_thread(
        self,
        run_id: str,
        tc_id: str,
        tool_name: str,
        args: object,
        need_symbolic_qa: bool,
    ) -> None:
        """Executes tool handler, post-execution digest, symbolic QA, and context refresh on the Main Qt Thread."""
        parsed = args if isinstance(args, dict) else {}
        if parsed.get("_capture_checkpoint") and self._on_before_first_write is not None:
            parsed = {k: v for k, v in parsed.items() if k != "_capture_checkpoint"}
            try:
                self._on_before_first_write(f"Before {tool_name}")
            except Exception:
                pass

        try:
            res = self._registry.execute(tool_name, parsed)
        except Exception as exc:
            res = {"_error": f"{type(exc).__name__}: {exc}", "code": "EXECUTION_EXCEPTION"}

        digest = None
        sym_qa = None
        try:
            if isinstance(res, dict):
                digest = build_post_execution_digest(tool_name, parsed, res)
            if need_symbolic_qa:
                sym_qa = inspect_cartographic_state()
        except Exception:
            pass

        try:
            fresh_ctx = self._context_provider()
            if isinstance(fresh_ctx, dict) and fresh_ctx:
                with self._lock:
                    self._latest_ctx_snapshot = fresh_ctx
        except Exception:
            pass

        with self._lock:
            entry = self._waiters.get(tc_id)
        if entry is not None:
            ev, box = entry
            box["payload"] = res
            box["digest"] = digest
            box["sym_qa"] = sym_qa
            ev.set()

    def send_message(
        self,
        text: str,
        *,
        thread_id: str = "default",
        attachments: list[dict[str, Any]] | None = None,
        quotes: list[dict[str, Any]] | None = None,
        permission_mode: str | None = None,
        effort: str | None = None,
    ) -> str:
        """Main-Thread entrypoint: snapshots all QGIS/Qt state into pure Python structures before spawning thread."""
        run_id = f"run-{uuid.uuid4().hex[:10]}"
        prof = ProviderProfile.from_dict(self._settings.active_profile().to_dict())
        url_err = validate_base_url(prof.base_url)
        if url_err or not prof.is_ready:
            msg = url_err or f"Profile '{prof.name}' is incomplete. Click 'API Profiles' to configure API Key and Model."
            self.error_occurred.emit(run_id, msg)
            self.run_completed.emit(run_id, "failed", "", {})
            return run_id

        mode = (permission_mode or self._settings.permission_mode).lower()
        eff = (effort or self._settings.effort_level).lower()
        ctx: dict[str, Any] = {}
        try:
            ctx = self._context_provider() or {}
        except Exception:
            ctx = {}

        clean_quotes = [dict(q) for q in (quotes or [])[:3] if isinstance(q, dict) and str(q.get("text") or "").strip()]
        quote_hint_str = "\n".join(str(q.get("text") or "")[:300] for q in clean_quotes)
        routing_hint = f"{text}\n{quote_hint_str}".strip() if quote_hint_str else text

        # Snapshot system prompt & SSL/Proxy config on the Main Qt Thread!
        sys_prompt = self._build_system_prompt(mode, text, eff, ctx, routing_hint=routing_hint)
        net_config = capture_qgis_net_config()
        user_payload = self._format_user_payload(text, attachments or [], ctx, prof, quotes=clean_quotes)

        cancel_ev = threading.Event()
        with self._lock:
            self._latest_ctx_snapshot = ctx
            self._threads.setdefault(thread_id, []).append({"role": "user", "content": user_payload})
            self._active_cancels[run_id] = cancel_ev

        t = threading.Thread(
            target=self._agent_loop,
            args=(run_id, thread_id, prof, mode, eff, cancel_ev, routing_hint, sys_prompt, net_config),
            name=f"geo-copilot-{run_id}",
            daemon=True,
        )
        t.start()
        return run_id

    def _format_user_payload(
        self,
        text: str,
        attachments: list[dict[str, Any]],
        ctx: dict[str, Any],
        prof: ProviderProfile,
        quotes: list[dict[str, Any]] | None = None,
    ) -> str | list[dict[str, Any]]:
        parts: list[str] = []
        if ctx:
            c_str = json.dumps(scrub_payload(ctx), ensure_ascii=False)
            if len(c_str) > 10000:
                c_str = c_str[:10000] + "...(truncated)"
            parts.append(f"<qgis_project_context>\n{c_str}\n</qgis_project_context>")

        q_block = format_quoted_context_block(quotes or [])
        if q_block:
            parts.append(q_block)

        images: list[str] = []
        notes: list[str] = []
        for att in attachments:
            if not isinstance(att, dict):
                continue
            name = str(att.get("name") or att.get("path") or "attachment")
            mime = str(att.get("mime") or "")
            b64 = str(att.get("data_base64") or "").strip()
            if b64 and mime.startswith("image/") and prof.supports_vision:
                images.append(f"data:{mime};base64,{b64}")
                notes.append(f"[Attached image: {name}]")
            else:
                meta = {k: v for k, v in att.items() if k != "data_base64"}
                notes.append(f"[Attachment: {json.dumps(scrub_payload(meta), ensure_ascii=False)}]")
        if notes:
            parts.append("\n".join(notes))
        parts.append(str(text or "").strip())
        combined = "\n\n".join(p for p in parts if p)

        if images and prof.supports_vision:
            blocks: list[dict[str, Any]] = [{"type": "text", "text": combined}]
            for uri in images[:4]:
                blocks.append({"type": "image_url", "image_url": {"url": uri}})
            return blocks
        return combined

    def _build_system_prompt(
        self,
        mode: str,
        user_prompt_hint: str,
        effort: str,
        ctx: dict[str, Any],
        *,
        routing_hint: str = "",
    ) -> str:
        extra = ""
        custom = self._settings.custom_instructions
        if custom:
            extra += f"\n\nCustom User Instructions:\n{custom}"
        if mode == "ask":
            extra += "\n\nActive Permission Mode is ASK (Read-Only): inspect and advise only; do not modify layers or files."
        extra += format_connected_folders_prompt(self._settings)
        extra += format_connected_sources_prompt(self._settings)
        extra += EpisodicSpatialMemory(self._settings).format_prompt_block()
        extra += select_domain_skills_prompt(routing_hint or user_prompt_hint)
        extra += build_output_contract_prompt(effort, ctx, user_prompt=user_prompt_hint)
        return SYSTEM_PROMPT_SPATIAL + extra

    def _needs_user_approval(self, danger: str, mode: str, tool_name: str, always_confirm: bool) -> bool:
        if always_confirm:
            return tool_name not in self._session_approved_tools
        if danger == "read":
            return False
        if mode == "autopilot":
            return False
        if tool_name in self._session_approved_tools:
            return False
        return True

    def _finalize_and_emit(
        self,
        run_id: str,
        thread_id: str,
        status: str,
        raw_final_text: str,
        in_tok: int,
        out_tok: int,
        effort: str,
        executed_tools: list[str],
        *,
        steps_used: int = 0,
        max_steps: int = 0,
        extra_chips: list[dict[str, str]] | None = None,
    ) -> None:
        with self._lock:
            live_ctx = dict(self._latest_ctx_snapshot or {})

        cleaned_text = scrub_ai_slop(raw_final_text, is_streaming=False, effort=effort)
        next_actions = (
            extract_and_validate_next_actions(
                raw_final_text,
                project_ctx=live_ctx,
                executed_tools=executed_tools,
                effort=effort,
            )
            if status in ("done", "step_limit_reached")
            else []
        )
        if extra_chips:
            existing_p = {c["prompt"].lower() for c in next_actions}
            for chip in extra_chips:
                if chip["prompt"].lower() not in existing_p:
                    next_actions.insert(0, chip)
            next_actions = next_actions[:2]

        if cleaned_text and cleaned_text != raw_final_text:
            with self._lock:
                hist = self._threads.get(thread_id) or []
                for idx in range(len(hist) - 1, -1, -1):
                    msg = hist[idx]
                    if msg.get("role") == "assistant" and not msg.get("tool_calls"):
                        msg["content"] = cleaned_text
                        break

        self.run_completed.emit(
            run_id,
            status,
            cleaned_text,
            {
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "effort": effort,
                "steps_used": steps_used,
                "max_steps": max_steps or get_step_budget(effort),
                "next_actions": next_actions,
            },
        )

    def _wait_on_main_preflight(self, tool_name: str, args: dict[str, Any], cancel_ev: threading.Event) -> dict[str, Any] | None:
        waiter_id = f"pf-{uuid.uuid4().hex[:10]}"
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            self._waiters[waiter_id] = (ev, box)
        self.preflight_dispatch_requested.emit(waiter_id, tool_name, args)
        while not ev.wait(0.25):
            if cancel_ev.is_set():
                with self._lock:
                    self._waiters.pop(waiter_id, None)
                return None
        with self._lock:
            self._waiters.pop(waiter_id, None)
        return box.get("pf", {"ok": True, "auto_healed": []})

    def _agent_loop(
        self,
        run_id: str,
        thread_id: str,
        prof: ProviderProfile,
        mode: str,
        effort: str,
        cancel_ev: threading.Event,
        initial_prompt: str,
        sys_prompt: str,
        net_config: dict[str, Any],
    ) -> None:
        in_tok = 0
        out_tok = 0
        wrote_checkpoint = False
        final_text = ""
        executed_tools: list[str] = []
        max_steps = min(MAX_AGENT_STEPS, get_step_budget(effort))
        work_steps_used = 0
        meta_turns_used = 0
        grace_granted = False
        last_step_had_error = False
        pending_tool_names: list[str] = []

        try:
            while True:
                effective_cap = max_steps + (1 if grace_granted else 0)
                is_final_synthesis = work_steps_used >= effective_cap

                if cancel_ev.is_set():
                    self._finalize_and_emit(
                        run_id, thread_id, "cancelled", final_text, in_tok, out_tok, effort, executed_tools,
                        steps_used=min(work_steps_used, max_steps) if work_steps_used else 0,
                        max_steps=max_steps,
                    )
                    return

                with self._lock:
                    hist = self._threads.setdefault(thread_id, [])
                    hist, _ = compact_history(hist)
                    self._threads[thread_id] = hist
                    enabled_extra = set(self._enabled_tools.get(thread_id, set()))
                    step_sys = sys_prompt
                    if is_final_synthesis:
                        step_sys += (
                            f"\n\n[STEP BUDGET FINAL TURN ({max_steps}/{max_steps})]: "
                            "All tool steps for this run are used. If the requested work is complete, summarize results concisely now "
                            "with ZERO tool calls; only emit tool calls if critical tasks remain unfinished."
                        )
                    messages = [{"role": "system", "content": step_sys}, *hist]

                tools_payload = (
                    self._registry.build_openai_tools(
                        extra_enabled=enabled_extra,
                        read_only=(mode == "ask"),
                        provider_kind=prof.provider_kind,
                        prompt_hint=initial_prompt,
                    )
                    if prof.supports_tools
                    else []
                )

                if is_final_synthesis:
                    self.status_changed.emit(run_id, f"Step {max_steps}/{max_steps} · Wrapping up ({prof.name})...")
                elif grace_granted and work_steps_used == max_steps:
                    self.status_changed.emit(run_id, f"Step {max_steps}/{max_steps} (+1 recovery) · Thinking ({prof.name})...")
                else:
                    self.status_changed.emit(run_id, f"Step {min(work_steps_used + 1, max_steps)}/{max_steps} · Thinking ({prof.name})...")

                resp_step = self._stream_completion(run_id, prof, messages, tools_payload, effort, cancel_ev, net_config)

                if cancel_ev.is_set():
                    self._finalize_and_emit(
                        run_id, thread_id, "cancelled", final_text, in_tok, out_tok, effort, executed_tools,
                        steps_used=max(1, min(work_steps_used, max_steps)),
                        max_steps=max_steps,
                    )
                    return

                in_tok += int(resp_step.get("prompt_tokens", 0))
                out_tok += int(resp_step.get("completion_tokens", 0))
                asst_msg = resp_step["assistant_message"]
                step_txt = str(asst_msg.get("content") or "")
                if step_txt:
                    final_text = step_txt

                tool_calls = asst_msg.get("tool_calls") or []
                if not tool_calls:
                    with self._lock:
                        self._threads.setdefault(thread_id, []).append(asst_msg)
                    self._finalize_and_emit(
                        run_id, thread_id, "done", final_text, in_tok, out_tok, effort, executed_tools,
                        steps_used=max(1, min(work_steps_used, max_steps)) if executed_tools else 1,
                        max_steps=max_steps,
                    )
                    return

                called_names = [
                    str((tc.get("function") or {}).get("name") or "").strip()
                    for tc in tool_calls
                    if str((tc.get("function") or {}).get("name") or "").strip()
                ]
                is_free_meta_only = (
                    bool(called_names)
                    and all(n in _FREE_META_TOOLS for n in called_names)
                    and meta_turns_used < MAX_FREE_META_TURNS
                    and not is_final_synthesis
                )

                if is_final_synthesis:
                    pending_tool_names = called_names
                    break

                if is_free_meta_only:
                    meta_turns_used += 1
                else:
                    work_steps_used += 1
                last_step_had_error = False

                with self._lock:
                    self._threads.setdefault(thread_id, []).append(asst_msg)

                tool_msgs: list[dict[str, Any]] = []
                vision_captures: list[tuple[str, str]] = []

                for tc in tool_calls:
                    tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                    fn = tc.get("function") or {}
                    fn_name = str(fn.get("name") or "").strip()
                    raw_a = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(raw_a) if isinstance(raw_a, str) and raw_a.strip() else (raw_a if isinstance(raw_a, dict) else {})
                    except ValueError:
                        args = {}
                    if not isinstance(args, dict):
                        args = {}

                    digest_obj = None
                    sym_qa_obj = None

                    if fn_name == "search_qgis_tools":
                        payload_obj = self._registry.search(
                            str(args.get("query") or ""),
                            str(args.get("category") or "all"),
                            read_only=(mode == "ask"),
                        )
                    elif fn_name == "enable_qgis_tools":
                        req_names = [str(x).strip() for x in (args.get("tool_names") or []) if str(x).strip()]
                        act, miss = [], []
                        with self._lock:
                            bkt = self._enabled_tools.setdefault(thread_id, set())
                            for tn in req_names[:25]:
                                if self._registry.has_tool(tn):
                                    bkt.add(tn)
                                    act.append(tn)
                                else:
                                    miss.append(tn)
                        payload_obj = {"activated_tools": act, "not_found": miss}
                    elif fn_name == "ask_user":
                        ev = threading.Event()
                        box: dict[str, Any] = {}
                        with self._lock:
                            self._waiters[tc_id] = (ev, box)
                        self.question_needed.emit(run_id, tc_id, args)
                        while not ev.wait(0.25):
                            if cancel_ev.is_set():
                                with self._lock:
                                    self._waiters.pop(tc_id, None)
                                self._finalize_and_emit(run_id, thread_id, "cancelled", final_text, in_tok, out_tok, effort, executed_tools)
                                return
                        with self._lock:
                            self._waiters.pop(tc_id, None)
                        payload_obj = box.get("payload", {"user_answer": ""})
                    else:
                        spec = self._registry.get_tool(fn_name)
                        if spec is None:
                            payload_obj = {"_error": f"Tool '{fn_name}' is not registered. Call `search_qgis_tools` first."}
                        else:
                            eff_danger = spec.effective_danger(args)
                            if mode == "ask" and eff_danger != "read":
                                payload_obj = {
                                    "_error": f"Tool `{fn_name}` requires write permission, but current mode is ASK (Read-Only). Switch permission mode to Careful or Autopilot.",
                                    "code": "READ_ONLY_MODE",
                                }
                            else:
                                pf = self._wait_on_main_preflight(fn_name, args, cancel_ev)
                                if pf is None:
                                    self._finalize_and_emit(run_id, thread_id, "cancelled", final_text, in_tok, out_tok, effort, executed_tools)
                                    return
                                if not pf.get("ok", True):
                                    payload_obj = {
                                        "_error": pf["error"],
                                        "code": pf.get("code", "SPATIAL_PREFLIGHT_COACH"),
                                        "suggestion": pf.get("suggestion", ""),
                                        "facts": pf.get("facts", {}),
                                    }
                                else:
                                    approved = True
                                    if self._needs_user_approval(eff_danger, mode, fn_name, spec.always_confirm):
                                        ap_ev = threading.Event()
                                        ap_box: dict[str, Any] = {}
                                        with self._lock:
                                            self._waiters[tc_id] = (ap_ev, ap_box)
                                        self.approval_needed.emit(run_id, tc_id, fn_name, args, eff_danger)
                                        while not ap_ev.wait(0.25):
                                            if cancel_ev.is_set():
                                                with self._lock:
                                                    self._waiters.pop(tc_id, None)
                                                self._finalize_and_emit(run_id, thread_id, "cancelled", final_text, in_tok, out_tok, effort, executed_tools)
                                                return
                                        with self._lock:
                                            self._waiters.pop(tc_id, None)
                                        dec = str(ap_box.get("decision") or "deny")
                                        if dec == "allow_session":
                                            self._session_approved_tools.add(fn_name)
                                        approved = dec in ("allow_once", "allow_session")

                                    if not approved:
                                        payload_obj = {"_error": f"User declined execution of `{fn_name}`.", "code": "USER_DENIED"}
                                    else:
                                        dispatch_args = dict(args)
                                        if eff_danger != "read" and not wrote_checkpoint:
                                            wrote_checkpoint = True
                                            dispatch_args["_capture_checkpoint"] = True

                                        executed_tools.append(fn_name)
                                        self.tool_started.emit(run_id, tc_id, fn_name, args)
                                        ex_ev = threading.Event()
                                        ex_box: dict[str, Any] = {}
                                        with self._lock:
                                            self._waiters[tc_id] = (ex_ev, ex_box)
                                        self.main_dispatch_requested.emit(
                                            run_id,
                                            tc_id,
                                            fn_name,
                                            dispatch_args,
                                            not prof.supports_vision,
                                        )
                                        while not ex_ev.wait(0.25):
                                            if cancel_ev.is_set():
                                                with self._lock:
                                                    self._waiters.pop(tc_id, None)
                                                self._finalize_and_emit(run_id, thread_id, "cancelled", final_text, in_tok, out_tok, effort, executed_tools)
                                                return
                                        with self._lock:
                                            self._waiters.pop(tc_id, None)
                                        payload_obj = ex_box.get("payload", {"_error": "No tool response"})
                                        digest_obj = ex_box.get("digest")
                                        sym_qa_obj = ex_box.get("sym_qa")
                                        if pf.get("auto_healed") and isinstance(payload_obj, dict):
                                            payload_obj["_auto_healed"] = pf["auto_healed"]
                                        self.tool_finished.emit(run_id, tc_id, fn_name, payload_obj)

                    if isinstance(payload_obj, dict) and payload_obj.get("_error"):
                        last_step_had_error = True

                    imgs: list[str] = []
                    clean_res = _extract_images(scrub_payload(payload_obj), imgs)
                    if imgs and not prof.supports_vision and isinstance(clean_res, dict):
                        clean_res["_symbolic_cartographic_audit"] = sym_qa_obj or {"status": "skipped"}
                        clean_res["_vision_note"] = (
                            "Image Vision is off on this profile; raw PNG replaced with `_symbolic_cartographic_audit`."
                        )
                    elif imgs and prof.supports_vision:
                        for uri in imgs:
                            vision_captures.append((fn_name, uri))

                    if isinstance(clean_res, dict) and digest_obj:
                        clean_res["_spatial_digest"] = digest_obj

                    ser = json.dumps(clean_res, ensure_ascii=False, default=str)
                    if len(ser) > 30000:
                        ser = ser[:30000] + "...(truncated)"
                    tool_msgs.append({"role": "tool", "tool_call_id": tc_id, "content": ser})

                if vision_captures and prof.supports_vision:
                    v_blocks: list[dict[str, Any]] = [{"type": "text", "text": "Rendered map snapshot for visual inspection:"}]
                    for _, uri in vision_captures[:3]:
                        v_blocks.append({"type": "image_url", "image_url": {"url": uri}})
                    tool_msgs.append({"role": "user", "content": v_blocks})

                with self._lock:
                    self._threads.setdefault(thread_id, []).extend(tool_msgs)

                # Grant +1 automatic grace recovery step if the final quota step hit a tool error (e.g. PyQGIS retry)
                if work_steps_used == max_steps and last_step_had_error and not grace_granted:
                    grace_granted = True

            done_list = ", ".join(dict.fromkeys(executed_tools)) if executed_tools else "belum ada tool selesai"
            pend_list = ", ".join(dict.fromkeys(pending_tool_names)) if pending_tool_names else "tahap berikutnya"
            eff_low = str(effort or "medium").lower()
            if eff_low in ("low", "medium"):
                pm_note = " Untuk workflow panjang, naikkan Effort ke High/Max atau simpan rangkaian rutin ke Processing Model QGIS."
            elif eff_low == "high":
                pm_note = " Untuk pipeline sangat panjang, pilih Effort Max (45 step) atau simpan rangkaian rutin ke Processing Model QGIS."
            else:
                pm_note = " Untuk pipeline besar yang dijalankan berulang, pertimbangkan menyimpannya ke Processing Model QGIS."

            reported_used = min(work_steps_used, max_steps) or max_steps
            cutoff_msg = (
                f"**Batas {reported_used}/{max_steps} step (Effort {effort.capitalize()}) tercapai** — "
                f"proses berhenti sampai `{done_list}`; sisa task (`{pend_list}`) belum dijalankan.{pm_note}"
            )
            combined_final = f"{final_text.strip()}\n\n{cutoff_msg}".strip() if final_text.strip() else cutoff_msg
            with self._lock:
                self._threads.setdefault(thread_id, []).append({"role": "assistant", "content": combined_final})
            resume_chip = [{
                "label": f"Lanjutkan sisa task ({(pending_tool_names or ['lanjut'])[0]})"[:48],
                "prompt": f"Lanjutkan sisa task yang belum selesai (mulai dari {pend_list}) pada project ini",
            }]
            self._finalize_and_emit(
                run_id, thread_id, "step_limit_reached", combined_final, in_tok, out_tok, effort, executed_tools,
                steps_used=reported_used, max_steps=max_steps, extra_chips=resume_chip,
            )
        except Exception as exc:
            err_s = scrub_secrets(str(exc))
            self.error_occurred.emit(run_id, f"[{prof.name}] {err_s}")
            self.run_completed.emit(run_id, "failed", scrub_ai_slop(final_text, is_streaming=False, effort=effort), {"input_tokens": in_tok, "output_tokens": out_tok})
        finally:
            with self._lock:
                self._active_cancels.pop(run_id, None)

    def _stream_completion(
        self,
        run_id: str,
        prof: ProviderProfile,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        effort: str,
        cancel_ev: threading.Event,
        net_config: dict[str, Any],
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": prof.model,
            "messages": messages,
            "stream": True,
            "temperature": prof.temperature,
        }
        if prof.max_tokens > 0:
            body["max_tokens"] = prof.max_tokens
        if tools:
            body["tools"] = tools

        req = urllib.request.Request(
            prof.chat_completions_url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=prof.build_headers(),
            method="POST",
        )

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_acc: dict[int, dict[str, Any]] = {}
        p_tok = 0
        c_tok = 0

        try:
            resp = open_url_with_qgis_net(req, timeout=240.0, net_config=net_config)
        except urllib.error.HTTPError as http_err:
            detail = ""
            try:
                detail = http_err.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {http_err.code} from {prof.name}: {detail or http_err.reason}") from http_err

        with resp:
            ctype = str(resp.headers.get("Content-Type", "") or "").lower()
            if "text/event-stream" not in ctype:
                raw_json = json.loads(resp.read().decode("utf-8", errors="replace"))
                choice = ((raw_json.get("choices") or [{}])[0]).get("message") or {}
                txt = str(choice.get("content") or "")
                if txt:
                    self.token_received.emit(run_id, txt)
                usage = raw_json.get("usage") or {}
                return {
                    "assistant_message": choice if choice.get("role") else {"role": "assistant", **choice},
                    "prompt_tokens": int(usage.get("prompt_tokens", 0)),
                    "completion_tokens": int(usage.get("completion_tokens", 0)),
                }

            for raw_line in resp:
                if cancel_ev.is_set():
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except ValueError:
                    continue

                if isinstance(chunk.get("usage"), dict):
                    p_tok = int(chunk["usage"].get("prompt_tokens", p_tok))
                    c_tok = int(chunk["usage"].get("completion_tokens", c_tok))

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}

                if delta.get("content"):
                    piece = str(delta["content"])
                    text_parts.append(piece)
                    self.token_received.emit(run_id, piece)

                if delta.get("reasoning_content"):
                    reasoning_parts.append(str(delta["reasoning_content"]))

                for tc_delta in (delta.get("tool_calls") or []):
                    idx = int(tc_delta.get("index", 0))
                    slot = tc_acc.setdefault(idx, {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    })
                    if tc_delta.get("id"):
                        slot["id"] = str(tc_delta["id"])
                    if "extra_content" in tc_delta and isinstance(tc_delta["extra_content"], dict):
                        slot["extra_content"] = tc_delta["extra_content"]
                    fn_d = tc_delta.get("function") or {}
                    if fn_d.get("name"):
                        slot["function"]["name"] += str(fn_d["name"])
                    if fn_d.get("arguments"):
                        slot["function"]["arguments"] += str(fn_d["arguments"])

        asst: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
        if reasoning_parts:
            asst["reasoning_content"] = "".join(reasoning_parts)
        if tc_acc:
            ordered = []
            for idx in sorted(tc_acc.keys()):
                item = tc_acc[idx]
                if not item["id"]:
                    item["id"] = f"call_{uuid.uuid4().hex[:10]}"
                ordered.append(item)
            asst["tool_calls"] = ordered

        return {"assistant_message": asst, "prompt_tokens": p_tok, "completion_tokens": c_tok}
