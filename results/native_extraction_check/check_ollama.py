"""check.py's Mem0 extraction check (AIOS docs/NATIVE_USAGE.md, "Mem0
extraction check") for Ollama models only, with no Azure configuration:
the same 20 writer outputs, as JSON and as natural language, added with
infer=True to a fresh store (Mem0's own ollama LLM client, temperature
0.1, as check.py) and read back with get_all. Run 2026-12-06 for AIOS
NeurIPS Subtask 20d's Tier 2 model (docs/CI.md):

    python check_ollama.py qwen2.5:0.5b,qwen2.5:1.5b <scratch dir>

writes report_<models>.json in the scratch directory (the 2026-12-06
report is report_qwen2.5-0.5b_qwen2.5-1.5b.json here)."""
import json, os, re, sys, tempfile, time
CHECK = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, CHECK)
from render import normalize, render as nl
from mem0 import Memory
items = json.load(open(os.path.join(CHECK, "writer_outputs.json")))

def values(memory_type, d):
    fields = normalize(memory_type, d)["fields"]; out = []
    for v in fields.values():
        out += v if isinstance(v, list) else [v]
    return [str(v) for v in out]

def covered(value, text):
    words = [w for w in re.findall(r"[a-z0-9+#.]+", value.lower()) if len(w) > 3] or [value.lower()]
    return sum(w in text for w in words) / len(words) >= 0.6

report = {}
out_dir = sys.argv[2]
for llm in sys.argv[1].split(","):
    for fmt in ("json", "nl"):
        d = tempfile.mkdtemp(dir=out_dir)
        m = Memory.from_config({
            "llm": {"provider": "ollama", "config": {"model": llm, "ollama_base_url": "http://localhost:11434", "temperature": 0.1}},
            "embedder": {"provider": "ollama", "config": {"model": "nomic-embed-text", "ollama_base_url": "http://localhost:11434", "embedding_dims": 768}},
            "vector_store": {"provider": "chroma", "config": {"collection_name": "check", "path": d}},
            "history_db_path": os.path.join(d, "history.db"),
        })
        rows = []
        for memory_type in ("profile", "task_context"):
            for i, item in enumerate(items[memory_type]):
                data = json.loads(item["content"])
                text = item["content"] if fmt == "json" else nl(memory_type, data)
                user = f"{memory_type}_{i}"
                start = time.time()
                try:
                    m.add([{"role": "user", "content": text}], user_id=user, agent_id=item["owner"],
                          metadata={"memory_type": memory_type, "sharing_policy": "shared"}, infer=True)
                    error = None
                except Exception as e:
                    error = repr(e)[:200]
                seconds = time.time() - start
                stored = m.get_all(filters={"user_id": user}, top_k=100)["results"]
                joined = " ".join(r["memory"] for r in stored).lower()
                vals = values(memory_type, data)
                rows.append({"type": memory_type, "stored": len(stored),
                    "coverage": sum(covered(v, joined) for v in vals) / len(vals),
                    "seconds": round(seconds, 1), "error": error,
                    "memories": [r["memory"] for r in stored],
                    "metadata_kept": all((r.get("metadata") or {}).get("sharing_policy") == "shared" for r in stored)})
        key = f"{llm}/{fmt}"; report[key] = rows; n = len(rows)
        print(key, "empty:", sum(r["stored"] == 0 for r in rows), "/", n,
              "mean rows:", round(sum(r["stored"] for r in rows) / n, 1),
              "coverage profile:", round(sum(r["coverage"] for r in rows if r["type"] == "profile") / 10, 2),
              "task:", round(sum(r["coverage"] for r in rows if r["type"] == "task_context") / 10, 2),
              "errors:", sum(bool(r["error"]) for r in rows),
              "metadata kept:", all(r["metadata_kept"] for r in rows),
              "mean s:", round(sum(r["seconds"] for r in rows) / n, 1), flush=True)
json.dump(report, open(os.path.join(out_dir, f"report_{sys.argv[1].replace(',', '_').replace(':','-')}.json"), "w"), indent=1)
