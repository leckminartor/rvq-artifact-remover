"""RVQ Artifact Remover - Gradio desktop app."""

import os
import tempfile
import threading
import time

import gradio as gr
import librosa.display
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

# Gradio's BrotliMiddleware is incompatible with the installed starlette, and
# some asset responses are sent with a Content-Length that is too small
# (uvicorn/h11: "Too much data for declared Content-Length"). We strip the
# Content-Length header so responses use chunked transfer encoding instead.
try:
    from gradio import routes as _gr_routes

    class _StripContentLength:
        def __init__(self, app, **kwargs):
            self._app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                return await self._app(scope, receive, send)

            async def _send(message):
                if message["type"] == "http.response.start":
                    message["headers"] = [
                        (k, v) for (k, v) in message.get("headers", [])
                        if k.lower() != b"content-length"
                    ]
                await send(message)

            await self._app(scope, receive, _send)

    _gr_routes.BrotliMiddleware = _StripContentLength
except Exception:
    pass

from . import __version__
from .engine import analyze, detect_comb_freq, load_audio, process, save_audio

OUT_DIR = os.path.join(os.getcwd(), "output")
os.makedirs(OUT_DIR, exist_ok=True)

_RUN = {"cancel": False}
_HISTORY = []
_RUN_COUNTER = {"n": 0}


def next_audio_key():
    _RUN_COUNTER["n"] += 1
    return f"audio-out-{_RUN_COUNTER['n']}"

TITLE = "RVQ Artifact Remover"
AUTHOR = "Klaus Perner (DJ LECK)"
GITHUB_URL = "https://github.com/leckminartor/rvq-artifact-remover"
DONATE_URL = "https://paypal.me/klausminator"
SUBTITLE = (
    "Offline deep-processing for neural-codec quantization residuals "
    "(EnCodec / SoundStream / DAC). Cancels codec frame-rate comb modulation, "
    "unfreezes static quantization-noise bins, restores transients and tames "
    "the artificial air band."
)


def _neural_device_line():
    try:
        import torch
        if torch.cuda.is_available():
            name = torch.cuda.get_device_name(0)
            return f"GPU neural stage: **CUDA - {name}**"
        return "Neural stage device: **CPU** (torch without CUDA - DSP stages unaffected)"
    except Exception:
        return "Neural stage device: **CPU** (torch not installed)"


def _spectrogram_ax(ax, y_mono, sr, title):
    S = np.abs(librosa.stft(y_mono, n_fft=4096, hop_length=1024))
    Sdb = librosa.amplitude_to_db(S, ref=np.max)
    librosa.display.specshow(Sdb, sr=sr, hop_length=1024,
                             x_axis="time", y_axis="hz", ax=ax, cmap="magma")
    ax.set_title(title)
    ax.set_ylim(0, min(sr // 2, 20000))


def run_analysis(path, hf_start):
    comb_update = gr.update()
    if not path:
        return None, "Upload an audio file first.", comb_update
    y, sr = load_audio(path)
    metrics, aux = analyze(y, sr, hf_start=float(hf_start))
    mono = y.mean(axis=0)

    fig, axes = plt.subplots(2, 1, figsize=(10, 7), sharex=True)
    _spectrogram_ax(axes[0], mono, sr, "Spectrogram (original)")
    S = np.abs(librosa.stft(mono, n_fft=4096, hop_length=1024))
    Sdb = librosa.amplitude_to_db(S, ref=np.max)
    ax2 = axes[1]
    librosa.display.specshow(Sdb, sr=sr, hop_length=1024,
                             x_axis="time", y_axis="hz", ax=ax2, cmap="magma")
    overlay = np.repeat(aux["frozen"].astype(float)[:, None], Sdb.shape[1], axis=1)
    ax2.contourf(np.linspace(0, len(mono) / sr, Sdb.shape[1]), aux["freqs"],
                 np.ma.masked_less(overlay, 0.5), levels=[0.5, 1.5],
                 colors=["#00e5ff"], alpha=0.35)
    ax2.set_title("Detected frozen quantization-noise bins (cyan)")
    ax2.set_ylim(0, min(sr // 2, 20000))
    fig.tight_layout()

    report = (
        f"Frozen noise energy share (HF): {metrics['frozen_band_pct']*100:.1f}%\n"
        f"Metallic flatness score (HF):   {metrics['metallic_flatness']:.3f}\n"
        f"Codec comb depth @75 Hz:        {metrics['comb_score']:.3f}\n"
        f"Musical energy edge:            {metrics['energy_edge_hz']:.0f} Hz\n"
        f"HF noise floor:                 {metrics['hf_noise_floor_db']:.1f} dB"
    )
    det = detect_comb_freq(y, sr, hf_start=float(hf_start))
    if det:
        top = ", ".join(f"{f:.1f} Hz (depth {d:.3f})" for f, d in det[:3])
        report += (
            "\n\nDetected codec frame rate candidates:\n  " + top
        )
        top_f, top_d = det[0]
        if top_d >= 0.05:
            comb_update = gr.update(value=float(top_f))
            report += (
                f"\n'Codec frame rate' automatically set to {top_f:.1f} Hz."
            )
        else:
            report += (
                "\nNo clear codec comb found - 'Codec frame rate' left "
                "unchanged. Consider disabling the comb stage."
            )
    return fig, report, comb_update


def _mode_suffix(use_comb, use_unfreeze, use_echo_guard, use_transient,
                 use_demi, use_bandlimit, neural_on, model_name):
    letters = ""
    if use_comb:
        letters += "c"
    if use_unfreeze:
        letters += "u"
    if use_echo_guard:
        letters += "e"
    if use_transient:
        letters += "t"
    if use_demi:
        letters += "d"
    if use_bandlimit:
        letters += "b"
    if neural_on:
        letters += "-ai" + ("-ft" if model_name == "htdemucs_ft" else "")
    return letters or "none"


def run_processing(path, strength, hf_start, comb_freq, neural_on, model_name,
                   residual_pct, use_comb, use_unfreeze, use_transient,
                   use_bandlimit, use_echo_guard, use_demi):
    history_text = "\n".join(_HISTORY)
    audio_key = next_audio_key()
    reset_player = gr.update(value=None, key=audio_key)
    buttons_off = (gr.update(interactive=False), gr.update(interactive=False),
                   gr.update(interactive=True))
    buttons_on = (gr.update(interactive=True), gr.update(interactive=True),
                  gr.update(interactive=False))
    if not path:
        yield reset_player, None, "Upload an audio file first.", history_text, *buttons_on
        return
    _RUN["cancel"] = False
    yield reset_player, None, "Loading audio...", history_text, *buttons_off
    try:
        y, sr = load_audio(path)
    except Exception as exc:
        yield reset_player, None, f"Error loading audio: {exc}", history_text, *buttons_on
        return
    yield reset_player, None, ("Running DSP stages (comb, unfreeze, echo guard, "
                               "transient, de-metal, bandlimit)..."), history_text, *buttons_off

    holder = {"status": "", "done": False, "error": None, "y": None, "rep": None}

    def worker():
        try:
            y_out, rep = process(
                y, sr,
                strength=float(strength) / 100.0,
                hf_start=float(hf_start),
                comb_freq=float(comb_freq),
                use_comb=bool(use_comb),
                use_unfreeze=bool(use_unfreeze),
                use_transient=bool(use_transient),
                use_bandlimit=bool(use_bandlimit),
                use_echo_guard=bool(use_echo_guard),
                use_demi=bool(use_demi),
                cancel_check=lambda: _RUN["cancel"],
                status_cb=lambda m: holder.update(status="DSP - " + m),
            )
            holder["rep"] = rep
            if neural_on:
                from . import neural
                holder["y"] = neural.neural_enhance(
                    y_out, sr,
                    strength=float(strength) / 100.0,
                    hf_start=float(hf_start),
                    comb_freq=float(comb_freq),
                    model_name=model_name,
                    residual_keep=float(residual_pct) / 100.0,
                    status_cb=lambda m: holder.update(status="AI - " + m),
                    cancel_check=lambda: _RUN["cancel"],
                    comb_score=rep["before"]["comb_score"],
                )
            else:
                holder["y"] = y_out
        except Exception as exc:
            holder["error"] = exc
        finally:
            holder["done"] = True

    thread = threading.Thread(target=worker)
    thread.start()
    while not holder["done"]:
        if _RUN["cancel"]:
            yield reset_player, None, "Cancelling - waiting for the current stage to finish...", history_text, *buttons_off
        else:
            yield reset_player, None, holder["status"] or "Processing...", history_text, *buttons_off
        time.sleep(0.5)
    thread.join()

    from .engine import Cancelled
    if holder["error"] is not None:
        if isinstance(holder["error"], Cancelled):
            yield reset_player, None, "Processing cancelled by user.", history_text, *buttons_on
            return
        yield reset_player, None, f"Error: {holder['error']}", history_text, *buttons_on
        return
    y_out = holder["y"]

    base = os.path.splitext(os.path.basename(path))[0]
    safe_base = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in base)
    suffix = _mode_suffix(bool(use_comb), bool(use_unfreeze),
                          bool(use_echo_guard), bool(use_transient),
                          bool(use_demi), bool(use_bandlimit),
                          bool(neural_on), model_name)
    out_path = os.path.join(tempfile.mkdtemp(dir=OUT_DIR),
                            f"{safe_base}_{suffix}_derq.wav")
    save_audio(out_path, y_out, sr)

    fig, axes = plt.subplots(2, 1, figsize=(10, 7), sharex=True)
    _spectrogram_ax(axes[0], y.mean(axis=0), sr, "Before")
    _spectrogram_ax(axes[1], y_out.mean(axis=0), sr, "After (RVQ cleaned)")
    fig.tight_layout()

    if neural_on:
        rep_final, _ = analyze(y_out, sr, hf_start=float(hf_start),
                               comb_freq=float(comb_freq))
    else:
        rep_final = holder["rep"]["after"]
    b, a = holder["rep"]["before"], rep_final
    neural_note = f" (incl. AI stage: {model_name})" if neural_on else ""
    report = (
        "Metric                        Before    After\n"
        f"Frozen noise energy (HF):   {b['frozen_band_pct']*100:8.1f}%  {a['frozen_band_pct']*100:8.1f}%\n"
        f"Metallic flatness:          {b['metallic_flatness']:8.3f}  {a['metallic_flatness']:8.3f}\n"
        f"Comb depth @{float(comb_freq):g} Hz: {b['comb_score']:8.3f}  {a['comb_score']:8.3f}\n"
        f"Energy edge:          {b['energy_edge_hz']:8.0f}Hz {a['energy_edge_hz']:8.0f}Hz"
        f"\n\nPipeline: DSP stages{neural_note}"
        f"\nOutput: {os.path.basename(out_path)}"
    )

    stamp = time.strftime("%H:%M")
    desc = f"strength {float(strength):.0f}%"
    if neural_on:
        desc += f" | AI {model_name} | residual {float(residual_pct):.0f}%"
    _HISTORY.insert(0, f"[{stamp}]  {os.path.basename(out_path)}  |  {desc}")
    del _HISTORY[12:]
    history_text = "\n".join(_HISTORY)
    yield gr.update(value=out_path, key=audio_key), fig, report, history_text, *buttons_on


def cancel_run():
    _RUN["cancel"] = True
    return "Cancelling - waiting for the current stage to finish..."


def clear_output():
    return gr.update(value=None, key=next_audio_key())

APP_CSS = r"""
.gradio-container {
    background: #f3f6fa !important;
    color: #17243b !important;
}
#app-shell {
    max-width: 1380px !important;
    margin: 0 auto !important;
    padding: 24px clamp(12px, 3vw, 34px) 36px !important;
    gap: 16px !important;
}
#hero {
    padding: 0 !important;
    overflow: hidden !important;
    border: 1px solid #243b56 !important;
    border-radius: 18px !important;
    background: #14273d !important;
    box-shadow: 0 12px 30px rgba(21, 40, 63, 0.12) !important;
}
#hero .hero-inner {
    padding: 25px 29px;
    border-left: 4px solid #32b8b2;
}
#hero .hero-topline,
#hero .brand,
#hero .title-line {
    display: flex;
    align-items: center;
}
#hero .hero-topline {
    justify-content: space-between;
    gap: 18px;
}
#hero .brand {
    gap: 14px;
}
#hero .brand-mark {
    display: flex;
    width: 42px;
    height: 42px;
    flex: 0 0 42px;
    align-items: center;
    justify-content: center;
    border: 1px solid rgba(113, 224, 216, 0.32);
    border-radius: 13px;
    background: rgba(50, 184, 178, 0.14);
    color: #8ff0e7;
    font-size: 1.15rem;
    font-weight: 850;
}
#hero .eyebrow {
    margin: 0 0 4px;
    color: #9db1c7;
    font-size: 0.68rem;
    font-weight: 750;
    letter-spacing: 0.14em;
    text-transform: uppercase;
}
#hero .title-line {
    flex-wrap: wrap;
    gap: 10px;
}
#hero h1 {
    margin: 0 !important;
    color: #f7fbff !important;
    font-size: clamp(1.65rem, 3vw, 2.45rem) !important;
    font-weight: 760 !important;
    letter-spacing: -0.045em !important;
    line-height: 1.15 !important;
}
#hero .version-badge {
    padding: 4px 8px;
    border: 1px solid rgba(183, 213, 238, 0.22);
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.06);
    color: #c6d7e7;
    font-size: 0.72rem;
    font-weight: 650;
}
#hero .workflow-badge {
    padding: 9px 12px;
    border: 1px solid rgba(158, 206, 225, 0.2);
    border-radius: 11px;
    background: rgba(5, 17, 30, 0.24);
    color: #bfd7e7;
    font-size: 0.72rem;
    font-weight: 700;
    letter-spacing: 0.04em;
    white-space: nowrap;
}
#hero .hero-description {
    max-width: 880px;
    margin: 16px 0 0 56px;
    color: #bdccdc;
    font-size: 0.9rem;
    line-height: 1.6;
}
#intro-strip {
    margin: -2px 1px 0 !important;
    color: #68788d !important;
    font-size: 0.86rem;
}
#workspace {
    display: grid !important;
    grid-template-columns: minmax(320px, 0.82fr) minmax(0, 1.18fr);
    align-items: start !important;
    gap: 18px !important;
}
#workspace > div {
    width: auto !important;
    min-width: 0 !important;
    max-width: none !important;
    flex: initial !important;
}
.surface {
    min-width: 0 !important;
    padding: 21px !important;
    border: 1px solid #dce5ef !important;
    border-radius: 17px !important;
    background: #ffffff !important;
    box-shadow: 0 7px 22px rgba(22, 43, 68, 0.045) !important;
}
.panel-heading {
    display: flex;
    align-items: flex-start;
    gap: 11px;
    margin: 0 0 16px;
}
.panel-heading h2 {
    margin: 0 !important;
    color: #1b2c42 !important;
    font-size: 1.08rem !important;
    font-weight: 740 !important;
    letter-spacing: -0.02em;
}
.panel-heading p {
    margin: 3px 0 0 !important;
    color: #728198 !important;
    font-size: 0.8rem;
    line-height: 1.45;
}
.step-number {
    display: inline-flex;
    width: 29px;
    height: 29px;
    flex: 0 0 29px;
    align-items: center;
    justify-content: center;
    border-radius: 9px;
    background: #eaf7f6;
    color: #087e79;
    font-size: 0.72rem;
    font-weight: 800;
}
#workspace label {
    color: #29394e;
    font-weight: 620;
}
#source-audio,
#output-audio {
    overflow: hidden;
    border: 1px solid #e1e8f0 !important;
    border-radius: 13px !important;
    background: #fbfcfe !important;
}
#slider-row {
    gap: 10px !important;
}
#settings-accordion,
#ai-accordion,
#compare-accordion,
#analysis-accordion,
#history-accordion {
    overflow: hidden;
    border: 1px solid #e1e8f0 !important;
    border-radius: 13px !important;
    background: #fbfcfe !important;
}
#settings-accordion > div,
#ai-accordion > div,
#compare-accordion > div,
#analysis-accordion > div,
#history-accordion > div {
    padding-right: 13px;
    padding-left: 13px;
}
.small-note {
    color: #718096 !important;
    font-size: 0.8rem !important;
    line-height: 1.5 !important;
}
.device-note {
    padding: 8px 10px;
    border-radius: 9px;
    background: #f1f6fa;
    color: #52647b !important;
    font-size: 0.8rem !important;
}
#process-btn,
#cancel-btn,
#analyze-btn {
    width: 100% !important;
}
#process-btn button,
#cancel-btn button,
#analyze-btn button {
    min-height: 44px !important;
    border-radius: 10px !important;
    font-weight: 700 !important;
}
#process-btn button {
    box-shadow: 0 5px 12px rgba(8, 126, 121, 0.16) !important;
}
#cancel-btn button {
    border-color: #ecd9d9 !important;
    background: #fff9f9 !important;
    color: #914a4a !important;
}
#report-box textarea,
#analysis-report textarea,
#history-box textarea {
    border-radius: 10px !important;
    background: #f8fafc !important;
    color: #2b3b50 !important;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace !important;
    font-size: 0.82rem !important;
    line-height: 1.6 !important;
}
#app-footer {
    padding: 12px 2px 0;
    border-top: 1px solid #dce5ef;
    color: #718096;
    font-size: 0.8rem;
}
#app-footer a {
    color: #087e79;
    font-weight: 650;
    text-decoration: none;
}
#app-footer a:hover {
    text-decoration: underline;
}
@media (max-width: 900px) {
    #workspace {
        grid-template-columns: minmax(0, 1fr);
    }
}
@media (max-width: 560px) {
    #app-shell {
        padding: 12px 10px 26px !important;
        gap: 12px !important;
    }
    #hero .hero-inner {
        padding: 19px 17px;
    }
    #hero .hero-topline {
        align-items: flex-start;
        flex-direction: column;
    }
    #hero .hero-description {
        margin: 13px 0 0;
    }
    #workspace .surface {
        padding: 15px !important;
    }
    #slider-row {
        display: grid !important;
        grid-template-columns: minmax(0, 1fr);
    }
}
"""

APP_THEME = gr.themes.Soft(
    primary_hue="cyan",
    secondary_hue="blue",
    neutral_hue="slate",
)


def build():
    with gr.Blocks(
        title=f"{TITLE} v{__version__}",
        fill_width=True,
    ) as demo:
        with gr.Column(elem_id="app-shell"):
            gr.HTML(
                f"""
                <header class="hero-inner">
                    <div class="hero-topline">
                        <div class="brand">
                            <div class="brand-mark">R</div>
                            <div>
                                <p class="eyebrow">Audio restoration workspace</p>
                                <div class="title-line">
                                    <h1>{TITLE}</h1>
                                    <span class="version-badge">v{__version__}</span>
                                </div>
                            </div>
                        </div>
                        <div class="workflow-badge">DSP CLEANUP &nbsp;·&nbsp; AI OPTIONAL</div>
                    </div>
                    <p class="hero-description">{SUBTITLE}</p>
                </header>
                """,
                elem_id="hero",
            )
            gr.Markdown(
                "Your original file stays untouched. Each cleanup starts from the source audio.",
                elem_id="intro-strip",
            )
            with gr.Row(elem_id="workspace", equal_height=False):
                with gr.Column(
                    scale=5,
                    min_width=320,
                    elem_classes=["surface", "source-panel"],
                ):
                    gr.HTML(
                        "<div class='panel-heading'>"
                        "<span class='step-number'>01</span>"
                        "<div><h2>Source &amp; settings</h2>"
                        "<p>Load a track and choose how it should be treated.</p></div>"
                        "</div>"
                    )
                    audio_in = gr.Audio(
                        label="Source audio",
                        type="filepath",
                        elem_id="source-audio",
                    )
                    with gr.Row(elem_id="slider-row"):
                        strength = gr.Slider(
                            0,
                            100,
                            value=60,
                            step=5,
                            label="Strength",
                        )
                        hf_start = gr.Slider(
                            2000,
                            8000,
                            value=4000,
                            step=500,
                            label="Artifact band start (Hz)",
                        )
                    comb_freq = gr.Number(
                        value=75.0,
                        precision=1,
                        label="Codec frame rate (Hz) · 75 EnCodec / 50 SoundStream",
                    )
                    with gr.Accordion(
                        "DSP stages · all enabled by default",
                        open=False,
                        elem_id="settings-accordion",
                    ):
                        gr.Markdown(
                            "Turn off individual stages when they do not suit the material.",
                            elem_classes="small-note",
                        )
                        with gr.Row():
                            with gr.Column():
                                use_comb = gr.Checkbox(
                                    value=True,
                                    label="Comb-ripple suppression",
                                )
                                use_unfreeze = gr.Checkbox(
                                    value=True,
                                    label="Frozen-noise cleanup",
                                )
                                use_echo_guard = gr.Checkbox(
                                    value=True,
                                    label="Pre-echo guard",
                                )
                            with gr.Column():
                                use_transient = gr.Checkbox(
                                    value=True,
                                    label="Transient restoration",
                                )
                                use_demi = gr.Checkbox(
                                    value=True,
                                    label="De-metal adaptive gate",
                                )
                                use_bandlimit = gr.Checkbox(
                                    value=True,
                                    label="Air-band roll-off",
                                )
                    with gr.Accordion(
                        "Optional AI neural stage",
                        open=False,
                        elem_id="ai-accordion",
                    ):
                        gr.Markdown(
                            "Demucs can improve final renders, but needs the optional "
                            "torch, torchaudio, and demucs packages.",
                            elem_classes="small-note",
                        )
                        neural_on = gr.Checkbox(
                            value=False,
                            label="Enable Demucs restoration",
                        )
                        gr.Markdown(
                            _neural_device_line(),
                            elem_classes="device-note",
                        )
                        model_name = gr.Dropdown(
                            choices=["htdemucs", "htdemucs_ft"],
                            value="htdemucs",
                            label="Model · htdemucs faster / htdemucs_ft higher quality",
                        )
                        residual_pct = gr.Slider(
                            0,
                            100,
                            value=30,
                            step=5,
                            label="Residual retention (%)",
                        )
                    btn_process = gr.Button(
                        "Clean audio",
                        variant="primary",
                        elem_id="process-btn",
                    )
                    btn_cancel = gr.Button(
                        "Cancel processing",
                        variant="stop",
                        interactive=False,
                        elem_id="cancel-btn",
                    )
                with gr.Column(
                    scale=7,
                    min_width=420,
                    elem_classes=["surface", "result-panel"],
                ):
                    gr.HTML(
                        "<div class='panel-heading'>"
                        "<span class='step-number'>02</span>"
                        "<div><h2>Cleaned result</h2>"
                        "<p>Listen to the render and check the before-and-after metrics.</p></div>"
                        "</div>"
                    )
                    audio_out = gr.Audio(
                        label="Processed audio",
                        type="filepath",
                        elem_id="output-audio",
                    )
                    process_report = gr.Textbox(
                        label="Processing report",
                        value="Run a cleanup to see the metrics here.",
                        lines=6,
                        interactive=False,
                        elem_id="report-box",
                    )
                    with gr.Accordion(
                        "Before / after spectrogram",
                        open=False,
                        elem_id="compare-accordion",
                    ):
                        compare_plot = gr.Plot(label="")
            with gr.Accordion(
                "Inspect source artifacts",
                open=False,
                elem_id="analysis-accordion",
            ):
                gr.Markdown(
                    "Run a separate analysis to inspect detected codec artifacts. "
                    "It is informational and does not change the cleanup settings.",
                    elem_classes="small-note",
                )
                btn_analyze = gr.Button(
                    "Analyze source",
                    variant="secondary",
                    elem_id="analyze-btn",
                )
                analysis_report = gr.Textbox(
                    label="Artifact report",
                    value="Analyze a source track to see the detected artifacts here.",
                    lines=5,
                    interactive=False,
                    elem_id="analysis-report",
                )
                analysis_plot = gr.Plot(label="Input spectrogram")
            with gr.Accordion(
                "Recent processing runs",
                open=False,
                elem_id="history-accordion",
            ):
                history_box = gr.Textbox(
                    label="Newest first · up to 12 runs",
                    value="Your recent runs will appear here.",
                    lines=6,
                    interactive=False,
                    elem_id="history-box",
                )

            btn_analyze.click(
                run_analysis,
                inputs=[audio_in, hf_start],
                outputs=[analysis_plot, analysis_report, comb_freq],
            )
            btn_process.click(
                js=(
                    "() => { "
                    "const reset = (root) => { "
                    "root.querySelectorAll('audio, video').forEach((a) => { "
                    "try { a.pause(); a.currentTime = 0; } catch (e) {} "
                    "}); "
                    "root.querySelectorAll('*').forEach((el) => { "
                    "if (el.shadowRoot) reset(el.shadowRoot); "
                    "}); "
                    "}; "
                    "reset(document); "
                    "}"
                ),
            )
            btn_process.click(
                run_processing,
                inputs=[
                    audio_in,
                    strength,
                    hf_start,
                    comb_freq,
                    neural_on,
                    model_name,
                    residual_pct,
                    use_comb,
                    use_unfreeze,
                    use_transient,
                    use_bandlimit,
                    use_echo_guard,
                    use_demi,
                ],
                outputs=[
                    audio_out,
                    compare_plot,
                    process_report,
                    history_box,
                    btn_process,
                    btn_analyze,
                    btn_cancel,
                ],
            )
            btn_cancel.click(cancel_run, outputs=[process_report])
            gr.HTML(
                f"<footer>v{__version__} · by <b>{AUTHOR}</b> · "
                f"<a href='{GITHUB_URL}' target='_blank' rel='noopener'>GitHub</a> · "
                f"<a href='{DONATE_URL}' target='_blank' rel='noopener'>Support</a></footer>",
                elem_id="app-footer",
            )
    return demo


def launch():
    build().launch(inbrowser=True, theme=APP_THEME, css=APP_CSS)


if __name__ == "__main__":
    launch()
