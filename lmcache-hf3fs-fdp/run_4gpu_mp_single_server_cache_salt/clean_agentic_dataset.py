#!/usr/bin/env python3
"""
清理 agentic 数据集 (lmcache_traces.jsonl) 中每条消息的 null 字段。

原因: vLLM 0.28.0 的 ChatCompletionMessageParam Pydantic 验证会拒绝
      name=None / tool_calls=None / tool_call_id=None 的消息,
      导致 /v1/chat/completions 全部返回 400 Bad Request。

用法:
    python3 clean_agentic_dataset.py [input.jsonl] [output.jsonl]

默认:
    input  = /home/csy/lmcache/benchmark/agentic-dataset/results/lmcache_traces.jsonl
    output = <input 去掉 .jsonl>_clean.jsonl
"""
import json
import os
import sys
import time

# 这些字段为 None 时 vLLM Pydantic 验证会拒绝
NULL_FIELDS = ["name", "tool_calls", "tool_call_id"]


def clean(input_path: str, output_path: str) -> None:
    n = 0
    removed = 0
    bad = 0
    t0 = time.time()

    with open(input_path, "r", encoding="utf-8") as fin, \
         open(output_path, "w", encoding="utf-8") as fout:
        for line in fin:
            try:
                d = json.loads(line)
            except Exception:
                bad += 1
                continue
            for m in d.get("messages", []):
                for k in NULL_FIELDS:
                    if k in m and m[k] is None:
                        del m[k]
                        removed += 1
            fout.write(json.dumps(d, ensure_ascii=False) + "\n")
            n += 1
            if n % 2000 == 0:
                print(
                    f"  processed {n} lines, removed {removed} null fields, "
                    f"{time.time() - t0:.1f}s",
                    flush=True,
                )

    print(
        f"DONE: {n} lines, removed {removed} null fields, "
        f"{bad} bad lines, {time.time() - t0:.1f}s"
    )
    print(f"output: {output_path}")


def main() -> None:
    default_in = "/home/csy/lmcache/benchmark/agentic-dataset/results/lmcache_traces.jsonl"
    input_path = sys.argv[1] if len(sys.argv) > 1 else default_in
    if len(sys.argv) > 2:
        output_path = sys.argv[2]
    else:
        base, ext = os.path.splitext(input_path)
        output_path = f"{base}_clean{ext}"

    if not os.path.exists(input_path):
        sys.exit(f"input not found: {input_path}")

    clean(input_path, output_path)


if __name__ == "__main__":
    main()
