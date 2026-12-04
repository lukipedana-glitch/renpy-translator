import io
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

import streamlit as st
from deep_translator import GoogleTranslator

st.set_page_config(page_title="Ren'Py ke Indonesia")
st.title("Ren'Py → Indonesia Translator")
st.caption("Mendukung .rpy dan .rpyc. Tag { }, [ ], \\n, ... dan baris `old` dilindungi.")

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

        restored = restored.replace('\\"', '"').replace('"', '\\"')
        new_lines[idx] = f'{prefix}"{restored}"{suffix}'
        stats["berhasil"] += 1

    return new_lines, stats


with st.sidebar:
    st.header("Pengaturan")
    workers = st.slider("Thread paralel", 1, 16, 6,
                        help="Lebih tinggi = lebih cepat, tapi lebih mudah kena limit Google.")
    fast = st.checkbox("Mode cepat (gabung banyak baris per request)", value=True,
                       help="Matikan kalau hasil terjemahan terasa tertukar antar baris.")
    show_preview = st.checkbox("Tampilkan preview perubahan", value=True)
    renpy_ver = st.radio("Versi Engine Game (.rpyc)", ["Ren'Py 8 (Game Baru)", "Ren'Py 7 (Game Lama)"], index=0)

files = st.file_uploader("Upload file .rpy / .rpyc", type=["rpy", "rpyc"],
                         accept_multiple_files=True)


def translate_one(text):
    return GoogleTranslator(source="auto", target="id").translate(text)


def decode_bytes(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def decompile_rpyc(data, name, use_dev=True):
    """Decompile .rpyc ke teks .rpy lewat unrpyc otomatis."""
    branch = "dev" if use_dev else "master"
    unrpyc_dir = os.path.join(tempfile.gettempdir(), f"unrpyc_tool_{branch}")
    unrpyc_script = os.path.join(unrpyc_dir, "unrpyc.py")

    if not os.path.exists(unrpyc_script):
        os.makedirs(unrpyc_dir, exist_ok=True)
        zip_path = os.path.join(unrpyc_dir, "unrpyc.zip")
        try:
            urllib.request.urlretrieve(
                f"https://github.com{branch}.zip",
                zip_path,
            )
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(unrpyc_dir)
            extracted = os.path.join(unrpyc_dir, f"unrpyc-{branch}")
            for item in os.listdir(extracted):
                os.replace(os.path.join(extracted, item), os.path.join(unrpyc_dir, item))
        except Exception as e:
            return None, f"Gagal mengunduh unrpyc: {e}"

    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, os.path.basename(name))
        with open(src, "wb") as f:
            f.write(data)
        try:
            proc = subprocess.run([sys.executable, unrpyc_script, "-c", src],
                                  capture_output=True, text=True, timeout=180, cwd=tmp)
        except Exception as e:
            return None, f"Gagal menjalankan unrpyc: {e}"
        out = os.path.splitext(src)[0] + ".rpy"
        if not os.path.exists(out):
            return None, f"Decompile gagal. Coba ganti versi Ren'Py di menu samping (kiri atas).\n{proc.stdout}\n{proc.stderr}"
        with open(out, "rb") as f:
            return decode_bytes(f.read()), None


if files and st.button("TERJEMAHKAN KE INDONESIA", type="primary", use_container_width=True):
    results = {}
    use_dev = renpy_ver.startswith("Ren'Py 8")
    for f in files:
        raw = f.read()
        base, ext = os.path.splitext(f.name)
        if ext.lower() == ".rpyc":
            with st.spinner(f"Decompile {f.name}..."):
                content, err = decompile_rpyc(raw, f.name, use_dev=use_dev)
            if err:
                st.error(f"{f.name}: {err}")
                continue
            out_name = f"ID_{base}.rpy"
        else:
            content = decode_bytes(raw)
            out_name = f"ID_{f.name}"

        lines = content.split("\n")
        st.write(f"**{f.name}**")
        bar = st.progress(0.0)
        t0 = time.time()
        new_lines, stats = translate_lines(
            lines, translate_one, workers=workers, fast=fast,
            progress=lambda d, t, bar=bar: bar.progress(d / t),
        )
        bar.progress(1.0)
        msg = (f"{stats['berhasil']}/{stats['baris']} baris diterjemahkan "
               f"({stats['unik']} unik) dalam {time.time() - t0:.1f} detik.")
        if stats["dipertahankan"]:
            msg += f" {stats['dipertahankan']} baris dibiarkan asli karena gagal/tag rusak."
            st.warning(msg)
        else:
            st.success(msg)
        preview = [(a, b) for a, b in zip(lines, new_lines) if a != b][:8]
        results[out_name] = ("\n".join(new_lines), preview)
    st.session_state["results"] = results

results = st.session_state.get("results")
if results:
    if show_preview:
        with st.expander("Preview perubahan"):
            for name, (_, preview) in results.items():
                st.write(f"**{name}**")
                for a, b in preview:
                    st.code(f"- {a.strip()}\n+ {b.strip()}", language="diff")
    if len(results) == 1:
        name, (text, _) = next(iter(results.items()))
        st.download_button("DOWNLOAD FILE ID", data=text.encode("utf-8"), file_name=name,
                           mime="text/plain", use_container_width=True)
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, (text, _) in results.items():
                z.writestr(name, text.encode("utf-8"))
        st.download_button("DOWNLOAD SEMUA (ZIP)", data=buf.getvalue(),
                           file_name="renpy_indonesia.zip", mime="application/zip",
                           use_container_width=True)
