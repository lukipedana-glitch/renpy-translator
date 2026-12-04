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

st.set_page_config(page_title="Ren'Py Spanyol → Indonesia")
st.title("Ren'Py: RPYC → Terjemah → RPA")
st.caption("Upload .rpyc (atau .rpy) → decompile → terjemahkan → unduh .rpy / .rpa")

STRING_RE = re.compile(r'^(\s*(?!old\b)(?:[A-Za-z_]\w*\s+)?)"((?:\\.|[^"\\])+)"(.*)$')
TAG_RE = re.compile(r'(\{[^}]*\}|\[[^\]]*\]|\\n)')

LANGS = {"Spanyol": "es", "Inggris": "en", "Deteksi otomatis": "auto"}


# ---------- Terjemah ----------
def _protect_tags(text):
    tokens = []

    def repl(m):
        tokens.append(m.group(0))
        return f"__TAG_{len(tokens) - 1}__"

    return TAG_RE.sub(repl, text), tokens


def _restore_tags(text, tokens):
    for i, tok in enumerate(tokens):
        pat = re.compile(rf'__\s*TAG\s*_\s*{i}\s*__', re.IGNORECASE)
        if not pat.search(text):
            return None
        text = pat.sub(lambda _: tok, text, count=1)
    return text


def translate_lines(lines, translate_fn, workers=6, fast=True, progress=None):
    stats = {"baris": len(lines), "unik": 0, "berhasil": 0, "dipertahankan": 0}
    parsed, unique = [], {}

    for idx, line in enumerate(lines):
        s = line.lstrip()
        if not s or s.startswith("#") or s.startswith("old "):
            continue
        m = STRING_RE.match(line)
        if not m:
            continue
        prefix, raw, suffix = m.groups()
        if not any(c.isalpha() for c in raw):
            continue
        protected, tokens = _protect_tags(raw)
        parsed.append((idx, prefix, suffix, protected, tokens))
        unique[protected] = None

    keys = list(unique)
    stats["unik"] = len(keys)
    total, done = max(len(keys), 1), 0

    def single(item):
        try:
            return item, translate_fn(item)
        except Exception:
            return item, None

    def batch_worker(batch):
        try:
            res = translate_fn("\n|||\n".join(batch))
            parts = [p.strip() for p in res.split("|||")]
            if len(parts) == len(batch):
                return list(zip(batch, parts))
        except Exception:
            pass
        return [single(x) for x in batch]

    if fast and len(keys) > 1:
        batches = [keys[i:i + 15] for i in range(0, len(keys), 15)]
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for pairs in ex.map(batch_worker, batches):
                for k, v in pairs:
                    unique[k] = v
                    done += 1
                if progress:
                    progress(min(done, total), total)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for k, v in ex.map(single, keys):
                unique[k] = v
                done += 1
                if progress:
                    progress(min(done, total), total)

    new_lines = list(lines)
    for idx, prefix, suffix, protected, tokens in parsed:
        t = unique.get(protected)
        if not t:
            stats["dipertahankan"] += 1
            continue
        restored = _restore_tags(t, tokens)
        if restored is None:
            stats["dipertahankan"] += 1
            continue
        restored = restored.replace('\\"', '"').replace('"', '\\"')
        new_lines[idx] = f'{prefix}"{restored}"{suffix}'
        stats["berhasil"] += 1
    return new_lines, stats


def decode_bytes(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


# ---------- Decompile .rpyc ----------
def get_unrpyc(branch):
    d = os.path.join(tempfile.gettempdir(), f"unrpyc_tool_{branch}")
    script = os.path.join(d, "unrpyc.py")
    if os.path.exists(script):
        return script, None
    os.makedirs(d, exist_ok=True)
    zp = os.path.join(d, "unrpyc.zip")
    try:
        urllib.request.urlretrieve(
            f"https://github.com/CensoredUsername/unrpyc/archive/refs/heads/{branch}.zip", zp)
        with zipfile.ZipFile(zp) as zf:
            zf.extractall(d)
        ex = os.path.join(d, f"unrpyc-{branch}")
        for item in os.listdir(ex):
            os.replace(os.path.join(ex, item), os.path.join(d, item))
    except Exception as e:
        return None, f"Gagal mengunduh unrpyc (cek internet): {e}"
    if not os.path.exists(script):
        return None, "unrpyc.py tidak ditemukan setelah diunduh."
    return script, None


def decompile_rpyc(data, name, use_dev=True):
    script, err = get_unrpyc("dev" if use_dev else "master")
    if err:
        return None, err
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, os.path.basename(name))
        with open(src, "wb") as f:
            f.write(data)
        try:
            proc = subprocess.run([sys.executable, script, "-c", src],
                                  capture_output=True, text=True, timeout=180, cwd=tmp)
        except Exception as e:
            return None, f"Gagal menjalankan unrpyc: {e}"
        out = os.path.splitext(src)[0] + ".rpy"
        if not os.path.exists(out):
            return None, f"Decompile gagal. Coba ganti versi Ren'Py.\n{proc.stdout}\n{proc.stderr}"
        with open(out, "rb") as f:
            return decode_bytes(f.read()), None


# ---------- RPA-3.0 ----------
def build_rpa3(file_dict, key=0xDEADBEEF):
    buf = io.BytesIO()
    buf.write(b"RPA-3.0 " + b"0" * 16 + b" " + b"0" * 8 + b"\n")
    index = {}
    for name, data in file_dict.items():
        off = buf.tell()
        buf.write(data)
        index[name] = [(off ^ key, len(data) ^ key, b"")]
    index_offset = buf.tell()
    buf.write(zlib.compress(pickle.dumps(index, protocol=2)))
    header = f"RPA-3.0 {index_offset:016x} {key:08x}\n".encode("ascii")
    out = bytearray(buf.getvalue())
    out[:len(header)] = header
    return bytes(out)


# ---------- UI ----------
with st.sidebar:
    st.header("Pengaturan")
    src_label = st.selectbox("Bahasa asal", list(LANGS), index=0)
    workers = st.slider("Thread paralel", 1, 16, 6)
    fast = st.checkbox("Mode cepat", value=True)
    renpy_ver = st.radio("Versi Engine (.rpyc)", ["Ren'Py 8 (Baru)", "Ren'Py 7 (Lama)"], index=0)
    make_rpa = st.checkbox("Bungkus hasil ke .rpa", value=True)
    rpa_name = st.text_input("Nama .rpa", value="indonesia.rpa")

files = st.file_uploader("Upload file .rpyc / .rpy", type=["rpyc", "rpy"],
                         accept_multiple_files=True)

if st.button("PROSES", type="primary", disabled=not files):
    src_lang = LANGS[src_label]
    use_dev = renpy_ver.startswith("Ren'Py 8")

    def translate_one(text):
        return GoogleTranslator(source=src_lang, target="id").translate(text)

    results = {}
    for f in files:
        raw = f.read()
        base, ext = os.path.splitext(f.name)
        if ext.lower() == ".rpyc":
            with st.spinner(f"Decompile {f.name}..."):
                content, err = decompile_rpyc(raw, f.name, use_dev)
            if err:
                st.error(f"{f.name}: {err}")
                continue
        else:
            content = decode_bytes(raw)
        out_name = f"{base}.rpy"

        st.write(f"**{f.name}**")
        bar = st.progress(0.0)
        t0 = time.time()
        new_lines, stats = translate_lines(
            content.split("\n"), translate_one, workers=workers, fast=fast,
            progress=lambda d, t, bar=bar: bar.progress(d / t))
        bar.progress(1.0)
        st.success(f"{stats['berhasil']} teks diterjemahkan, "
                   f"{stats['dipertahankan']} dipertahankan, {time.time() - t0:.1f} detik.")
        results[out_name] = "\n".join(new_lines).encode("utf-8")

    st.session_state["results"] = results
    st.session_state["rpa"] = build_rpa3(results) if (results and make_rpa) else None
    st.session_state["rpa_name"] = rpa_name if rpa_name.lower().endswith(".rpa") else rpa_name + ".rpa"

results = st.session_state.get("results")
if results:
    st.divider()
    if st.session_state.get("rpa"):
        st.download_button("DOWNLOAD .RPA", st.session_state["rpa"],
                           file_name=st.session_state["rpa_name"],
                           mime="application/octet-stream", key="dl_rpa")
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in results.items():
            z.writestr(n, d)
    st.download_button("DOWNLOAD SEMUA .RPY (ZIP)", zbuf.getvalue(),
                       file_name="renpy_indonesia.zip", mime="application/zip", key="dl_zip")
