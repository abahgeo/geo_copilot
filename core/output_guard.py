# SPDX-License-Identifier: GPL-2.0-or-later
"""
Deterministic Anti-Slop Output Filter, Dock-Width Table Compactor, `Effort`-Coupled
Verbosity Contract, and Project-Grounded Next-Action Validator (`core/output_guard.py`).

Implements the locked 3-part Anti-Slop specification:
1. Zero-Recap + Inline Methodological Rationale (`Pola B Ketat`)
2. Conditional, Project-Grounded Clickable Action Chips (`Opsi 1`, max 2 chips)
3. Deterministic Post-Filter + 4-Column Dock Table Cap + `Effort` (`Low`/`Medium`/`High`) Coupling (`Paket 1`)
"""

from __future__ import annotations

import json
import re
from typing import Any

_NEXT_ACTIONS_BLOCK_RE = re.compile(r"<next_actions>\s*(.*?)\s*</next_actions>", re.DOTALL | re.IGNORECASE)
_PARTIAL_NEXT_TAG_RE = re.compile(r"<next_act[^>]*$", re.DOTALL | re.IGNORECASE)

EFFORT_STEP_LIMITS: dict[str, int] = {
    "low": 4,
    "medium": 10,
    "high": 18,
}

EFFORT_TASK_BATCH_LIMITS: dict[str, int] = {
    "low": 2,
    "medium": 4,
    "high": 6,
}

_GIS_TASK_STAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("load_data", re.compile(r"\b(load|muat|import|buka|ambil|add_data)\b", re.IGNORECASE)),
    ("clean_topology", re.compile(r"\b(fix|clean|validasi\s+geometri|topologi|topology|null\s+geometr)\b", re.IGNORECASE)),
    ("reproject_crs", re.compile(r"\b(reproject|proyeksi|utm|epsg:\d+|crs)\b", re.IGNORECASE)),
    ("buffer", re.compile(r"\b(buffer|multi[-_\s]?ring)\b", re.IGNORECASE)),
    ("overlay_clip", re.compile(r"\b(clip|intersect|intersection|difference|overlay|potong|irisan)\b", re.IGNORECASE)),
    ("dissolve", re.compile(r"\b(dissolve|gabung\s+poligon)\b", re.IGNORECASE)),
    ("spatial_join", re.compile(r"\b(spatial\s+join|join\s+by\s+location|agregasi|aggregate)\b", re.IGNORECASE)),
    ("sql_filter", re.compile(r"\b(query|sql|postgis|select\s+|filter|ekspresi|expression|statistik)\b", re.IGNORECASE)),
    ("symbology", re.compile(r"\b(choropleth|symbology|simbologi|jenks|quantile|categorized|colorbrewer|style|warna)\b", re.IGNORECASE)),
    ("labeling", re.compile(r"\b(label|halo)\b", re.IGNORECASE)),
    ("print_layout", re.compile(r"\b(print\s+layout|layout\s+peta|buat\s+layout|scale\s+bar|pdf)\b", re.IGNORECASE)),
    ("export_bundle", re.compile(r"\b(export|ekspor|simpan\s+ke|geopackage|\.gpkg|\.shp|shapefile)\b", re.IGNORECASE)),
)


def get_step_budget(effort: str) -> int:
    """Returns maximum agent loop steps allowed for a single turn under `effort`."""
    return EFFORT_STEP_LIMITS.get(str(effort or "medium").strip().lower(), 10)


def get_task_batch_limit(effort: str) -> int:
    """Returns recommended maximum distinct GIS tasks per turn under `effort`."""
    return EFFORT_TASK_BATCH_LIMITS.get(str(effort or "medium").strip().lower(), 4)


def estimate_prompt_task_load(user_text: str, effort: str = "medium") -> dict[str, Any]:
    """Estimates how many distinct GIS tasks a single user prompt asks for vs the active Effort budget."""
    txt = str(user_text or "").strip()
    eff = str(effort or "medium").strip().lower()
    batch_max = get_task_batch_limit(eff)
    step_max = get_step_budget(eff)
    if not txt:
        return {
            "estimated_tasks": 0,
            "max_tasks_recommended": batch_max,
            "max_steps": step_max,
            "over_budget": False,
            "suggest_processing_model": False,
            "detected_stages": [],
        }

    numbered_items = len(re.findall(r"(?m)^\s*(?:\d+[.)]|[-*•])\s+\S+", txt))
    matched_stages = [name for name, rx in _GIS_TASK_STAGE_PATTERNS if rx.search(txt)]
    seq_connectors = len(re.findall(r"\b(lalu|kemudian|setelah\s+itu|selanjutnya|terakhir|then|after\s+that|finally)\b", txt, flags=re.IGNORECASE))
    semicolons = txt.count(";")

    est = max(numbered_items, len(matched_stages))
    if seq_connectors >= 2 and len(matched_stages) >= 2:
        est = max(est, min(len(matched_stages) + 1, seq_connectors + 1))
    if semicolons >= 2 and len(matched_stages) >= 2:
        est = max(est, min(12, semicolons + 1))

    return {
        "estimated_tasks": est,
        "max_tasks_recommended": batch_max,
        "max_steps": step_max,
        "over_budget": est > batch_max,
        "suggest_processing_model": est >= 6,
        "detected_stages": matched_stages,
    }

# Conversational RLHF filler openers (Indonesian & English)
_LEADING_SLOP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^\s*(?:tentu(?:\s+saja)?|baik(?:lah)?|siap|oke|beres|dengan\s+senang\s+hati|"
        r"sure(?:\s+thing)?|certainly|absolutely|great(?:\s+question)?|of\s+course|alright)"
        r"[\s,!.:;-]+",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*(?:berikut(?:\s+adalah|\s+ini)?|ini\s+adalah|mari\s+kita\s+(?:lihat|bahas|analisis)|"
        r"saya\s+(?:telah|sudah)\s+(?:menjalankan|menyelesaikan|memeriksa|mengecek)\s+[^.\n]{0,80}[.:]\s*|"
        r"here\s+(?:is|are)\s+(?:the|a|your)\s+[^:\n]{0,60}:\s*|"
        r"i\s+have\s+(?:completed|executed|checked|analyzed)\s+[^.\n]{0,80}[.:]\s*)",
        re.IGNORECASE,
    ),
)

# Conversational RLHF sign-offs
_TRAILING_SLOP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:\n+|\s+)(?:semoga\s+(?:membantu|bermanfaat)[^.\n]*[.!]?|"
        r"silakan\s+(?:beri\s+tahu|tanyakan|hubungi)\s+jika[^.\n]*[.!]?|"
        r"jangan\s+ragu\s+untuk\s+bertanya[^.\n]*[.!]?|"
        r"apakah\s+ada\s+hal\s+lain\s+yang\s+bisa\s+saya\s+bantu\??|"
        r"i\s+hope\s+this\s+helps[^.\n]*[.!]?|"
        r"let\s+me\s+know\s+if\s+you\s+(?:need|have|want)[^.\n]*[.!]?|"
        r"feel\s+free\s+to\s+ask[^.\n]*[.!]?)\s*$",
        re.IGNORECASE,
    ),
)

# Rigid container headings that scream AI template
_SLOP_HEADER_LINE_RE = re.compile(
    r"(?im)^\s*#{1,4}\s*(?:ringkasan(?:\s+hasil)?|kesimpulan|penutup|intinya|"
    r"summary|conclusion|bottom\s+line|key\s+takeaways|verdict|"
    r"rekomendasi\s+tindak\s+lanjut|tindak\s+lanjut|next\s+steps?)\s*:?\s*$"
)
_HORIZONTAL_RULE_RE = re.compile(r"(?m)^\s*(?:---+|___+|\*\*\*+)\s*$")

# Decorative emojis in narrative prose (keeps clean technical symbols)
_DECORATIVE_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u2728\u2B50\U0001F680\U0001F4CA\U0001F4CC\U0001F4A1\U0001F389"
    "]+",
    flags=re.UNICODE,
)

# Awkward literal Indonesian GIS/IT translationese -> natural QGIS practitioner terms (`bahasa-gis-it`)
_TRANSLATIONESE_FIXES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bberkas\s+bentuk\b", re.IGNORECASE), "Shapefile"),
    (re.compile(r"\bberkas\b", re.IGNORECASE), "file"),
    (re.compile(r"\blapisan\s+vektor\b", re.IGNORECASE), "vector layer"),
    (re.compile(r"\blapisan\s+raster\b", re.IGNORECASE), "raster layer"),
    (re.compile(r"\blapisan\b", re.IGNORECASE), "layer"),
    (re.compile(r"(\b\d[\d.,]*\s+)fitur\b", re.IGNORECASE), r"\1feature"),
    (re.compile(r"\bfitur\s+(spasial|vektor|poligon|polygon|titik|point|garis|line|terpilih|valid|invalid|kosong|geometri)\b", re.IGNORECASE), r"feature \1"),
    (re.compile(r"\bjumlah\s+fitur\b", re.IGNORECASE), "jumlah feature"),
    (re.compile(r"\b(?:zona|area)\s+penyangga\b", re.IGNORECASE), "buffer"),
    (re.compile(r"\bpenyangga\s+spasial\b", re.IGNORECASE), "buffer"),
    (re.compile(r"\bkanvas\s+peta\b", re.IGNORECASE), "map canvas"),
    (re.compile(r"\bkanvas\s+qgis\b", re.IGNORECASE), "map canvas QGIS"),
    (re.compile(r"\bsegarkan\s+(?:kanvas|peta|tampilan)\b", re.IGNORECASE), "refresh map canvas"),
    (re.compile(r"\bmenyegarkan\b", re.IGNORECASE), "me-refresh"),
    (re.compile(r"\btata\s+letak\s+cetak\b", re.IGNORECASE), "Print Layout"),
    (re.compile(r"\btata\s+letak\s+peta\b", re.IGNORECASE), "layout peta"),
    (re.compile(r"\bbilah\s+skala\b", re.IGNORECASE), "scale bar"),
    (re.compile(r"\bkotak\s+pembatas\b", re.IGNORECASE), "bounding box"),
    (re.compile(r"\bjangkauan\s+(?:spasial|layer|peta)\b", re.IGNORECASE), "extent"),
    (re.compile(r"\btabel\s+atribut\b", re.IGNORECASE), "attribute table"),
    (re.compile(r"\b(?:ruas|bidang)\s+atribut\b", re.IGNORECASE), "field"),
    (re.compile(r"\bpeta\s+dasar\b", re.IGNORECASE), "basemap"),
    (re.compile(r"\bkueri\b", re.IGNORECASE), "query"),
    (re.compile(r"\btembolok\b", re.IGNORECASE), "cache"),
    (re.compile(r"\btumpang\s+susun\b", re.IGNORECASE), "overlay"),
    (re.compile(r"\bpenggabungan\s+spasial\b", re.IGNORECASE), "spatial join"),
    (re.compile(r"\bdiproyeksikan\s+ulang\b", re.IGNORECASE), "di-reproject"),
    (re.compile(r"\bproyeksi\s+ulang\b", re.IGNORECASE), "reproject"),
    (re.compile(r"\bsistem\s+referensi\s+koordinat\b", re.IGNORECASE), "CRS"),
)

# Trivial UI/view-only tools that must NOT emit next-action recommendation chips
_TRIVIAL_VIEW_TOOLS = frozenset({
    "zoom_to_layer",
    "set_layer_visibility",
    "manage_bookmarks_and_themes",
})

# Generic textbook AI-slop recommendation phrases to reject automatically
_GENERIC_SLOP_CHIP_RE = re.compile(
    r"(?i)\b("
    r"validasi\s+(?:data\s+)?(?:di\s+)?lapangan|survei\s+lapangan|ground\s*truth|"
    r"analisis\s+(?:spasial\s+)?(?:lebih\s+lanjut|lanjutan)|further\s+analysis|"
    r"eksplorasi\s+lebih\s+(?:lanjut|dalam)|explore\s+further|"
    r"konsultasi(?:kan)?\s+dengan|diskusikan\s+dengan\s+pemangku|"
    r"tanyakan\s+hal\s+lain|ajukan\s+pertanyaan"
    r")\b"
)

_CONCRETE_QGIS_ACTION_RE = re.compile(
    r"(?i)\b("
    r"reproject|proyeksi|epsg|utm|buffer|clip|intersect|dissolve|agregasi|aggregate|"
    r"choropleth|jenks|quantile|categorized|simbologi|symbology|style|warna|colorbrewer|"
    r"label|halo|layout|cetak|pdf|png|geopackage|gpkg|export|ekspor|qml|sld|"
    r"audit|topologi|topology|invalid|select|filter|query|sql|postgis|muat|load|statistik"
    r")\b"
)


def build_output_contract_prompt(
    effort: str,
    project_ctx: dict[str, Any] | None = None,
    user_prompt: str = "",
) -> str:
    """Builds the strict Anti-Slop, `Effort`-coupled, Task-Budget, and `bahasa-gis-it` output contract."""
    eff = str(effort or "medium").strip().lower()
    step_max = get_step_budget(eff)
    batch_max = get_task_batch_limit(eff)
    load_info = estimate_prompt_task_load(user_prompt, eff)

    if eff == "low":
        depth_rule = (
            f"- **Active Effort = LOW (Telegraphic Mode · Quota: max {step_max} steps / {batch_max} tasks)**: "
            "Maximum 1–2 crisp sentences stating ONLY the concrete outcome metrics "
            "(layer name, feature count, area/statistic, CRS). Emit `<next_actions>[]</next_actions>` unless tasks remain queued or a spatial error blocks work."
        )
    elif eff == "high":
        depth_rule = (
            f"- **Active Effort = HIGH (Deep Analytical Mode · Quota: max {step_max} steps / {batch_max} tasks)**: "
            "State exact quantitative metrics, statistical distribution/skewness, "
            "and CRS/datum/topology/MAUP trade-offs concisely without filler prose. Close with up to 2 grounded `<next_actions>`."
        )
    else:
        depth_rule = (
            f"- **Active Effort = MEDIUM (Balanced Analyst Mode · Quota: max {step_max} steps / {batch_max} tasks)**:\n"
            "  * For mechanical UI actions (zoom, visibility, single color tweak, simple lookup): 1 crisp status sentence, ZERO `<next_actions>`.\n"
            "  * For geoprocessing, SQL/OGC queries, spatial joins, or symbology: state key result metrics (feature count, area/stats, CRS) "
            "with **1 inline methodological clause** (e.g. `EPSG:32748 — UTM 48S`, `Jenks 5 kelas — skewness 2,3`) + any real data anomaly found, "
            "followed by 1–2 project-grounded `<next_actions>`."
        )

    layer_names = [
        str(l.get("name") or "")
        for l in ((project_ctx or {}).get("layers") or [])[:15]
        if isinstance(l, dict) and l.get("name")
    ]
    grounding_hint = f" Active project layers for grounding: {layer_names}." if layer_names else ""

    budget_guard = ""
    if load_info["over_budget"]:
        est_n = load_info["estimated_tasks"]
        pm_hint = (
            " Also add 1 short clause suggesting saving recurring 6+ task pipelines as a QGIS `Processing Model`."
            if load_info["suggest_processing_model"]
            else ""
        )
        budget_guard = (
            f"\n\n<task_budget_guard>\n"
            f"OVERLOADED PROMPT DETECTED (~{est_n} GIS tasks requested; Effort '{eff.upper()}' single-run budget is {batch_max} tasks / {step_max} steps).\n"
            f"- Call `plan_spatial_workflow` first if 3+ layers/steps are involved.\n"
            f"- State a concise 1-line notice up front: 'Workflow ini memuat ~{est_n} task (batas optimal Effort {eff.capitalize()}: {batch_max} task / {step_max} step sekali jalan). Batch 1 dijalankan dulu.'\n"
            f"- Execute ONLY Batch 1 (the first {batch_max} tasks) cleanly to completion in this turn—do NOT rush all {est_n} tasks into step exhaustion.\n"
            f"- Put the remaining tasks into `<next_actions>` (`Lanjutkan Batch 2: ...`) so the user can continue in 1 click.{pm_hint}\n"
            f"</task_budget_guard>"
        )

    return (
        "\n\n### Mandatory Anti-Slop & Natural QGIS Language Contract (`bahasa-gis-it`)\n"
        "1. **Zero Tool-Log Recap & Zero Meta-Openers**: The UI already displays executed tool cards. NEVER narrate your step chronology "
        "('First I checked...', 'Saya telah menjalankan tool...'), NEVER open with filler ('Tentu!', 'Berikut hasilnya:', 'Sure!'), "
        "NEVER close with sign-offs ('Semoga membantu!', 'Silakan tanya lagi'), NEVER use `---` rules, and NEVER use decorative emojis.\n"
        f"2. **Proportional Narrative & Task Quota by Effort**:\n{depth_rule}\n"
        "3. **Natural QGIS Practitioner Indonesian (Zero Stiff Translationese & No Excess Italics)**:\n"
        "   - Keep standard QGIS/GIS/IT terms in plain English WITHOUT italics: `layer` (`vector layer`, `raster layer`), `feature`, "
        "`field`, `attribute table`, `map canvas`, `extent`, `bounding box`, `CRS`, `reproject` (`di-reproject`), `buffer`, `clip` (`di-clip`), "
        "`intersect`, `dissolve`, `overlay`, `spatial join`, `symbology` (`graduated`, `categorized`, `choropleth`), `basemap`, `label`, `halo buffer`, "
        "`Print Layout`, `legend`, `scale bar`, `query`, `filter`, `expression`, `cache`, `refresh`, `render` (`di-render`), `export`, `file`, `Shapefile`, `GeoPackage`, `Processing Model`.\n"
        "   - NEVER use stiff literal translations: forbidden words are *lapisan*, *fitur* (for spatial objects), *bidang/ruas* (for fields), "
        "*penyangga*, *pelarutan*, *pemotongan*, *tumpang susun*, *penggabungan spasial*, *proyeksi ulang*, *jangkauan/kotak pembatas*, "
        "*kanvas peta*, *tata letak cetak*, *bilah skala*, *peta dasar*, *kueri*, *tembolok*, *segarkan*, *berkas*, or *berkas bentuk*.\n"
        "   - Keep general Indonesian verbs/connectors natural and concise (e.g. 'Layer `persil_clean` selesai di-reproject ke EPSG:32748 (1.420 feature, total 318,4 ha).').\n"
        "4. **Dock-Friendly Tables**: Keep Markdown tables to **at most 4 columns** so they fit the QGIS right dock cleanly.\n"
        "5. **Conditional Clickable Next Actions (`<next_actions>`)**: ONLY when a logical QGIS follow-up or deferred task batch exists on real project data "
        "(e.g. deferred Batch 2 tasks, unstyled output layer, detected invalid geometry/geographic CRS, graduated symbology, or GeoPackage/PDF export), "
        "append a single `<next_actions>` JSON array at the VERY END of your message (max 2 items; omit completely on trivial commands). "
        "Write labels and prompts in crisp practitioner QGIS terms naming an exact layer, field, or connection:"
        f"{grounding_hint}\n"
        '`<next_actions>[{"label": "Choropleth Jenks luas_ha", "prompt": "Buat choropleth Jenks ColorBrewer di layer persil_clean pakai field luas_ha"}]</next_actions>`'
        + budget_guard
    )


def _compact_wide_markdown_tables(text: str, max_cols: int = 4) -> str:
    """Caps Markdown tables to `max_cols` columns so narrow QGIS dock panels (~380px) never break layout."""
    out_lines: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("|") and s.endswith("|") and s.count("|") > (max_cols + 1):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) > max_cols:
                is_sep = all(set(c) <= {"-", ":", " "} for c in cells)
                kept = cells[: max_cols - 1]
                if is_sep:
                    kept.append("---")
                else:
                    rest = " · ".join(c for c in cells[max_cols - 1 :] if c)
                    kept.append(rest[:64] + ("…" if len(rest) > 64 else ""))
                out_lines.append("| " + " | ".join(kept) + " |")
                continue
        out_lines.append(line)
    return "\n".join(out_lines)


def _downscale_short_headings(text: str) -> str:
    """Replaces oversized `#`/`##` headings with clean bold labels when total prose is brief (< 90 words)."""
    words = text.split()
    if len(words) >= 90:
        return text
    return re.sub(r"(?m)^\s*#{1,3}\s+([^\n]+)$", r"**\1**", text)


def scrub_ai_slop(raw_text: str, *, is_streaming: bool = False, effort: str = "medium") -> str:
    """
    Deterministically strips AI filler openers, sign-offs, decorative emojis, `<next_actions>` blocks,
    horizontal rules, and oversized dock tables from assistant prose.
    """
    txt = str(raw_text or "")
    if not txt:
        return ""

    # 1. Remove complete or in-flight `<next_actions>` blocks so raw tags never flash in chat
    txt = _NEXT_ACTIONS_BLOCK_RE.sub("", txt)
    if is_streaming:
        idx_open = txt.lower().find("<next_actions")
        if idx_open != -1:
            txt = txt[:idx_open]
        txt = _PARTIAL_NEXT_TAG_RE.sub("", txt)

    # 2. Strip decorative emojis & awkward translationese
    txt = _DECORATIVE_EMOJI_RE.sub("", txt)
    for rx_tr, repl in _TRANSLATIONESE_FIXES:
        txt = rx_tr.sub(repl, txt)

    # 3. Strip horizontal rules & rigid container headers
    txt = _HORIZONTAL_RULE_RE.sub("", txt)
    txt = _SLOP_HEADER_LINE_RE.sub("", txt)

    # 4. Strip leading conversational filler (avoid stripping while < 24 chars during streaming)
    if not is_streaming or len(txt) >= 28:
        for _ in range(2):
            before = txt
            for rx_lead in _LEADING_SLOP_PATTERNS:
                txt = rx_lead.sub("", txt, count=1)
            if txt == before:
                break

    # 5. Strip trailing sign-offs on finalized message
    if not is_streaming:
        for rx_tail in _TRAILING_SLOP_PATTERNS:
            txt = rx_tail.sub("", txt)
        txt = _compact_wide_markdown_tables(txt, max_cols=4)
        txt = _downscale_short_headings(txt)

    # Normalize excessive blank lines
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip() if not is_streaming else txt.lstrip()


def extract_and_validate_next_actions(
    raw_text: str,
    project_ctx: dict[str, Any] | None = None,
    executed_tools: list[str] | None = None,
    effort: str = "medium",
) -> list[dict[str, str]]:
    """
    Extracts `<next_actions>` JSON items and validates that every chip is:
    - Not shown on trivial view-only turns (`zoom_to_layer`, `set_layer_visibility`)
    - Not generic textbook slop (`validasi lapangan`, `analisis lebih lanjut`)
    - Grounded in a concrete QGIS action and/or live project entity (max 2 chips)
    """
    tools_run = [t for t in (executed_tools or []) if t]
    if tools_run and all(t in _TRIVIAL_VIEW_TOOLS for t in tools_run):
        return []

    matches = _NEXT_ACTIONS_BLOCK_RE.findall(str(raw_text or ""))
    if not matches:
        return []

    raw_json = matches[-1].strip()
    # Strip optional markdown code fences inside tag
    raw_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_json, flags=re.IGNORECASE).strip()
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return []

    if not isinstance(parsed, list):
        return []

    known_entities: set[str] = set()
    for lyr in ((project_ctx or {}).get("layers") or []):
        if isinstance(lyr, dict):
            lname = str(lyr.get("name") or "").strip().lower()
            if len(lname) >= 2:
                known_entities.add(lname)
            for fld in (lyr.get("fields") or []):
                fn = str(fld or "").strip().lower()
                if len(fn) >= 2:
                    known_entities.add(fn)

    valid_chips: list[dict[str, str]] = []
    seen_prompts: set[str] = set()
    max_chips = 1 if str(effort or "").lower() == "low" else 2

    for item in parsed:
        if isinstance(item, str):
            prompt = item.strip()
            label = (prompt[:44] + "…") if len(prompt) > 44 else prompt
        elif isinstance(item, dict):
            prompt = str(item.get("prompt") or item.get("command") or item.get("label") or "").strip()
            label = str(item.get("label") or item.get("title") or prompt).strip()
            if len(label) > 48:
                label = label[:47] + "…"
        else:
            continue

        if not prompt or len(prompt) < 8:
            continue
        p_low = prompt.lower()
        if p_low in seen_prompts:
            continue
        if _GENERIC_SLOP_CHIP_RE.search(prompt) or _GENERIC_SLOP_CHIP_RE.search(label):
            continue

        has_entity = any(ent in p_low for ent in known_entities) if known_entities else False
        has_qgis_op = bool(_CONCRETE_QGIS_ACTION_RE.search(prompt))
        if not (has_entity or has_qgis_op):
            continue

        seen_prompts.add(p_low)
        valid_chips.append({"label": label, "prompt": prompt})
        if len(valid_chips) >= max_chips:
            break

    return valid_chips
