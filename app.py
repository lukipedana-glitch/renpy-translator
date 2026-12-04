import io
import os
import pickle
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor

import streamlit as st
from deep_translator import GoogleTranslator

st.set_page_config(page_title="Ren'Py Tools Indonesia")
st.title("Ren'Py → Indonesia Translator & RPA Packer")

tab1, tab2 = st.tabs(["1. Terjemahkan (.rpy / .rpyc)", "2. Bungkus ke .RPA"])

STRING_RE = re.compile(r'^(\s*(?!old\b)(?:[A-Za-z_]\w*\s+)?)"((?:\\.|[^"\\])+)"(.*)$')
TAG_RE = re.compile(r'(\{[^}]*\}|\[[^\]]*\]|\\n)')


def _protect_tags(text):
    tokens = []

    def repl(match):
        tokens.append(match.group(0))
        return f"__TAG_{len(tokens) - 1}__"

    return TAG_RE.sub(repl, text), tokens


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


def translate_one(text):
    return GoogleTranslator(source="auto", target="id").translate(text)


def decode_bytes(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def decompile_rpyc(data, name, use_dev=True):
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
            return None, f"Decompile gagal. Ganti versi Ren'Py di sidebar.\n{proc.stdout}\n{proc.stderr}"
        with open(out, "rb") as f:
            return decode_bytes(f.read()), None


def build_rpa3(file_dict, key=0xDEADBEEF):
    """Membungkus dictionary {nama_file: bytes_data} menjadi arsip RPA-3.0."""
    buf = io.BytesIO()
    # Placeholder header 34 byte: "RPA-3.0 0000000000000000 00000000\n"
    buf.write(b"RPA-3.0 0000000000000000 00000000\n")
    index = {}
    for name, data in file_dict.items():
        offset = buf.tell()
        length = len(data)
        buf.write(data)
        index[name] = [(offset ^ key, length ^ key, b"")]

    index_offset = buf.tell()
    compressed_index = zlib.compress(pickle.dumps(index, protocol=2))
    buf.write(compressed_index)

    buf.seek(0)
    header = f"RPA-3.0 {index_offset:016x} {key:08x}\n".encode("ascii")
    buf.write(header)
    return buf.getvalue()


with st.sidebar:
    st.header("Pengaturan Terjemah")
    workers = st.slider("Thread paralel", 1, 16, 6)
    fast = st.checkbox("Mode cepat", value=True)
    show_preview = st.checkbox("Tampilkan preview", value=True)
    renpy_ver = st.radio("Versi Engine (.rpyc)", ["Ren'Py 8 (Baru)", "Ren'Py 7 (Lama)"], index=0)

with tab1:
    st.caption("Tag { }, [ ], \\n dan baris `old` dilindungi otomatis.")
    files = st.file_uploader("Upload file .rpy / .rpyc", type=["rpy", "rpyc"], accept_multiple_files=True, key="tl_up")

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
            st.success(f"{stats['berhasil']}/{stats['baris']} baris selesai dalam {time.time() - t0:.1f} detik.")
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
            st.download_button("DOWNLOAD FILE ID", data=text.encode("utf-8"), file_name=name, mime="text/plain", use_container_width=True)
        else:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for name, (text, _) in results.items():
                    z.writestr(name, text.encode("utf-8"))
            st.download_button("DOWNLOAD SEMUA (ZIP)", data=buf.getvalue(), file_name="renpy_indonesia.zip", mime="application/zip", use_container_width=True)

with tab2:
    st.caption("Unggah file .rpy atau .rpyc untuk dibungkus menjadi satu file arsip .rpa.")
    rpa_files = st.file_uploader("Pilih file yang mau dibungkus ke .rpa", accept_multiple_files=True, key="rpa_up")
    rpa_name = st.text_input("Nama file output .rpa", value="scripts.rpa")

    if rpa_files and st.button("BUAT FILE .RPA", type="primary", use_container_width=True):
        file_map = {f.name: f.read() for f in rpa_files}
        rpa_bytes = build_rpa3(file_map)
