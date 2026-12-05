import csv
import math
import os
import re
from collections import Counter
from django.conf import settings
from ai.models import CAPAAnalysisDraft

REGISTER_CSV_PATH = os.path.join(
    settings.BASE_DIR, "ai", "data", "nonconformity_capa_register.csv"
)

SIMILARITY_THRESHOLD = 0.22
STOPWORDS = {
    "the", "and", "for", "was", "were", "with", "from", "that", "this",
    "into", "not", "are", "have", "has", "had", "but", "ka", "ki", "ke",
    "tha", "thi", "hain", "hai", "ko", "se", "par", "mein", "gaya", "hui",
}
_VECTOR_INDEX_CACHE = None


def _tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [t for t in tokens if len(t) > 2 and t not in STOPWORDS]


def _parse_pipe_list(raw_text: str) -> list[str]:
    if not raw_text:
        return []
    return [item.strip() for item in raw_text.split("|") if item.strip()]


def _user_can_view_confidential(user) -> bool:
    """S1-27: Checks whether the requesting user is authorized to view restricted/confidential NC cases."""
    if not user or not user.is_authenticated:
        return False
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    role_name = ""
    if hasattr(user, "role") and user.role:
        role_name = getattr(user.role, "name", str(user.role)).lower()
    allowed_keywords = ("quality", "admin", "manager", "reviewer", "auditor")
    return any(kw in role_name for kw in allowed_keywords)


def build_historical_nc_index(force_rebuild: bool = False):
    """
    S1-25: Prepares L2-normalized TF-IDF vector embeddings and indexes historical
    nonconformity cases from the register CSV and approved CAPA drafts.
    """
    global _VECTOR_INDEX_CACHE
    if _VECTOR_INDEX_CACHE is not None and not force_rebuild:
        return _VECTOR_INDEX_CACHE

    records = []

    # 1. Index authorized historical register CSV records
    if os.path.exists(REGISTER_CSV_PATH):
        with open(REGISTER_CSV_PATH, mode="r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                combined_text = (
                    f"{row.get('description', '')} "
                    f"{row.get('lab_section', '')} "
                    f"{row.get('clause_title', '')} "
                    f"{row.get('root_cause_category', '')}"
                )
                tokens = _tokenize(combined_text)
                is_conf = str(row.get("is_confidential", "false")).strip().lower() in ("true", "1", "yes")
                records.append({
                    "nc_id": row.get("nc_id", ""),
                    "source_type": "historical_register",
                    "data_raised": row.get("data_raised", ""),
                    "lab_section": row.get("lab_section", ""),
                    "source": row.get("source", ""),
                    "description": row.get("description", ""),
                    "scenario_code": row.get("scenario_code", ""),
                    "iso17025_clause": row.get("iso17025_clause", ""),
                    "clause_title": row.get("clause_title", ""),
                    "severity": row.get("severity", "Major"),
                    "root_cause_category": row.get("root_cause_category", "Method"),
                    "five_whys": _parse_pipe_list(row.get("five_whys", "")),
                    "corrective_action": row.get("corrective_action", ""),
                    "preventive_action": row.get("preventive_action", ""),
                    "is_confidential": is_conf,
                    "tf": Counter(tokens),
                })

    # 2. Index approved CAPAAnalysisDraft records from database
    approved_drafts = CAPAAnalysisDraft.objects.filter(approval_status="approved")
    for draft in approved_drafts:
        combined_text = (
            f"{draft.incident_description} {draft.lab_section} "
            f"{draft.clause_title} {draft.final_category or draft.predicted_category}"
        )
        tokens = _tokenize(combined_text)
        plan = (draft.fishbone_suggestions or {}).get("capa_action_plan", {})
        records.append({
            "nc_id": f"CAPA-{str(draft.id)[:8].upper()}",
            "source_type": "approved_capa_draft",
            "data_raised": draft.created_at.strftime("%Y-%m-%d"),
            "lab_section": draft.lab_section,
            "source": "Internal CAPA Workflow",
            "description": draft.incident_description,
            "scenario_code": draft.predicted_scenario_code,
            "iso17025_clause": draft.iso17025_clause,
            "clause_title": draft.clause_title,
            "severity": draft.final_severity or draft.predicted_severity,
            "root_cause_category": draft.final_category or draft.predicted_category,
            "five_whys": [step.get("cause", "") for step in (draft.five_whys_chain or []) if step.get("cause")],
            "corrective_action": plan.get("corrective_action", ""),
            "preventive_action": plan.get("preventive_action", ""),
            "is_confidential": False,
            "tf": Counter(tokens),
        })

    doc_count = len(records) or 1
    df = Counter()
    for rec in records:
        for term in rec["tf"].keys():
            df[term] += 1

    idf = {
        term: math.log((doc_count + 1) / (freq + 1)) + 1.0
        for term, freq in df.items()
    }

    for rec in records:
        vec = {t: count * idf.get(t, 1.0) for t, count in rec["tf"].items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        rec["vec"] = {t: v / norm for t, v in vec.items()}

    _VECTOR_INDEX_CACHE = (records, idf)
    return _VECTOR_INDEX_CACHE


def retrieve_similar_nonconformities(
    query_description: str,
    user=None,
    lab_section: str = "",
    top_k: int = 5,
    min_similarity: float = SIMILARITY_THRESHOLD,
) -> dict:
    """
    S1-26 & S1-27: Retrieves top-k similar past nonconformity cases with full source records,
    enforcing permission filtering and structured no-match handling.
    """
    records, idf = build_historical_nc_index()
    can_access_confidential = _user_can_view_confidential(user)

    query_tokens = _tokenize(f"{query_description} {lab_section}")
    q_tf = Counter(query_tokens)
    raw_q_vec = {t: count * idf.get(t, 1.0) for t, count in q_tf.items()}
    q_norm = math.sqrt(sum(v * v for v in raw_q_vec.values())) or 1.0
    q_vec = {t: v / q_norm for t, v in raw_q_vec.items()}

    scored_matches = []
    restricted_filtered_count = 0

    for rec in records:
        matched_tokens = [t for t in q_vec if t in rec["vec"]]
        if len(matched_tokens) < 2:
            continue

        sim = sum(q_vec[t] * rec["vec"].get(t, 0.0) for t in q_vec)
        if sim < min_similarity:
            continue

        # S1-27: Permission check for confidential/restricted records
        if rec.get("is_confidential") and not can_access_confidential:
            restricted_filtered_count += 1
            continue

        scored_matches.append((sim, rec))

    scored_matches.sort(key=lambda item: item[0], reverse=True)
    top_results = scored_matches[:top_k]

    # S1-27: Explicit No-Match Handling
    if not top_results:
        return {
            "match_found": False,
            "total_matches": 0,
            "restricted_filtered_count": restricted_filtered_count,
            "message": (
                "No relevant historical nonconformity cases found matching this incident description."
                if restricted_filtered_count == 0
                else "No accessible historical cases matched your query (restricted cases excluded due to permissions)."
            ),
            "similar_cases": [],
        }

    formatted_cases = []
    for sim, rec in top_results:
        formatted_cases.append({
            "nc_id": rec["nc_id"],
            "source_type": rec["source_type"],
            "similarity_score": round(sim, 4),
            "similarity_percentage": round(sim * 100, 1),
            "data_raised": rec["data_raised"],
            "lab_section": rec["lab_section"],
            "source": rec["source"],
            "description": rec["description"],
            "scenario_code": rec["scenario_code"],
            "iso17025_clause": rec["iso17025_clause"],
            "clause_title": rec["clause_title"],
            "severity": rec["severity"],
            "root_cause_category": rec["root_cause_category"],
            "five_whys": rec["five_whys"],
            "corrective_action": rec["corrective_action"],
            "preventive_action": rec["preventive_action"],
        })

    return {
        "match_found": True,
        "total_matches": len(formatted_cases),
        "restricted_filtered_count": restricted_filtered_count,
        "message": f"Found {len(formatted_cases)} relevant historical nonconformity case(s).",
        "similar_cases": formatted_cases,
    }