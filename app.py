import io
import os
import subprocess
import sys
import tempfile
import time
import zipfile

import streamlit as st
from deep_translator import GoogleTranslator

from core import translate_lines

st.set_page_config(page_title="Ren'Py ke Indonesia")
st.title("Ren'Py → Indonesia Translator")
st.caption("Mendukung .rpy dan .rpyc. Tag { }, [ ], \\n, ... dan baris `old` dilindungi.")

UNRPYC_PATH = os.environ.get(
    "UNRPYC_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "unrpyc.py")
)

with st.sidebar:
    st.header("Pengaturan")
    workers = st.slider("Thread paralel", 1, 16, 6,
                        help="Lebih tinggi = lebih cepat, tapi lebih mudah kena limit Google.")
    fast = st.checkbox("Mode cepat (gabung banyak baris per request)", value=True,
                       help="Matikan kalau hasil terjemahan terasa tertukar antar baris.")
    show_preview = st.checkbox("Tampilkan preview perubahan", value=True)

files = st.file_uploader("Upload file .rpy / .rpyc", type=["rpy", "rpyc"],
                         accept_multiple_files=True)


def translate_one(text):
    return GoogleTranslator(source="auto", target="id").translate(text)


def decode_bytes(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def decompile_rpyc(data, name):
    """Decompile .rpyc ke teks .rpy lewat unrpyc. Return (teks, error)."""
    if not os.path.exists(UNRPYC_PATH):
        return None, f"unrpyc.py tidak ditemukan di: {UNRPYC_PATH}"
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, os.path.basename(name))
        with open(src, "wb") as f:
            f.write(data)
        try:
            proc = subprocess.run([sys.executable, UNRPYC_PATH, "-c", src],
                                  capture_output=True, text=True, timeout=180, cwd=tmp)
        except Exception as e:  # noqa: BLE001
            return None, f"Gagal menjalankan unrpyc: {e}"
        out = os.path.splitext(src)[0] + ".rpy"
        if not os.path.exists(out):
            return None, f"Decompile gagal.\n{proc.stdout}\n{proc.stderr}"
        with open(out, "rb") as f:
            return decode_bytes(f.read()), None


if files and st.button("TERJEMAHKAN KE INDONESIA", type="primary", use_container_width=True):
    results = {}
    for f in files:
        raw = f.read()
        base, ext = os.path.splitext(f.name)
        if ext.lower() == ".rpyc":
            with st.spinner(f"Decompile {f.name}..."):
                content, err = decompile_rpyc(raw, f.name)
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
