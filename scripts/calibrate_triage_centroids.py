#!/usr/bin/env python3
"""DRM-18 calibration: build triage_centroids.json + offline A/B vs recorded LLM labels.

Read-only: audit JSONL + :1236 embeddings + offline eval. No service lifecycle actions.

Usage:
    python3 scripts/calibrate_triage_centroids.py [--audit PATH] [--out PATH] [--report PATH]

Outputs:
    - triage_centroids.json (centroids + corpus stats + timestamp)
    - A/B report (markdown): embedding-kNN vs recorded-llm agreement, heuristic FP rate,
      per-profile mode recommendation.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "dynamic-request-modifier"
DEFAULT_AUDIT = Path.home() / ".hermes" / "logs" / "dynamic_request_modifier_audit.jsonl"
DEFAULT_OUT = PLUGIN_DIR / "triage_centroids.json"
EMBEDDING_ENDPOINT = "http://192.168.1.105:1236/embeddings"
EMBEDDING_MODEL = "nomic-embed-text-v1.5"
EFFORT_LEVELS = ("none", "low", "medium", "high")
BATCH_SIZE = 32

# --- Plugin logic mirrors (kept in sync with dynamic-request-modifier/__init__.py) ---

import re

_SHORT_COMMAND_RE = re.compile(
    r"^(?:read|cat|show|view|open|check|get|list|ls|dir|status|state|health|"
    r"git|diff|log|tail|head|print|display|what|where|when|how|is|are|was|were|"
    r"does|do|did|can|could|should|would|will)\b",
    re.IGNORECASE,
)
_MULTI_CLAUSE_RE = re.compile(r"[,;]|(?:\band\b|\bor\b|\bthen\b|\bafter\b|\bbefore\b)", re.IGNORECASE)
FAST_NONE_PROMPTS = {
    "hi", "hello", "hey", "yes", "no", "ok", "okay", "thanks", "thank you",
    "status", "ping", "whoami", "clear", "exit", "quit", "help",
}


def classify_heuristic(prompt: str, default_effort: str = "medium") -> str:
    """Mirror of plugin _classify_heuristic (no wrapper stripping needed for eval)."""
    cleaned = (prompt or "").strip()
    if not cleaned:
        return default_effort
    if cleaned.lower() in FAST_NONE_PROMPTS:
        return "none"
    if len(cleaned) < 120 and not _MULTI_CLAUSE_RE.search(cleaned) and _SHORT_COMMAND_RE.match(cleaned):
        return "low"
    return default_effort


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def embed_batch(texts: list[str], retries: int = 3) -> list[list[float]]:
    """POST texts to :1236 in one batch; returns list of flat vectors."""
    payload = json.dumps({"model": EMBEDDING_MODEL, "input": texts}).encode("utf-8")
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                EMBEDDING_ENDPOINT,
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=30) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            dt = time.time() - t0
            # Response shape: [{"index": i, "embedding": [[...]]}] or {"data": [...]}
            if isinstance(res, dict):
                data = res.get("data", [])
            else:
                data = res
            vecs: list[list[float]] = []
            for item in sorted(data, key=lambda x: x.get("index", 0) if isinstance(x, dict) else 0):
                emb = item.get("embedding") if isinstance(item, dict) else item
                if isinstance(emb, list) and emb and isinstance(emb[0], list):
                    emb = emb[0]
                vecs.append([float(x) for x in emb])
            print(f"  embedded {len(texts)} texts in {dt*1000:.0f}ms", file=sys.stderr)
            return vecs
        except Exception as exc:
            last_exc = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Embedding batch failed after {retries} attempts: {last_exc}")


def embed_all(texts: list[str]) -> list[list[float]]:
    out: list[list[float]] = []
    for i in range(0, len(texts), BATCH_SIZE):
        out.extend(embed_batch(texts[i:i + BATCH_SIZE]))
    return out


def mean_vector(vecs: list[list[float]]) -> list[float]:
    n = len(vecs)
    dim = len(vecs[0])
    return [sum(v[d] for v in vecs) / n for d in range(dim)]


def knn_predict(vec: list[float], centroids: dict[str, list[float]]) -> tuple[str, float]:
    best_effort, best_sim = "", -1.0
    for effort, cvec in centroids.items():
        sim = cosine_similarity(vec, cvec)
        if sim > best_sim:
            best_sim = sim
            best_effort = effort
    return best_effort, best_sim


def load_corpus(audit_path: Path) -> tuple[list[dict], dict]:
    """Load audit JSONL -> deduped triage rows + corpus stats."""
    rows: list[dict] = []
    with open(audit_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("prompt") and entry.get("effort"):
                rows.append(entry)

    # Dedupe by prompt: majority label wins; tie -> earliest timestamp.
    by_prompt: dict[str, list[dict]] = collections.defaultdict(list)
    for r in rows:
        by_prompt[r["prompt"]].append(r)

    unique: list[dict] = []
    for prompt, entries in by_prompt.items():
        labels = collections.Counter(e["effort"] for e in entries)
        top = labels.most_common()
        best_count = top[0][1]
        candidates = [lbl for lbl, cnt in top if cnt == best_count]
        if len(candidates) == 1:
            label = candidates[0]
        else:
            # Tie: earliest timestamp wins.
            earliest = min(entries, key=lambda e: e.get("timestamp", ""))
            label = earliest["effort"]
        lats = [e["latency_ms"] for e in entries if e.get("latency_ms")]
        unique.append({
            "prompt": prompt,
            "effort": label,
            "occurrences": len(entries),
            "first_ts": min(e.get("timestamp", "") for e in entries),
            "last_ts": max(e.get("timestamp", "") for e in entries),
            "latency_ms": statistics.median(lats) if lats else 0,
        })

    stats = {
        "total_audit_rows": sum(1 for _ in open(audit_path)),
        "triage_rows": len(rows),
        "unique_prompts": len(unique),
        "label_distribution": dict(collections.Counter(r["effort"] for r in unique)),
        "label_distribution_weighted": dict(collections.Counter(
            e["effort"] for entries in by_prompt.values() for e in entries
        )),
        "prompt_len_median": statistics.median(len(r["prompt"]) for r in unique),
        "prompt_len_max": max(len(r["prompt"]) for r in unique),
        "truncated_at_200": sum(1 for r in unique if len(r["prompt"]) >= 200),
        "ts_range": [min(r["first_ts"] for r in unique), max(r["last_ts"] for r in unique)],
    }
    return unique, stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--audit", type=Path, default=DEFAULT_AUDIT)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--report", type=Path, default=None,
                    help="Write A/B report markdown here (default: stdout summary only)")
    args = ap.parse_args()

    if not args.audit.exists():
        print(f"ERROR: audit file not found: {args.audit}", file=sys.stderr)
        return 1

    print(f"Loading corpus from {args.audit} ...", file=sys.stderr)
    corpus, stats = load_corpus(args.audit)
    print(f"  {stats['triage_rows']} triage rows -> {stats['unique_prompts']} unique prompts", file=sys.stderr)
    print(f"  labels: {stats['label_distribution']}", file=sys.stderr)

    # --- Embed ---
    print("Embedding unique prompts via :1236 ...", file=sys.stderr)
    t0 = time.time()
    vectors = embed_all([r["prompt"] for r in corpus])
    embed_dt = time.time() - t0
    dim = len(vectors[0])
    print(f"  done in {embed_dt:.1f}s (dim={dim})", file=sys.stderr)

    # --- Build centroids (in-sample mean per class) ---
    by_class: dict[str, list[int]] = collections.defaultdict(list)
    for i, r in enumerate(corpus):
        by_class[r["effort"]].append(i)

    centroids: dict[str, list[float]] = {}
    class_counts: dict[str, int] = {}
    for effort in EFFORT_LEVELS:
        idxs = by_class.get(effort, [])
        if not idxs:
            continue
        class_counts[effort] = len(idxs)
        centroids[effort] = mean_vector([vectors[i] for i in idxs])

    now_iso = datetime.now(timezone.utc).isoformat()
    centroids_doc = {
        "version": 2,
        "generated_at": now_iso,
        "embedding_model": EMBEDDING_MODEL,
        "embedding_endpoint": EMBEDDING_ENDPOINT,
        "dimension": dim,
        "corpus": {
            "source": str(args.audit),
            "ts_range": stats["ts_range"],
            "triage_rows": stats["triage_rows"],
            "unique_prompts": stats["unique_prompts"],
            "class_counts": class_counts,
            "label_distribution_weighted": stats["label_distribution_weighted"],
            "truncation_caveat": (
                f"audit stores prompt[:200] only; {stats['truncated_at_200']}/{stats['unique_prompts']} "
                "unique prompts are truncated. Classifier sees up to 800 chars at inference."
            ),
        },
        "centroids": centroids,
    }
    args.out.write_text(json.dumps(centroids_doc, indent=1) + "\n", encoding="utf-8")
    print(f"Wrote {args.out} ({args.out.stat().st_size} bytes)", file=sys.stderr)

    # --- Offline A/B ---
    # 1. In-sample embedding-kNN vs recorded LLM label.
    # 2. Leave-one-out (LOO) kNN: unbiased estimate (prompt excluded from own centroid).
    # 3. Heuristic vs recorded LLM label.
    agree_in = agree_loo = agree_heur = 0
    downgrade_emb = downgrade_heur = 0
    per_class_tp: dict[str, int] = collections.Counter()
    per_class_pred: dict[str, int] = collections.Counter()
    per_class_label: dict[str, int] = collections.Counter()
    loo_per_class_tp: dict[str, int] = collections.Counter()
    loo_per_class_pred: dict[str, int] = collections.Counter()
    heur_fp_long = heur_total_long = 0  # heuristic FP on long prompts starting with read/status verbs
    heur_fp_short = heur_total_short = 0
    emb_latencies: list[float] = []
    llm_latencies: list[float] = []
    disagreements: list[dict] = []

    rank = {"none": 0, "low": 1, "medium": 2, "high": 3}

    # Precompute LOO centroids per class (mean excluding each member).
    loo_centroids: dict[str, dict[int, list[float]]] = {}
    for effort, idxs in by_class.items():
        if effort not in centroids:
            continue
        vecs = [vectors[i] for i in idxs]
        n = len(vecs)
        dim = len(vecs[0])
        sums = [sum(v[d] for v in vecs) for d in range(dim)]
        loo_map: dict[int, list[float]] = {}
        for j, i in enumerate(idxs):
            loo_map[i] = [(sums[d] - vecs[j][d]) / (n - 1) if n > 1 else vecs[j][d] for d in range(dim)]
        loo_centroids[effort] = loo_map

    for i, r in enumerate(corpus):
        label = r["effort"]
        vec = vectors[i]
        per_class_label[label] += 1

        # In-sample kNN
        pred_emb, sim = knn_predict(vec, centroids)
        per_class_pred[pred_emb] += 1
        if pred_emb == label:
            agree_in += 1
            per_class_tp[pred_emb] += 1
        if rank.get(pred_emb, 2) < rank.get(label, 2):
            downgrade_emb += 1

        # LOO kNN: own class uses leave-one-out centroid; other classes use full centroids.
        loo_vecs = dict(centroids)
        own_loo = loo_centroids.get(label, {}).get(i)
        if own_loo is not None:
            loo_vecs[label] = own_loo
        if loo_vecs:
            pred_loo, _ = knn_predict(vec, loo_vecs)
            loo_per_class_pred[pred_loo] += 1
            if pred_loo == label:
                agree_loo += 1
                loo_per_class_tp[pred_loo] += 1
        else:
            pred_loo = pred_emb

        # Heuristic
        pred_heur = classify_heuristic(r["prompt"], "medium")
        if pred_heur == label:
            agree_heur += 1
        if rank.get(pred_heur, 2) < rank.get(label, 2):
            downgrade_heur += 1

        # Heuristic FP analysis: prompts starting with short-command verbs.
        starts_verb = bool(_SHORT_COMMAND_RE.match(r["prompt"].strip()))
        if starts_verb:
            if len(r["prompt"]) >= 200:  # truncated/long prompts
                heur_total_long += 1
                if pred_heur == "low" and rank.get(label, 0) >= 2:
                    heur_fp_long += 1
            else:
                heur_total_short += 1
                if pred_heur == "low" and rank.get(label, 0) >= 2:
                    heur_fp_short += 1

        # Latency estimates
        if r.get("latency_ms"):
            llm_latencies.append(r["latency_ms"])
        emb_latencies.append(embed_dt / max(len(corpus), 1) * 1000)  # amortized per-prompt

        if pred_emb != label and len(disagreements) < 30:
            disagreements.append({
                "prompt": r["prompt"][:120],
                "label": label,
                "pred_emb": pred_emb,
                "pred_loo": pred_loo,
                "pred_heur": pred_heur,
                "sim": round(sim, 3),
            })

    n = len(corpus)
    report = {
        "corpus": stats,
        "embedding": {
            "agreement_in_sample": round(agree_in / n * 100, 1),
            "agreement_loo": round(agree_loo / n * 100, 1),
            "downgrade_rate_pct": round(downgrade_emb / n * 100, 1),
            "per_class": {
                eff: {
                    "label_count": per_class_label.get(eff, 0),
                    "pred_count": per_class_pred.get(eff, 0),
                    "in_sample_recall": round(per_class_tp.get(eff, 0) / per_class_label[eff] * 100, 1) if per_class_label.get(eff) else None,
                    "loo_recall": round(loo_per_class_tp.get(eff, 0) / per_class_label[eff] * 100, 1) if per_class_label.get(eff) else None,
                }
                for eff in EFFORT_LEVELS
            },
        },
        "heuristic": {
            "agreement_pct": round(agree_heur / n * 100, 1),
            "downgrade_rate_pct": round(downgrade_heur / n * 100, 1),
            "fp_rate_short_prompts": round(heur_fp_short / heur_total_short * 100, 1) if heur_total_short else None,
            "fp_rate_long_prompts": round(heur_fp_long / heur_total_long * 100, 1) if heur_total_long else None,
            "short_verb_prompts": heur_total_short,
            "long_verb_prompts": heur_total_long,
        },
        "llm_baseline": {
            "median_latency_ms": round(statistics.median(llm_latencies), 1) if llm_latencies else None,
            "p95_latency_ms": round(sorted(llm_latencies)[int(len(llm_latencies) * 0.95)], 1) if llm_latencies else None,
        },
        "embedding_latency": {
            "amortized_per_prompt_ms": round(embed_dt / n * 1000, 2),
            "note": "batch of 32; single-prompt inference ~5-15ms per DRM-18 design",
        },
        "disagreements_sample": disagreements,
    }

    if args.report:
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote A/B report JSON to {args.report}", file=sys.stderr)

    # Print summary
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())