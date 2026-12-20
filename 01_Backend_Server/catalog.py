import hashlib
import json
import os

LOCAL_CATALOG = os.path.join(os.path.dirname(__file__), "catalog.json")


def _detect_subject(course: str, path_lower: str, name_lower: str) -> str:
    # 1. Explicit folder-level subject detection first (prevents Chemistry inside Phy_Chem from matching Physics)
    if "/biology/" in path_lower or "_biology_" in path_lower or "bio_" in name_lower or "_bio_" in name_lower:
        return "Biology"
    if "/chemistry/" in path_lower or "_chemistry_" in path_lower or "chem_" in name_lower or "_chem_" in name_lower:
        return "Chemistry"
    if "/physics/" in path_lower or "_physics_" in path_lower or "phy_" in name_lower or "_phy_" in name_lower:
        return "Physics"
    if "/hindi/" in path_lower or "_hindi_" in path_lower or "hin_" in name_lower or "_hin_" in name_lower or "aroh" in name_lower or "vitan" in name_lower:
        return "Hindi"
    if "/english/" in path_lower or "_english_" in path_lower or "eng_" in name_lower or "_eng_" in name_lower:
        return "English"
    if "/mathematics/" in path_lower or "/maths/" in path_lower or "math_" in name_lower or "_math_" in name_lower:
        return "Mathematics"
    if "/sanskrit/" in path_lower or "sanskrit" in name_lower or "shemushi" in name_lower:
        return "Sanskrit"
    if "/sst/" in path_lower or any(w in name_lower for w in ("polsci", "geography", "economics", "democratic")):
        return "SST"

    # 2. Keyword fallback
    txt = path_lower + " " + name_lower
    if any(w in txt for w in ("physics", "electrostat", "optics", "ohm", "galvano", "prism", "diode", "magnet", "coulomb", "dipole", "torque", "capacit")):
        return "Physics"
    if any(w in txt for w in ("chem", "titration", "salt_analysis", "kmno4", "organic", "food_test", "colloid", "biomolecule", "electrochem", "kinetics")):
        return "Chemistry"
    if any(w in txt for w in ("bio", "pollen", "mitosis", "dna", "quadrat", "spotting", "genetics", "evolution", "reproduc", "ecology", "biotech")):
        return "Biology"
    if any(w in txt for w in ("math", "calculus", "integr", "matrix", "probab", "trigo", "algebra")):
        return "Mathematics"
    if any(w in txt for w in ("english", "beehive", "moments", "flamingo", "vistas")):
        return "English"
    if any(w in txt for w in ("hindi", "kshitij", "kritika")):
        return "Hindi"
    if "science" in txt:
        return "Science"
    if any(w in txt for w in ("history", "ssc", "jainism", "mauryan", "gupta")):
        return "History"
    return "General"


def _detect_type(path_lower: str, name_lower: str) -> str:
    txt = path_lower + " " + name_lower
    if "practical_viva" in txt or "viva" in txt:
        return "05_Practical_Viva_2026"
    if "ultra_long" in txt or "2_3hr" in txt:
        return "04_Ultra_Long_2_3hr"
    if "mega" in txt:
        return "06_Subject_Mega_Audiobook"
    if "topic_wise" in txt or "topic wise" in txt:
        return "03_Topic_Wise"
    if "short" in txt or "revision" in txt or "trackb" in txt:
        return "02_Short_Revision"
    if "definition" in txt or "demo" in txt:
        return "07_Master_Definitions_And_Demos"
    return "01_Long_Deep_Dive"


def load_catalog() -> tuple[dict, dict]:
    if not os.path.exists(LOCAL_CATALOG):
        return {"audiobooks": {}, "notes": {}, "total_files": 0}, {}

    raw = json.load(open(LOCAL_CATALOG, encoding="utf-8"))
    audiobooks = {}
    notes = {}
    by_id = {}

    for it in raw:
        path = it.get("Path", "")
        name = it.get("Name", "")
        if ".." in path or path.startswith("/"):
            continue
        size = int(it.get("Size", 0) or 0)
        ext = os.path.splitext(name)[1].lower()
        parts = [p for p in path.split("/") if p]
        if len(parts) < 2:
            continue
        item_id = hashlib.sha256(path.encode("utf-8")).hexdigest()[:24]
        entry = {
            "id": item_id,
            "name": name,
            "path": path,
            "size": size,
            "size_mb": round(size / (1024 * 1024), 2),
            "ext": ext,
        }
        top = parts[0]
        if top == "01_AUDIOBOOKS" and ext == ".mp3":
            course = parts[1] if len(parts) > 1 else "General"
            subj = _detect_subject(course, path.lower(), name.lower())
            ab_type = _detect_type(path.lower(), name.lower())
            entry["course"] = course
            entry["subject"] = subj
            entry["ab_type"] = ab_type
            audiobooks.setdefault(course, {}).setdefault(subj, {}).setdefault(ab_type, []).append(entry)
            by_id[item_id] = entry
        elif top == "02_STUDY_STUFF_AND_NOTES" and ext in (".pdf", ".html", ".md", ".txt"):
            if name.endswith(".raw.pdf"):
                continue
            category = parts[1] if len(parts) > 1 else "Notes"
            entry["course"] = "Class_12_RBSE" if any(k in category for k in ("Class_12", "Viva")) else ("Class_09_RBSE" if "Class_09" in category else "ALL")
            entry["category"] = category
            notes.setdefault(category, []).append(entry)
            by_id[item_id] = entry

    return {"audiobooks": audiobooks, "notes": notes, "total_files": len(by_id)}, by_id
