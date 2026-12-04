import re
from concurrent.futures import ThreadPoolExecutor

# Pola untuk menangkap teks dialog atau string terjemahan (mengabaikan baris old "...")
STRING_RE = re.compile(r'^(\s*(?!old\b)(?:[A-Za-z_]\w*\s+)?)"((?:\\.|[^"\\])+)"(.*)$')
TAG_RE = re.compile(r'(\{[^}]*\}|\[[^\]]*\]|\\n)')


def _protect_tags(text):
    tokens = []

    def repl(match):
        tokens.append(match.group(0))
        return f"__TAG_{len(tokens) - 1}__"

    protected = TAG_RE.sub(repl, text)
    return protected, tokens


def _restore_tags(text, tokens):
    for i, tok in enumerate(tokens):
        placeholder = f"__TAG_{i}__"
        # Tangani variasi spasi yang kadang ditambahkan penerjemah
        pattern = re.compile(rf'__\s*TAG\s*_\s*{i}\s*__', re.IGNORECASE)
        if not pattern.search(text):
            return None
        text = pattern.sub(lambda _: tok, text, count=1)
    return text


def translate_lines(lines, translate_fn, workers=6, fast=True, progress=None):
    stats = {"baris": len(lines), "unik": 0, "berhasil": 0, "dipertahankan": 0}
    parsed = []
    unique_texts = {}

    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or stripped.startswith("old "):
            parsed.append((idx, None))
            continue

        m = STRING_RE.match(line)
        if not m:
            parsed.append((idx, None))
            continue

        prefix, raw_text, suffix = m.group(1), m.group(2), m.group(3)
        if not any(c.isalpha() for c in raw_text):
            parsed.append((idx, None))
            continue

        protected, tokens = _protect_tags(raw_text)
        parsed.append((idx, (prefix, raw_text, suffix, protected, tokens)))
        unique_texts[protected] = None

    keys = list(unique_texts.keys())
    stats["unik"] = len(keys)
    total = max(len(keys), 1)
    done = 0

    def worker(item):
        try:
            return item, translate_fn(item)
        except Exception:
            return item, None

    if fast and len(keys) > 1:
        # Gabungkan beberapa baris per request untuk mempercepat proses
        batch_size = 15
        batches = [keys[i:i + batch_size] for i in range(0, len(keys), batch_size)]

        def batch_worker(batch):
            joined = "\n|||\n".join(batch)
            try:
                res = translate_fn(joined)
                parts = [p.strip() for p in res.split("|||")]
                if len(parts) == len(batch):
                    return list(zip(batch, parts))
            except Exception:
                pass
            # Fallback satu per satu jika pemisah rusak
            return [worker(x) for x in batch]

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for pairs in ex.map(batch_worker, batches):
                for k, v in pairs:
                    unique_texts[k] = v
                    done += 1
                    if progress:
                        progress(min(done, total), total)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for k, v in ex.map(worker, keys):
                unique_texts[k] = v
                done += 1
                if progress:
                    progress(min(done, total), total)

    new_lines = list(lines)
    for idx, info in parsed:
        if info is None:
            continue
        prefix, raw_text, suffix, protected, tokens = info
        translated_raw = unique_texts.get(protected)
        if not translated_raw:
            stats["dipertahankan"] += 1
            continue

        restored = _restore_tags(translated_raw, tokens)
        if restored is None:
            stats["dipertahankan"] += 1
            continue

        # Pastikan tanda kutip ganda di dalam dialog tetap aman
        restored = restored.replace('\\"', '"').replace('"', '\\"')
        new_lines[idx] = f'{prefix}"{restored}"{suffix}'
        stats["berhasil"] += 1

    return new_lines, stats
