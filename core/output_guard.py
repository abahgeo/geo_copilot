# SPDX-License-Identifier: GPL-2.0-or-later
"""
Deterministic Anti-Slop Output Filter, Natural Practitioner GIS Process Humanizer,
Dock-Width Table Compactor, `Effort`-Coupled Verbosity Contract, and Project-Grounded
Next-Action Validator (`core/output_guard.py`).

Implements:
1. Zero-Recap + Inline Methodological Rationale (`Pola B Ketat`)
2. Conditional, Project-Grounded Clickable Action Chips (`Opsi 1`, max 2 chips)
3. Deterministic Post-Filter + 4-Column Dock Table Cap + `Effort` (`Low`/`Medium`/`High`/`Max`) Coupling
4. Humanized Process Labels (`humanize_tool_call` & `scrub_process_label`) ensuring natural,
   non-stiff GIS practitioner phrasing across Indonesian (`bahasa-gis-it`), English, and other languages.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

_NEXT_ACTIONS_BLOCK_RE = re.compile(r"<next_actions>\s*(.*?)\s*</next_actions>", re.DOTALL | re.IGNORECASE)
_PARTIAL_NEXT_TAG_RE = re.compile(r"<next_act[^>]*$", re.DOTALL | re.IGNORECASE)

EFFORT_STEP_LIMITS: dict[str, int] = {
    "low": 6,
    "medium": 14,
    "high": 28,
    "max": 45,
}

EFFORT_TASK_BATCH_LIMITS: dict[str, int] = {
    "low": 2,
    "medium": 5,
    "high": 8,
    "max": 12,
}

_GIS_TASK_STAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("load_data", re.compile(r"\b(load|muat|import|buka|ambil|add_data)\b", re.IGNORECASE)),
    ("clean_topology", re.compile(r"\b(fix|clean|geoqc|qc|validasi\s+geometri|topologi|topology|sliver|spike|dangle|null\s+geometr)\b", re.IGNORECASE)),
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
    """Returns maximum substantive tool-execution steps allowed for a single turn under `effort`."""
    return EFFORT_STEP_LIMITS.get(str(effort or "medium").strip().lower(), 14)


def get_task_batch_limit(effort: str) -> int:
    """Returns recommended maximum distinct GIS tasks per turn under `effort`."""
    return EFFORT_TASK_BATCH_LIMITS.get(str(effort or "medium").strip().lower(), 5)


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
    (re.compile(r"\blapisan\s+tumpang\s+susun\b", re.IGNORECASE), "layer overlay"),
    (re.compile(r"\blapisan\s+vektor\b", re.IGNORECASE), "vector layer"),
    (re.compile(r"\blapisan\s+raster\b", re.IGNORECASE), "raster layer"),
    (re.compile(r"\blapisan\b", re.IGNORECASE), "layer"),
    (re.compile(r"(\b\d[\d.,]*\s+)fitur\b", re.IGNORECASE), r"\1feature"),
    (re.compile(r"\bfitur\s+(spasial|vektor|poligon|polygon|titik|point|garis|line|terpilih|valid|invalid|kosong|geometri)\b", re.IGNORECASE), r"feature \1"),
    (re.compile(r"\b(jumlah|memilih|menyeleksi|seleksi|daftar)\s+fitur\b", re.IGNORECASE), r"\1 feature"),
    (re.compile(r"\b(?:zona|area)\s+penyangga\b", re.IGNORECASE), "buffer"),
    (re.compile(r"\bpenyangga\s+(?:teks|label|halo)\b", re.IGNORECASE), "halo buffer"),
    (re.compile(r"\bpenyangga\s+spasial\b", re.IGNORECASE), "buffer"),
    (re.compile(r"\bkanvas\s+peta\b", re.IGNORECASE), "map canvas"),
    (re.compile(r"\bkanvas\s+qgis\b", re.IGNORECASE), "map canvas QGIS"),
    (re.compile(r"\bsegarkan\s+(?:kanvas|peta|tampilan)\b", re.IGNORECASE), "refresh map canvas"),
    (re.compile(r"\bmenyegarkan\b", re.IGNORECASE), "me-refresh"),
    (re.compile(r"\btata\s+letak\s+cetak\b", re.IGNORECASE), "Print Layout"),
    (re.compile(r"\btata\s+letak\s+peta\b", re.IGNORECASE), "layout peta"),
    (re.compile(r"\bbilah\s+skala\b", re.IGNORECASE), "scale bar"),
    (re.compile(r"\bkotak\s+pembatas\b", re.IGNORECASE), "bounding box"),
    (re.compile(r"\bjangkauan\s+(?:spasial|layer|peta|kanvas|map\s+canvas)\b", re.IGNORECASE), "extent"),
    (re.compile(r"\btabel\s+atribut\b", re.IGNORECASE), "attribute table"),
    (re.compile(r"\b(?:ruas|bidang)\s+(?:atribut|data)\b", re.IGNORECASE), "field"),
    (re.compile(r"\bberdasarkan\s+bidang\b", re.IGNORECASE), "berdasarkan field"),
    (re.compile(r"\bpeta\s+dasar\b", re.IGNORECASE), "basemap"),
    (re.compile(r"\bbasis\s+data\b", re.IGNORECASE), "database"),
    (re.compile(r"\bsambungan\s+(?:data|database|basis\s+data|postgis|postgres|qgis|wfs|wms|ows)\b", re.IGNORECASE), "koneksi data"),
    (re.compile(r"\bpada\s+sambungan\b", re.IGNORECASE), "pada koneksi"),
    (re.compile(r"\bkueri\b", re.IGNORECASE), "query"),
    (re.compile(r"\btembolok\b", re.IGNORECASE), "cache"),
    (re.compile(r"\btumpang\s+susun\b", re.IGNORECASE), "overlay"),
    (re.compile(r"\bpenggabungan\s+spasial\b", re.IGNORECASE), "spatial join"),
    (re.compile(r"\bpelabelan\b", re.IGNORECASE), "label"),
    (re.compile(r"\bmemotong\s+(?:layer|vector\s+layer)\b", re.IGNORECASE), "Clip layer"),
    (re.compile(r"\bmelarutkan\s+(?:poligon|polygon|feature|layer)\b", re.IGNORECASE), "Dissolve layer"),
    (re.compile(r"\bpelarutan\b", re.IGNORECASE), "dissolve"),
    (re.compile(r"\bmemproyeksikan\s+ulang\b", re.IGNORECASE), "Reproject"),
    (re.compile(r"\bdiproyeksikan\s+ulang\b", re.IGNORECASE), "di-reproject"),
    (re.compile(r"\bproyeksi\s+ulang\b", re.IGNORECASE), "reproject"),
    (re.compile(r"\bsistem\s+referensi\s+koordinat\b", re.IGNORECASE), "CRS"),
)

_ROBOTIC_STEP_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:mengeksekusi|menjalankan)\s+(?:kode|skrip|script)\s+(?:pyqgis|python)\s+(?:untuk|guna)\s+|"
    r"(?:mengeksekusi|menjalankan)\s+algoritma\s+(?:processing\s+)?(?:qgis\s+)?(?:untuk|guna)\s+|"
    r"(?:executing|running)\s+(?:pyqgis|python)\s+(?:code|script)\s+to\s+|"
    r"(?:executing|running)\s+(?:qgis\s+)?processing\s+algorithm\s+to\s+|"
    r"(?:ejecutando|exécutant|ausführen)[^:,-]{0,35}\s+(?:para|pour|um)\s+"
    r")",
    re.IGNORECASE,
)

_ID_PROMPT_WORDS_RE = re.compile(
    r"\b(yang|dan|di|ke|dari|untuk|dengan|pada|buat|buatkan|tampilkan|cek|periksa|hitung|"
    r"ubah|ganti|hapus|muat|simpan|peta|luas|batas|tolong|bagaimana|apa|kenapa|apakah|"
    r"sudah|belum|ini|itu|saya|anda|nya|kerjakan|lanjutkan|bandingkan|rapikan)\b",
    re.IGNORECASE,
)
_EN_PROMPT_WORDS_RE = re.compile(
    r"\b(the|and|with|from|into|please|show|create|calculate|compute|reproject|export|"
    r"check|inspect|between|which|what|how|where|current|loaded|layers)\b",
    re.IGNORECASE,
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
    r"audit|geoqc|qc|topologi|topology|sliver|spike|dangle|repair|invalid|select|filter|query|sql|postgis|muat|load|statistik"
    r")\b"
)


def detect_prompt_language(text: str, default: str = "id") -> str:
    """Detects whether the user's message is Indonesian (`id`), English (`en`), or another language (`other`)."""
    raw = str(text or "").strip()
    if not raw:
        return default
    id_hits = len(_ID_PROMPT_WORDS_RE.findall(raw))
    en_hits = len(_EN_PROMPT_WORDS_RE.findall(raw))
    if id_hits > en_hits and id_hits >= 1:
        return "id"
    if en_hits > id_hits and en_hits >= 1:
        return "en"
    if any(ord(ch) > 127 for ch in raw):
        return "other"
    return default


def scrub_process_label(label: str) -> str:
    """
    Cleans any LLM-supplied or comment-extracted process label so non-English phrases
    never read like robotic code logs or stiff literal GIS translations.
    """
    txt = " ".join(str(label or "").strip().strip("\"'`").split())
    if not txt:
        return ""
    txt = _DECORATIVE_EMOJI_RE.sub("", txt).strip()
    txt = _ROBOTIC_STEP_PREFIX_RE.sub("", txt).strip()
    for rx_tr, repl in _TRANSLATIONESE_FIXES:
        txt = rx_tr.sub(repl, txt)
    txt = txt.rstrip(".;:")
    if txt:
        txt = txt[0].upper() + txt[1:]
    if len(txt) > 92:
        txt = txt[:91].rstrip() + "…"
    return txt


def _short_name(val: Any, max_len: int = 34) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if ("/" in s or "\\" in s) and not s.lower().startswith(("http://", "https://", "postgresql://")):
        base = os.path.basename(s.rstrip("/\\"))
        if base:
            s = base
    if "|layername=" in s:
        s = s.split("|layername=", 1)[-1].split("|", 1)[0]
    return (s[: max_len - 1] + "…") if len(s) > max_len else s


def _humanize_processing_alg(alg_id: str, params: dict[str, Any], out_name: str, is_id: bool) -> str:
    aid = str(alg_id or "").strip().lower()
    short_alg = aid.split(":", 1)[-1] if ":" in aid else aid
    inp = _short_name(params.get("INPUT") or (params.get("LAYERS")[0] if isinstance(params.get("LAYERS"), list) and params.get("LAYERS") else ""))
    ovl = _short_name(params.get("OVERLAY") or params.get("CLIP") or params.get("JOIN") or params.get("INTERSECT") or params.get("MASK"))
    tcrs = _short_name(params.get("TARGET_CRS"), 18)

    if short_alg in ("clip", "cliprasterbymasklayer"):
        if inp and ovl:
            return f"Clip layer {inp} dengan batas {ovl}" if is_id else f"Clipping {inp} with {ovl}"
        return f"Clip layer {inp or out_name}".strip() if is_id else f"Clipping layer {inp or out_name}".strip()
    if "buffer" in short_alg:
        dist = params.get("DISTANCE")
        d_str = f" ({dist} m)" if isinstance(dist, (int, float)) else ""
        return f"Membuat buffer{d_str} pada layer {inp}".strip() if is_id else f"Buffering layer {inp}{d_str}".strip()
    if "dissolve" in short_alg:
        fld = params.get("FIELD")
        f_str = ", ".join(str(x) for x in fld[:3]) if isinstance(fld, list) and fld else str(fld or "")
        if f_str:
            return f"Dissolve layer {inp} berdasarkan field {f_str}" if is_id else f"Dissolving {inp} by {f_str}"
        return f"Dissolve poligon pada layer {inp}".strip() if is_id else f"Dissolving polygons on {inp}".strip()
    if short_alg in ("intersection", "union", "difference", "symmetricaldifference"):
        op_lbl = short_alg.replace("symmetricaldifference", "symmetrical difference")
        if inp and ovl:
            return f"Overlay {op_lbl} antara {inp} dan {ovl}" if is_id else f"Running {op_lbl} between {inp} and {ovl}"
        return f"Menjalankan overlay {op_lbl} pada {inp}".strip() if is_id else f"Running {op_lbl} on {inp}".strip()
    if short_alg in ("reprojectlayer", "warpreproject"):
        if inp and tcrs:
            return f"Reproject layer {inp} ke {tcrs}" if is_id else f"Reprojecting {inp} to {tcrs}"
        return f"Reproject layer {inp}".strip() if is_id else f"Reprojecting layer {inp}".strip()
    if "fixgeometries" in short_alg:
        return f"Memperbaiki geometri invalid pada layer {inp}".strip() if is_id else f"Repairing invalid geometries on {inp}".strip()
    if "joinattributesbylocation" in short_alg:
        if inp and ovl:
            return f"Spatial join atribut dari {ovl} ke {inp}" if is_id else f"Spatial-joining attributes from {ovl} to {inp}"
        return f"Menjalankan spatial join pada {inp}".strip() if is_id else f"Running spatial join on {inp}".strip()
    if "mergevectorlayers" in short_alg:
        lyrs = params.get("LAYERS")
        n_l = len(lyrs) if isinstance(lyrs, list) else 0
        cnt = f" {n_l}" if n_l else ""
        return f"Menggabungkan (Merge){cnt} vector layer" if is_id else f"Merging{cnt} vector layers"
    if "refactorfields" in short_alg or "renamefield" in short_alg:
        return f"Menstandarkan skema field pada layer {inp}".strip() if is_id else f"Harmonizing field schema on {inp}".strip()
    if "zonalstatistics" in short_alg:
        return f"Menghitung zonal statistics pada {inp}".strip() if is_id else f"Computing zonal statistics on {inp}".strip()
    if short_alg in ("slope", "hillshade", "aspect", "contour"):
        return f"Menganalisis permukaan {short_alg} dari raster {inp}".strip() if is_id else f"Computing terrain {short_alg} from {inp}".strip()

    clean_name = short_alg.replace("_", " ").strip() or alg_id
    if inp:
        return f"Menjalankan proses {clean_name} pada {inp}" if is_id else f"Running {clean_name} on {inp}"
    return f"Menjalankan proses geoprocessing {clean_name}" if is_id else f"Running {clean_name}"


def _humanize_pyqgis_code(code: str, is_id: bool) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "Menjalankan operasi PyQGIS di project" if is_id else "Running PyQGIS operation on project"

    # 1. Check if line 1 is a meaningful human comment (e.g. `# Standardisasi field Divisi 2`)
    first_line = raw.splitlines()[0].strip()
    if first_line.startswith("#"):
        comment = first_line.lstrip("#").strip()
        if 6 <= len(comment) <= 85 and not comment.lower().startswith(("spdx", "coding:", "type:", "noqa")):
            cleaned_c = scrub_process_label(comment)
            if cleaned_c:
                return cleaned_c

    # 2. Check embedded `processing.run("alg", ...)`
    m_alg = re.search(r"processing\.run\(\s*['\"]([^'\"]+)['\"]", raw)
    if m_alg:
        return _humanize_processing_alg(m_alg.group(1), {}, "", is_id)

    low = raw.lower()
    if "qgspallayersettings" in low or "setlabeling" in low or "labelsenabled" in low:
        return "Mengatur format label pada layer" if is_id else "Configuring layer labels"
    if "qgsgraduatedsymbolrenderer" in low or "qgscategorizedsymbolrenderer" in low or "setrenderer" in low:
        return "Mengatur symbology pada layer" if is_id else "Updating layer symbology"
    if "qgsprintlayout" in low or "qgslayoutexporter" in low or "layoutmanager" in low:
        return "Menyiapkan Print Layout peta" if is_id else "Configuring Print Layout"
    if "qgsrectangle" in low or "setextent" in low or "zoomtofullextent" in low or "mapcanvas" in low:
        return "Menyesuaikan tampilan extent di map canvas" if is_id else "Adjusting map canvas extent"
    if "insertchildnode" in low or "layertreeroot" in low or "customlayerorder" in low:
        if "removemaplayer" in low:
            return "Merapikan layer & urutan di Layer Panel" if is_id else "Cleaning up & ordering layers in Layer Panel"
        return "Mengatur susunan layer di Layer Panel" if is_id else "Organizing layers in Layer Panel"
    if "removemaplayer" in low or "removemaplayers" in low:
        return "Membersihkan layer sementara dari project" if is_id else "Removing temporary layers from project"
    if any(k in low for k in ("renameattributes", "addattributes", "deleteattributes", "changeattributevalues", "updatefields")):
        return "Menyesuaikan skema field & isi attribute table" if is_id else "Updating field schema & attribute table"
    if "qgsvectorfilewriter" in low or "writeasvectorformat" in low:
        return "Menyimpan layer hasil analisis ke file" if is_id else "Saving output layer to file"
    if "qgsdistancearea" in low or "measurearea" in low or "measurelength" in low:
        return "Menghitung luas & jarak geodesik layer" if is_id else "Computing geodesic area & distance metrics"
    if "qgscoordinatetransform" in low or "setcrs" in low:
        return "Menghitung transformasi CRS koordinat" if is_id else "Transforming layer CRS coordinates"
    if "maplayers" in low or "project.instance" in low or "qgsproject.instance" in low:
        return "Memeriksa daftar & properti layer project" if is_id else "Inspecting project layers & properties"
    return "Menjalankan operasi PyQGIS pada project" if is_id else "Running PyQGIS operation on project"


def humanize_tool_call(tool_name: str, args: dict[str, Any] | None = None, lang: str = "id") -> str:
    """
    Converts any technical tool call (`tool_name` + `args`) into a natural, non-stiff
    GIS practitioner sentence. Prioritizes an LLM-provided `step_label` (scrubbed of
    stiff literal translationese) and falls back to deterministic 47-tool mapping.
    """
    a = args if isinstance(args, dict) else {}
    tname = str(tool_name or "tool").strip()
    is_id = (lang or "id").lower() == "id"

    raw_step_lbl = str(a.get("step_label") or "").strip()
    if raw_step_lbl and raw_step_lbl.lower().replace(" ", "_") != tname.lower():
        cleaned = scrub_process_label(raw_step_lbl)
        if len(cleaned) >= 4:
            return cleaned

    lyr = _short_name(a.get("layer") or a.get("target_layer") or a.get("source_layer"))
    fld = _short_name(a.get("field") or a.get("field_or_expression"), 26)
    conn = _short_name(a.get("connection"), 28)
    fpath = _short_name(a.get("output_path") or a.get("file_path") or a.get("source_path") or a.get("folder_path") or a.get("path") or a.get("uri"))

    if tname == "execute_pyqgis_code":
        return _humanize_pyqgis_code(str(a.get("code") or ""), is_id)
    if tname == "run_processing":
        params = a.get("parameters") if isinstance(a.get("parameters"), dict) else {}
        return _humanize_processing_alg(str(a.get("algorithm") or ""), params, str(a.get("output_name") or ""), is_id)

    if tname == "get_project_context":
        return "Membaca konteks project QGIS aktif" if is_id else "Reading active QGIS project context"
    if tname == "list_layers":
        return "Memeriksa daftar layer di project" if is_id else "Listing layers in project"
    if tname == "get_layer_info":
        return (f"Memeriksa struktur field & CRS layer {lyr}" if lyr else "Memeriksa metadata layer") if is_id else (f"Inspecting schema & CRS of {lyr}" if lyr else "Inspecting layer metadata")
    if tname == "get_features":
        return (f"Membaca sampel attribute table layer {lyr}" if lyr else "Membaca sampel attribute table") if is_id else (f"Reading attribute rows from {lyr}" if lyr else "Reading attribute table rows")
    if tname == "get_field_statistics":
        if lyr and fld:
            return f"Menghitung statistik field {fld} pada {lyr}" if is_id else f"Computing statistics for {fld} on {lyr}"
        return f"Menghitung statistik field {fld or lyr}".strip() if is_id else f"Computing field statistics {fld or lyr}".strip()
    if tname == "evaluate_expression":
        return (f"Mengevaluasi expression pada layer {lyr}" if lyr else "Mengevaluasi QGIS expression") if is_id else (f"Evaluating expression on {lyr}" if lyr else "Evaluating QGIS expression")
    if tname == "select_features":
        if a.get("clear"):
            return (f"Membersihkan seleksi feature di {lyr}" if lyr else "Membersihkan seleksi feature") if is_id else (f"Clearing selection on {lyr}" if lyr else "Clearing feature selection")
        return (f"Memilih feature pada layer {lyr}" if lyr else "Memilih feature dengan filter") if is_id else (f"Selecting features on {lyr}" if lyr else "Selecting matching features")
    if tname == "zoom_to_layer":
        return (f"Mengarahkan map canvas ke extent {lyr}" if lyr else "Menyesuaikan zoom map canvas") if is_id else (f"Zooming map canvas to {lyr}" if lyr else "Zooming map canvas")
    if tname == "set_layer_visibility":
        vis = bool(a.get("visible", True))
        if is_id:
            return f"{'Menampilkan' if vis else 'Menyembunyikan'} layer {lyr}".strip()
        return f"{'Showing' if vis else 'Hiding'} layer {lyr}".strip()
    if tname == "manage_layer_tree":
        return "Merapikan susunan layer & grup di Layer Panel" if is_id else "Organizing layers & groups in Layer Panel"
    if tname == "manage_bookmarks_and_themes":
        return "Mengelola bookmark spasial & map theme" if is_id else "Managing spatial bookmarks & map themes"
    if tname == "add_data":
        nm = _short_name(a.get("name")) or fpath or "data"
        return f"Memuat layer {nm} ke project" if is_id else f"Loading layer {nm} into project"
    if tname == "add_basemap_xyz":
        bm = _short_name(a.get("name") or a.get("preset") or "XYZ")
        return f"Menambahkan basemap {bm}" if is_id else f"Adding {bm} basemap"
    if tname == "export_layer":
        return (f"Export layer {lyr} ke {fpath}" if (lyr and fpath) else f"Export layer {lyr or fpath}".strip()) if is_id else f"Exporting layer {lyr} to {fpath}".strip()
    if tname == "plan_spatial_workflow":
        return "Memvalidasi overlap extent, CRS & rencana workflow" if is_id else "Validating spatial overlap, CRS & workflow plan"
    if tname == "prepare_clean_layer":
        tcrs = _short_name(a.get("target_crs"), 16)
        crs_s = f" → {tcrs}" if (tcrs and tcrs.lower() != "auto") else ""
        return f"Merapikan geometri & CRS layer {lyr}{crs_s}".strip() if is_id else f"Cleaning geometry & reprojecting {lyr}{crs_s}".strip()
    if tname == "spatial_aggregate_smart":
        mode = str(a.get("mode") or "spatial_join").lower()
        jlyr = _short_name(a.get("join_layer"))
        if mode == "dissolve":
            return f"Dissolve & agregasi atribut pada layer {lyr}".strip() if is_id else f"Dissolving & aggregating {lyr}".strip()
        if lyr and jlyr:
            return f"Spatial join & agregasi {jlyr} ke {lyr}" if is_id else f"Spatial-joining {jlyr} into {lyr}"
        return f"Menjalankan spatial join pada {lyr}".strip() if is_id else f"Running smart spatial join on {lyr}".strip()
    if tname == "apply_cartographic_theme":
        sch = str(a.get("scheme") or "tematik")
        sch_lbl = "choropleth" if sch in ("auto", "jenks", "quantile", "equal_interval") else "kategori"
        if lyr and fld:
            return f"Menerapkan symbology {sch_lbl} field {fld} di {lyr}" if is_id else f"Applying {sch} symbology on {lyr} ({fld})"
        return f"Menerapkan symbology tematik pada {lyr}".strip() if is_id else f"Applying cartographic theme to {lyr}".strip()
    if tname == "export_ogc_geopackage_bundle":
        return (f"Export paket GeoPackage OGC ke {fpath}" if fpath else "Export paket GeoPackage OGC") if is_id else f"Exporting OGC GeoPackage bundle {fpath}".strip()
    if tname == "audit_cartography_and_quality":
        return "Mengaudit keterbacaan peta, label & validitas geometri" if is_id else "Auditing map legibility, z-order & geometry quality"
    if tname == "geoqc_audit_layer":
        pr_s = _short_name(a.get("preset"), 24)
        pr_tag = f" (preset {pr_s})" if (pr_s and pr_s.lower() != "auto") else ""
        if lyr:
            return f"Mengaudit kualitas geometri & topologi {lyr}{pr_tag}" if is_id else f"Running GeoQC audit on {lyr}{pr_tag}"
        return f"Mengaudit kualitas geometri & topologi layer{pr_tag}" if is_id else f"Running GeoQC layer audit{pr_tag}"
    if tname == "geoqc_repair_safely":
        rm = str(a.get("mode") or "safe").lower()
        if rm == "roads":
            return (f"Merapikan simpul & ujung jaringan jalan {lyr}" if lyr else "Merapikan konektivitas jaringan jalan") if is_id else f"Repairing road network connectivity on {lyr}".strip()
        return (f"Memperbaiki geometri & topologi {lyr} secara non-destruktif" if lyr else "Memperbaiki geometri layer secara aman") if is_id else f"Safely repairing geometry on {lyr}".strip()
    if tname == "geoqc_audit_folder":
        return (f"Memindai kualitas GeoQC & konsistensi CRS di folder {fpath}" if fpath else "Memindai kualitas GeoQC & konsistensi CRS folder") if is_id else f"Scanning folder GeoQC quality & CRS consistency {fpath}".strip()
    if tname == "set_layer_style":
        return f"Mengatur warna & gaya garis layer {lyr}".strip() if is_id else f"Styling layer {lyr}".strip()
    if tname == "set_layer_labels":
        if lyr and fld:
            return f"Mengatur label field {fld} pada layer {lyr}" if is_id else f"Configuring {fld} labels on {lyr}"
        return f"Mengatur label pada layer {lyr}".strip() if is_id else f"Configuring labels on {lyr}".strip()
    if tname == "render_map":
        lnm = _short_name(a.get("layout_name"))
        if lnm:
            return f"Me-render pratinjau Print Layout {lnm}" if is_id else f"Rendering Print Layout {lnm}"
        return "Me-render tampilan map canvas saat ini" if is_id else "Rendering current map canvas preview"
    if tname == "list_layouts":
        return "Memeriksa daftar Print Layout di project" if is_id else "Checking project Print Layouts"
    if tname == "create_print_layout":
        ttl = _short_name(a.get("title") or a.get("name") or "Peta")
        return f"Membuat Print Layout '{ttl}'" if is_id else f"Creating Print Layout '{ttl}'"
    if tname == "export_layout":
        lnm = _short_name(a.get("layout_name"))
        return f"Export Print Layout {lnm} ke {fpath}".strip() if is_id else f"Exporting Print Layout {lnm} to {fpath}".strip()
    if tname == "configure_3d_tiles":
        nm = _short_name(a.get("name") or "3D Tiles")
        return f"Menambahkan scene 3D Tiles {nm}" if is_id else f"Configuring 3D Tiles scene {nm}"
    if tname == "list_algorithms":
        q = _short_name(a.get("query"), 24)
        return (f"Mencari algoritma QGIS '{q}'" if q else "Mencari algoritma Processing QGIS") if is_id else (f"Searching QGIS algorithms for '{q}'" if q else "Searching QGIS Processing algorithms")
    if tname == "get_algorithm_help":
        alg = _short_name(a.get("algorithm"), 30)
        return f"Membaca parameter algoritma {alg}".strip() if is_id else f"Reading parameters for {alg}".strip()
    if tname == "workspace_list_folder":
        return (f"Melihat isi folder kerja {fpath}" if fpath else "Melihat daftar file di folder kerja") if is_id else f"Listing workspace folder {fpath}".strip()
    if tname == "workspace_read_file":
        return f"Membaca file {fpath}".strip() if is_id else f"Reading workspace file {fpath}".strip()
    if tname == "workspace_search_text":
        q = _short_name(a.get("query"), 26)
        return f"Mencari '{q}' di folder kerja" if is_id else f"Searching workspace files for '{q}'"
    if tname == "workspace_write_file":
        return f"Menyimpan file {fpath} di folder kerja".strip() if is_id else f"Writing workspace file {fpath}".strip()
    if tname == "workspace_manage_files":
        act = str(a.get("action") or "file").lower()
        return f"Mengelola file di folder kerja ({act})" if is_id else f"Managing workspace file ({act})"
    if tname == "workspace_load_to_canvas":
        return (f"Memuat layer dari {fpath} ke map canvas" if fpath else "Memuat layer folder kerja ke map canvas") if is_id else f"Loading {fpath} onto map canvas".strip()
    if tname == "workspace_export_to_folder":
        return (f"Export layer ke folder kerja ({fpath})" if fpath else "Export layer ke folder kerja") if is_id else f"Exporting layers to workspace ({fpath})".strip()
    if tname == "connection_list_sources":
        return "Memeriksa daftar koneksi data di QGIS Browser" if is_id else "Checking active QGIS Browser connections"
    if tname == "connection_inspect_catalog":
        return (f"Memeriksa daftar tabel & layer di koneksi {conn}" if conn else "Memeriksa katalog koneksi data") if is_id else f"Inspecting catalog on connection {conn}".strip()
    if tname == "connection_load_to_canvas":
        tbl = _short_name(a.get("output_name") or a.get("layer_or_table"))
        if tbl and conn:
            return f"Memuat layer {tbl} dari koneksi {conn}" if is_id else f"Loading {tbl} from {conn}"
        return f"Memuat layer dari koneksi {conn or tbl}".strip() if is_id else f"Loading layer from {conn or tbl}".strip()
    if tname == "connection_query_or_write":
        act = str(a.get("action") or "query").lower()
        if act in ("import_layer", "write_layer") or a.get("target_table"):
            tt = _short_name(a.get("target_table"))
            return f"Menyimpan layer ke tabel {tt} di {conn}".strip() if is_id else f"Importing layer to table {tt} on {conn}".strip()
        return (f"Menjalankan query SQL pada koneksi {conn}" if conn else "Menjalankan query SQL pada database") if is_id else f"Running SQL query on {conn or 'database'}"
    if tname == "fetch_osm_overpass":
        tv = _short_name(a.get("tag_value") or a.get("tag_key") or "OSM", 22)
        return f"Mengambil data OpenStreetMap ({tv})" if is_id else f"Fetching OpenStreetMap features ({tv})"
    if tname == "search_stac_catalog":
        col = _short_name(a.get("collection") or "STAC", 24)
        return f"Mencari citra satelit di katalog {col}" if is_id else f"Searching STAC satellite catalog ({col})"
    if tname == "geocode":
        q = _short_name(a.get("query"), 28)
        return f"Mencari koordinat lokasi '{q}'" if is_id else f"Geocoding '{q}'"
    if tname == "reverse_geocode":
        return "Mencari nama lokasi dari titik koordinat" if is_id else "Reverse-geocoding coordinates"

    pretty = tname.replace("_", " ").strip()
    return f"Menjalankan {pretty}" if is_id else f"Running {pretty}"


def summarize_tool_outcome(result: Any, lang: str = "id") -> str:
    """Builds a compact 2-4 word result suffix for completed process cards (e.g. `142 feature · EPSG:32748`)."""
    is_id = (lang or "id").lower() == "id"
    if not isinstance(result, dict):
        return ""
    if result.get("_error"):
        return "perlu koreksi" if is_id else "needs retry"

    badges: list[str] = []
    if isinstance(result.get("quality_score"), (int, float)) and result.get("verdict"):
        sc_v = result["quality_score"]
        verd = str(result["verdict"])
        n_iss = result.get("total_issues")
        badges.append(f"Skor {sc_v} ({verd})" if is_id else f"Score {sc_v} ({verd})")
        if isinstance(n_iss, int):
            badges.append(f"{n_iss} temuan" if is_id else f"{n_iss} issues")
        return " · ".join(badges[:2])
    if isinstance(result.get("repaired_features"), int) and isinstance(result.get("flagged_for_human_review"), int):
        rep_n = result["repaired_features"]
        rev_n = result["flagged_for_human_review"]
        badges.append(f"{rep_n} diperbaiki" if is_id else f"{rep_n} repaired")
        if rev_n > 0:
            badges.append(f"{rev_n} perlu review" if is_id else f"{rev_n} for review")
    for fk in ("output_features", "feature_count", "features", "row_count", "zones_total"):
        val = result.get(fk)
        if isinstance(val, int) and val >= 0:
            lbl = "baris" if (fk == "row_count" and is_id) else ("rows" if fk == "row_count" else "feature")
            badges.append(f"{val:,} {lbl}".replace(",", "." if is_id else ","))
            break
    if isinstance(result.get("added_layers"), list) and result["added_layers"]:
        first = result["added_layers"][0]
        if isinstance(first, dict) and isinstance(first.get("features"), int):
            badges.append(f"{first['features']:,} feature".replace(",", "." if is_id else ","))
    crs = result.get("crs")
    if isinstance(crs, str) and crs.startswith(("EPSG:", "OGC:")):
        badges.append(crs)
    if result.get("_auto_healed"):
        badges.append("CRS disesuaikan" if is_id else "Auto-healed")
    return " · ".join(badges[:2])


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
    elif eff == "max":
        depth_rule = (
            f"- **Active Effort = MAX (Full Pipeline Mode · Quota: max {step_max} steps / {batch_max} tasks)**: "
            "Execute multi-stage pipelines thoroughly, state exact quantitative metrics, statistical distribution/skewness, "
            "and CRS/datum/topology/MAUP trade-offs concisely without filler prose. Close with up to 2 grounded `<next_actions>`."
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
        "1. **Zero Tool-Log Recap & Zero Meta-Openers**: The UI already displays executed process cards. NEVER narrate your step chronology "
        "('First I checked...', 'Saya telah menjalankan tool...'), NEVER open with filler ('Tentu!', 'Berikut hasilnya:', 'Sure!'), "
        "NEVER close with sign-offs ('Semoga membantu!', 'Silakan tanya lagi'), NEVER use `---` rules, and NEVER use decorative emojis.\n"
        f"2. **Proportional Narrative & Task Quota by Effort**:\n{depth_rule}\n"
        "3. **Natural Practitioner Phrasing Across All Non-English Languages (`bahasa-gis-it` & `step_label`)**:\n"
        "   - Keep standard QGIS/GIS/IT terms in plain English WITHOUT italics: `layer` (`vector layer`, `raster layer`), `feature`, "
        "`field`, `attribute table`, `map canvas`, `extent`, `bounding box`, `CRS`, `reproject` (`di-reproject`), `buffer`, `clip` (`di-clip`), "
        "`intersect`, `dissolve`, `overlay`, `spatial join`, `symbology` (`graduated`, `categorized`, `choropleth`), `basemap`, `label`, `halo buffer`, "
        "`Print Layout`, `legend`, `scale bar`, `query`, `filter`, `expression`, `cache`, `refresh`, `render` (`di-render`), `export`, `file`, `Shapefile`, `GeoPackage`, `Processing Model`.\n"
        "   - NEVER use stiff literal translations: forbidden words are *lapisan*, *fitur* (for spatial objects), *bidang/ruas* (for fields), "
        "*penyangga*, *pelarutan*, *pemotongan*, *tumpang susun*, *penggabungan spasial*, *proyeksi ulang*, *jangkauan/kotak pembatas*, "
        "*kanvas peta*, *tata letak cetak*, *bilah skala*, *peta dasar*, *kueri*, *tembolok*, *segarkan*, *berkas*, or *berkas bentuk*.\n"
        "   - **Human `step_label` Rule**: When calling tools with `step_label` (especially `execute_pyqgis_code`, `run_processing`, `connection_query_or_write`), "
        "always write a natural 4–9 word human progress phrase in the user's active conversation language using real GIS practitioner idiom "
        "(e.g. `'Mengatur label & halo pada layer Divisi 2'`, `'Clip layer aresta_div2 dengan batas PKKPR_SSP'`) — NEVER stiff dictionary translations or raw code jargon.\n"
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
