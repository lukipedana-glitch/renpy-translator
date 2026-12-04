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

st.set_page_config(page_title="Ren'Py Tools")
st.title("Ren'Py Tools")

tab1, tab2, tab3 = st.tabs(["1. Ekstrak .rpyc", "2. Terjemah .rpy", "3. Bungkus .rpa"])

LANGS = {"Spanyol": "es", "Inggris": "en", "Deteksi otomatis": "auto"}

# Kata awal baris yang BUKAN dialog (perintah Ren'Py) -> tidak pernah disentuh
SKIP_WORDS = {
    "scene", "show", "hide", "play", "queue", "stop", "voice", "sound", "music",
    "jump", "call", "return", "image", "define", "default", "transform", "screen",
    "label", "python", "init", "window", "pause", "with", "renpy", "text",
    "textbutton", "tooltip", "add", "use", "style", "key", "action", "if", "elif",
    "else", "while", "for", "import", "from", "translate", "old", "new", "layeredimage",
    "attribute", "group", "always", "frame", "vbox", "hbox", "fixed", "imagebutton",
    "bar", "input", "label", "timer", "on", "at", "as", "behind", "onlayer", "zorder",
}
# Baris dialog: [speaker/atribut...] "teks" [with/if/:/dll]
LINE_RE = re.compile(r'^(\s*(?:[A-Za-z_]\w*\s+){0,4}?)"((?:\\.|[^"\\])+)"(.*)$')
SUFFIX_OK = re.compile(r'^\s*(?:$|:|with\b|if\b|id\b|nointeract\b|\(|#)')
FILE_LIKE = re.compile(r'\.(png|jpg|jpeg|webp|ogg|mp3|wav|opus|webm|ogv|mp4|rpy|rpyc|ttf|otf)$', re.I)
TAG_RE = re.compile(r'(\{[^}]*\}|\[[^\]]*\]|\\n|\\t|%\(\w+\)[sd]|%[sd]|%%)')


def is_dialog_line(line):
    """Return (prefix, text, suffix) jika baris adalah dialog, kalau tidak None."""
    s = line.lstrip()
    if not s or s.startswith("#"):
        return None
    m = LINE_RE.match(line)
    if not m:
        return None
    prefix, text, suffix = m.groups()
    words = prefix.split()
    if words and words[0] in SKIP_WORDS:
        return None
    if not SUFFIX_OK.match(suffix):
        return None
    if not any(c.isalpha() for c in text) or FILE_LIKE.search(text.strip()):
        return None
    return prefix, text, suffix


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
        info = is_dialog_line(line)
        if not info:
            continue
        prefix, raw, suffix = info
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
        restored = _restore_tags(t, tokens) if t else None
        if restored is None:
            stats["dipertahankan"] += 1
            continue
        restored = restored.replace('\\"', '"').replace('"', '\\"')
        new_lines[idx] = f'{prefix}"{restored}"{suffix}'
        stats["berhasil"] += 1
    return new_lines, stats


def decode_bytes(raw):
    """Return (teks, encoding) supaya bisa ditulis balik dengan encoding yang sama."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace"), "utf-8"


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
    """Return (bytes .rpy asli hasil decompile, error)."""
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
            return f.read(), None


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


def make_zip(file_dict):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in file_dict.items():
            z.writestr(n, d)
    return b.getvalue()


def download_files(label, files, zip_name, key):
    """Satu file -> unduh langsung (nama asli). Banyak -> ZIP (nama file di dalam tetap)."""
    if len(files) == 1:
        n, d = next(iter(files.items()))
        st.download_button(f"{label}: {n}", d, file_name=n,
                           mime="application/octet-stream", key=key)
    else:
        st.download_button(f"{label} (ZIP)", make_zip(files), file_name=zip_name,
                           mime="application/zip", key=key)


# ================= TAB 1: EKSTRAK =================
with tab1:
    st.caption("Ubah .rpyc menjadi .rpy. Nama file tetap sama (hanya ekstensi jadi .rpy). Tidak ada terjemahan.")
    ver = st.radio("Versi Engine", ["Ren'Py 8 (Baru)", "Ren'Py 7 (Lama)"], index=0, key="ver")
    up1 = st.file_uploader("Upload file .rpyc", type=["rpyc"], accept_multiple_files=True, key="up1")

    if st.button("EKSTRAK", type="primary", disabled=not up1, key="btn1"):
        out = {}
        for f in up1:
            with st.spinner(f"Ekstrak {f.name}..."):
                data, err = decompile_rpyc(f.read(), f.name, ver.startswith("Ren'Py 8"))
            if err:
                st.error(f"{f.name}: {err}")
                continue
            out[os.path.splitext(f.name)[0] + ".rpy"] = data
            st.success(f"{f.name} berhasil diekstrak")
        st.session_state["extracted"] = out

    if st.session_state.get("extracted"):
        download_files("DOWNLOAD", st.session_state["extracted"], "rpy_extracted.zip", "dl1")


# ================= TAB 2: TERJEMAH =================
with tab2:
    st.caption("Hanya dialog (teks cerita & pilihan menu) yang diterjemahkan. "
               "Semua baris lain, nama file, dan isi lainnya tidak diubah.")
    src_label = st.selectbox("Bahasa asal", list(LANGS), index=0)
    workers = st.slider("Thread paralel", 1, 16, 6)
    fast = st.checkbox("Mode cepat", value=True)
    up2 = st.file_uploader("Upload file .rpy", type=["rpy"], accept_multiple_files=True, key="up2")

    if st.button("TERJEMAHKAN KE INDONESIA", type="primary", disabled=not up2, key="btn2"):
        src_lang = LANGS[src_label]

        def translate_one(text):
            return GoogleTranslator(source=src_lang, target="id").translate(text)

        out, previews = {}, {}
        for f in up2:
            content, enc = decode_bytes(f.read())
            lines = content.split("\n")
            st.write(f"**{f.name}**")
            bar = st.progress(0.0)
            t0 = time.time()
            new_lines, stats = translate_lines(
                lines, translate_one, workers=workers, fast=fast,
                progress=lambda d, t, bar=bar: bar.progress(d / t))
            bar.progress(1.0)
            st.success(f"{stats['berhasil']} dialog diterjemahkan, "
                       f"{stats['dipertahankan']} dipertahankan, {time.time() - t0:.1f} detik.")
            out[f.name] = "\n".join(new_lines).encode(enc)  # nama file SAMA
            previews[f.name] = [(a, b) for a, b in zip(lines, new_lines) if a != b][:6]
        st.session_state["translated"] = out
        st.session_state["previews"] = previews

    if st.session_state.get("translated"):
        with st.expander("Preview perubahan"):
            for n, pv in st.session_state["previews"].items():
                st.write(f"**{n}**")
                for a, b in pv:
                    st.code(f"- {a.strip()}\n+ {b.strip()}", language="diff")
        download_files("DOWNLOAD", st.session_state["translated"], "rpy_indonesia.zip", "dl2")


# ================= TAB 3: RPA =================
with tab3:
    st.caption("Bungkus file apa pun ke satu arsip .rpa. Nama file di dalam arsip tetap sama.")
    up3 = st.file_uploader("Pilih file", accept_multiple_files=True, key="up3")
    rpa_name = st.text_input("Nama file output", value="scripts.rpa")

    if st.button("BUAT .RPA", type="primary", disabled=not up3, key="btn3"):
        fm = {f.name: f.read() for f in up3}
        name = rpa_name if rpa_name.lower().endswith(".rpa") else rpa_name + ".rpa"
        st.session_state["rpa"] = (name, build_rpa3(fm), len(fm))

    if st.session_state.get("rpa"):
        n, d, c = st.session_state["rpa"]
        st.success(f"{c} file dibungkus, {len(d) / 1024:.1f} KB.")
        st.download_button(f"DOWNLOAD {n}", d, file_name=n,
                           mime="application/octet-stream", key="dl3")
