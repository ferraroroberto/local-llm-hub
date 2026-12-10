# Local LLM + ASR Efficient Frontier — Results

Run date 2026-12-10, scoped to the image generation role. RTX 5060 Ti 16 GB, Ryzen 7 7800X3D, 128 GB DDR5, Windows 11.

## 0. Verdict

| role | incumbent | verdict | best alternative | gap | reason |
|------|-----------|---------|-------------------|-----|--------|
| `agentic_light` | `qwen35_4b_nothink` (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) | — | Carried from 2026-11-27, not re-researched. Qwen4-Max launched 2026-11-16 but is API-only, closed-weight — a reversal from Qwen 3.8-Max's open release. Alibaba promises smaller open-weight Qwen4 tiers "soon" with no size or date. No shippable 4B-class challenger this window |
| `agentic_heavy` | `gemma4_26b` (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B | tie (≤3%) | Carried from 2026-11-27, not re-researched. Tie persists, twelfth consecutive run. Mistral Large 4's license reseller/MaaS-hosting carve-out independently confirmed this window — doesn't change the hardware-fit verdict (still 1.8-3.9x over budget). Two new entrants sourced and dropped: Hermes 4.3 36B (English-only per its own model card — disqualified on the 25%-weighted multilingual axis) and Tencent Hy4 Flash (220B/12B active, oversized) |
| `audio_transcribe` | `parakeet` (Parakeet Ultra, Mac ANE) + whisper fallback | watch | Nemotron 3.5 ASR Streaming Multilingual (decode-time vocabulary biasing confirmed shipped 2026-09-10, untested locally) | — | Carried from 2026-11-27, not re-researched. Parakeet TDT's own vocabulary path is confirmed unchanged (swap-only CTC rescoring) through FluidAudio's newest release, v0.18.4 (19 Nov) — verified directly against the dated GitHub releases list. But a different FluidAudio-servable model, Nemotron ASR Streaming Multilingual, is confirmed to have gained genuine decode-time, insertion-capable vocabulary biasing on 2026-08-19 (PR #866, shipped v0.15.7) — satisfying the literal second clause of issue #401's re-open trigger. Never re-measured against this project's own jargon corpus, so verdict moves from `keep` to `watch` rather than jumping to an upgrade |
| `audio_translate` | `whisper_translate` (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B MoE | — | Carried from 2026-11-27, not re-researched. No change. The 2026-11-07 pre-flight test (#920/PR #990) still stands: Canary-1b-v2 beats whisper_translate on speed/reliability but loses to the two-stage default on BLEU. No spontaneous-dictation benchmark data has appeared anywhere since |
| `image_generation` | `flux2_klein` (default) + `flux1_local` (counts, 4K) | watch | FLUX 3 Image Klein | +202 Elo alt (published, vs klein 4B) | Published evidence only. Upgrade needs a local benchmark, which waits on the owner's OK to download 10.69 GB and a ComfyUI bump |

**Diff vs. previous run (2026-11-27):** a new `image_generation` role enters as `watch` (FLUX 3 Image Klein far ahead of both FLUX incumbents on published preference scores, not yet tested here); the four LLM and ASR rows are carried over unchanged and were not re-researched.

---

## 1. Objective

For image generation: is any open-weight model now better than the two FLUX rows on the same card, under a licence that allows everyday personal use?

---

## 2. System & workloads

Same box as every run. Image requirements: fits 16 GB at fp8, int8 or GGUF (text encoder and transformer may take turns), runs on the ComfyUI path, licence allows personal use. Judged on text rendering, counting and spatial prompts, 16:9 high resolution and seconds per image. The incumbents are `flux2_klein` (FLUX.2 [klein] 4B, the default) and `flux1_local` (FLUX.1 [dev], for exact counts and 4K); `gemini_image` is a subscription path and out of scope.

---

## 3. Methodology

1. Quality: the [Artificial Analysis open-weights text-to-image leaderboard](https://artificialanalysis.ai/image/leaderboard/text-to-image/open-weights) (v2.1, pairwise human preference Elo), read 2026-12-10. One overall board; no per-category score was retrievable.
2. Weights, file sizes, licences and gating: the Hugging Face API and the licence files or model cards, 2026-12-10.
3. ComfyUI support: the ComfyUI release notes and tutorial pages, against the pinned `v0.31.0` in `scripts/install_comfyui.py`.
4. Speed and prompt behaviour: third-party measurements, cited per row. Nothing was downloaded or run on this box.

---

## 4. How to read the chart

The scatter above the image panel is the LLM frontier and is carried over. The image panel is a table: there is no measured speed on this box for any challenger, so no image frontier is drawn.

### Worked memory example

FLUX 3 Image Klein int8: 5.83 GB transformer + 4.86 GB text encoder + 0.34 GB VAE = 11.03 GB on disk, under 16 GB. A third-party run on a 5060 Ti measured 11.7 GB peak without the prompt upsampler and 15.6 GB with it.

---

## 5. Results — shortlist by tier

Not researched in this run: see the [2026-11-27 report](../2026-11-27/report.md).

### Image generation

Download sizes are transformer + text encoder + VAE, in GB.

| model | params | files (GB) | speed on a 16 GB card (published) | Elo | license | ComfyUI | outcome |
|-------|--------|------------|-----------------------------------|-----|---------|---------|---------|
| FLUX.2 [klein] 4B *(incumbent, default)* | 4B | on disk | ~14 s at 1024² (measured here, 2026-08) | 836 | Apache 2.0 | v0.31.0 works | incumbent |
| FLUX.1 [dev] *(incumbent)* | 12B | on disk | ~42 s at 1024² (measured here, 2026-08) | 811 | FLUX.1 non-commercial | v0.31.0 works | incumbent |
| FLUX 3 Image Klein | 5.6B | 5.83 + 4.86 + 0.34 (int8) | 6.0 s at 1024² warm, 12.2 s with upsampler, 40 s at 2048² ([5060 Ti](https://computingforgeeks.com/flux-3-klein-comfyui/)) | 1038 | [FLUX Kommunity](https://huggingface.co/black-forest-labs/flux-3-image-klein): non-commercial, plus commercial outputs under US$5M revenue; gated download | needs v0.41.0+ | **benchmark first** |
| Ming-Image-0.2-Design | 6B | 6.18 + 12.81 + 0.25 (int8 + w4a8) | ~16.5 s warm on a 4060 Ti, about 16.5 GB peak ([community](https://huggingface.co/takato0725/Ming-Image-0.2-workflow)) | 1094 | MIT | needs v0.38.0+ | second challenger |
| H3-Image | not checked | 12.54 + 15.69 + 1.17 (nvfp4) | not checked | 1066 | [MiniMax H3 community](https://huggingface.co/MiniMaxAI/MiniMax-H3-Image): excludes the EU, UK, South Korea and USA | v0.45.0+ | dropped: licence territory |
| Qwen-Image-2.1 | not checked | 7.26 + 6.31 + 0.68 (int8 + w4a8) | ~18.5 s at 1024², 25 steps (5060 Ti, [community](https://github.com/quitedob/qwenimage2.1)) | 1046 | [Qwen Research](https://huggingface.co/Qwen/Qwen-Image-2.1): research or evaluation only | v0.37.0+ | dropped: licence |
| Fibo 2.0 | not checked | 8.41 + 4.86 + 0.34 (int8) | not checked | 1035 | CC BY-NC 4.0 | not checked | dropped: ties FLUX 3 Klein, larger, non-commercial |
| Ideogram 4.0 | not checked | 9.59 + 9.35 + 0.34 (4.6-dev int8) | not checked | 1001–1023 (4.0) | Ideogram non-commercial; gated | v0.48.0+ for 4.6 | dropped: scores below FLUX 3 Klein with larger files; no score for 4.6-dev |
| Z-Image-Turbo | 6B | 6.20 + 3.48 + 0.34 (int8 + fp4) | not checked | 935 | Apache 2.0 | v0.31.0+ not verified | dropped: dominated by FLUX 3 Klein on quality |
| FLUX.2 [klein] 9B | 9B | not checked | not checked | 930 | FLUX non-commercial | not checked | dropped: lower score than every challenger above |
| Krea 2 Turbo | 12B | 12.90 + 5.24 + 0.25 (fp8) | not checked | not listed | Krea 2 community | v0.26.0+ | dropped: no score on the board used |

**Prompt behaviour (third-party, none measured here).**

- Text: a [428-render test](https://stuubzzz.studio/blog/flux-3-klein-vs-qwen-image-2-1-comfyui/) (RTX 5090) found FLUX 3 Klein ahead of Qwen-Image 2.1 on short text and layouts. Ming-Image garbles unspecified small text on short prompts without its prompt enhancer ([hands-on](https://agihunt.info/p/1a22ffc43f36bf844f3ff5395fb)).
- Counting: the results disagree. A [118-prompt test](https://hausmer.com/posts/flux-3-klein-vs-qwen-image/) scored FLUX 3 Klein 1.00 on counts with its prompt enhancer, against 0.90 for Qwen Turbo; the 428-render test saw it draw six apples when asked for seven, on both seeds. This is the weakness that keeps `flux1_local` here, so only a local run settles it.
- 16:9 high resolution: FLUX 3 Klein renders 4K natively ([BFL](https://bfl.ai/blog/flux-3-image-klein), vendor claim); on a 5090 the 428-render test took 76 to 89 s per native 4K image. Not measured on 16 GB.

**Why FLUX 3 Klein first and not the higher-scoring Ming-Image:** it is the direct successor to the default row, its files are 11 GB against 19 GB, it leaves headroom on the card, and Ming-Image is tuned for visual design. Ming-Image is the one to add if FLUX 3 Klein disappoints on text.

---

## 6. Concurrency plan

Not researched in this run: see the [2026-11-27 report](../2026-11-27/report.md). An image row is on demand and one at a time, which the challenger does not change.

---

## 7. Audio (ASR) annex — workloads F, G, H

Not researched in this run: see the [2026-11-27 report](../2026-11-27/report.md).

---

## 8. Progression

Cumulative run-over-run history — one row per role per run; this table only grows.

| run date | role | incumbent | verdict | best alternative |
|----------|------|-----------|---------|-------------------|
| 2026-05-10 | agentic_light | gemma4_e4b (gemma4-e4b-it) | upgrade | Qwen 3.5 4B |
| 2026-05-10 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-05-10 | audio_transcribe | whisper (large-v3-turbo) | runtime_upgrade | faster-whisper Turbo |
| 2026-05-10 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-07-12 | agentic_light | qwen35_4b (qwen3.5-4b) | keep | Gemma 3 4B (Catalan niche) |
| 2026-07-12 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-07-12 | audio_transcribe | whisper (large-v3-turbo) | runtime_upgrade | faster-whisper Turbo |
| 2026-07-12 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-07-24 | agentic_light | qwen35_4b (qwen3.5-4b) | keep | Gemma 3 4B (Catalan niche) |
| 2026-07-24 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-07-24 | audio_transcribe | parakeet (parakeet-tdt-0.6b-v3) + whisper fallback | runtime_upgrade | parakeet + FluidAudio CustomVocabularyContext |
| 2026-07-24 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-08-06 | agentic_light | qwen35_4b (qwen3.5-4b) | keep | Gemma 3 4B (Catalan niche) |
| 2026-08-06 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-08-06 | audio_transcribe | parakeet (parakeet-tdt-0.6b-v3) + whisper fallback | watch | — (FluidAudio fix disproven #401) |
| 2026-08-06 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-08-20 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-08-20 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-08-20 | audio_transcribe | parakeet (parakeet-tdt-0.6b-v3) + whisper fallback | watch | — (no domain-tested alternative) |
| 2026-08-20 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-09-03 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-09-03 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-09-03 | audio_transcribe | parakeet (parakeet-tdt-0.6b-v3) + whisper fallback | watch | Granite Speech 4.1 2B (candidate, untested) |
| 2026-09-03 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-09-17 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-09-17 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-09-17 | audio_transcribe | parakeet (parakeet-tdt-0.6b-v3) + whisper fallback | watch | Nemotron 3.5 ASR Streaming (FluidAudio v0.15.7 decode-time biasing, candidate, untested) |
| 2026-09-17 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-10-01 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-10-01 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-10-01 | audio_transcribe | parakeet (parakeet-tdt-0.6b-v3) + whisper fallback | runtime_upgrade | Parakeet Ultra (FluidAudio v0.17.3, same speed, better WER, verified) |
| 2026-10-01 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-10-15 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-10-15 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-10-15 | audio_transcribe | parakeet (Parakeet Ultra, Mac ANE) + whisper fallback | keep | Nemotron 3.5 ASR Streaming / Granite Speech 4.1 2B (jargon axis, untested) |
| 2026-10-15 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B |
| 2026-10-29 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-10-29 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-10-29 | audio_transcribe | parakeet (Parakeet Ultra, Mac ANE) + whisper fallback | keep | Cohere Transcribe / Nemotron Unified ASR / Nemotron 3.5 Transcribe Lite (all untested, new this run) |
| 2026-10-29 | audio_translate | whisper_translate (whisper-medium) | upgrade | Canary-1b-v2 (NVIDIA, via FluidAudio ANE v0.18.0, pending local test) |
| 2026-11-12 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-11-12 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-11-12 | audio_transcribe | parakeet (Parakeet Ultra, Mac ANE) + whisper fallback | keep | Cohere Transcribe / Nemotron Unified ASR / Nemotron 3.5 Transcribe Lite (still untested) |
| 2026-11-12 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B (Canary-1b-v2 pre-flight-tested 2026-11-07, #920/PR #990 — beats whisper_translate, loses to two-stage, no swap) |
| 2026-11-27 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-11-27 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-11-27 | audio_transcribe | parakeet (Parakeet Ultra, Mac ANE) + whisper fallback | watch | Nemotron 3.5 ASR Streaming Multilingual (decode-time vocabulary biasing confirmed shipped 2026-09-10, satisfies #401's re-open trigger's second clause, untested locally) |
| 2026-11-27 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B (no new data since the 2026-11-07 pre-flight) |

Reading the progression: twelve consecutive runs now (2026-05-10 through 2026-11-27) have kept `agentic_heavy` on the Gemma 4 26B / Qwen 3.6 35B-A3B tie despite fourteen genuinely new entrants across that span — every one dominated by architecture, size/fit, license, or unverified speed/quality. `agentic_light` has been unchanged in substance since 2026-05-10 across thirteen runs. `audio_translate` has held `watch` for eleven of the last twelve runs (the one exception, 2026-10-29's `upgrade`, closed out with a local test rather than a swap). `audio_transcribe` moves to `watch` this run for a reason distinct from every prior `watch` cycle on this role — not a generic untested candidate, but a specific, dated, verified capability gap: a FluidAudio-servable model already has the mechanism issue #401 needs, and nobody has pointed it at the actual jargon corpus yet.
| 2026-12-10 | image_generation | flux2_klein (flux2-klein-4b) | watch | FLUX 3 Image Klein |

---

## 9. Open questions / uncertainty

- No challenger has run on this box: counts, spatial relations, rendered text, 4K and seconds per image are all published figures.
- A local run through the hub needs ComfyUI raised from `v0.31.0` to at least `v0.41.0`, which also moves the two incumbent rows, plus a workflow graph and a `config/models.yaml` row for the challenger.
- The FLUX 3 repo's `flux2-vae.safetensors` is 336,211,292 bytes against 336,213,556 on disk: not the same file, and whether the one on disk works for FLUX 3 is untested.
- The Elo board has no per-category score, so its ranking does not say which model counts or spells best.
- Carried LLM and ASR open questions: see the 2026-11-27 report.

---

## 10. Current decisions (live, edited by `/swap-model`)

The decisions below mirror `config/models.yaml` → `roles:` at the time
this section was last updated. `/swap-model` rewrites both this section
and the yaml together, so the two stay in sync.

| Role | Model | Decided | Why |
|---|---|---|---|
| **agentic_light** | `qwen35_4b_nothink` (qwen3.5-4b-nothink) | 2026-05-10 (model); 2026-08-12 (routing default, #489) | Tier A top pick since 2026-05-10 — hybrid Gated DeltaNet + sparse MoE on a 4B base, Q4_K_M ~3 GB, 262k native ctx, 201 languages, Apache 2.0. The role pointer moved to the no-think virtual alias on 2026-08-12 (same underlying weights); the thinking variant stays one alias away as `agentic_light_think`. |
| **agentic_heavy** | `gemma4_26b` (gemma4-26b-a4b-it) | 2026-05-10 | Tier B top pick. 99 t/s, 256k ctx, strong multilingual including Catalan. Tied with Qwen 3.6 35B-A3B (Apache 2.0) — Gemma stays default on Catalan track record. |
| **audio_transcribe** | `parakeet` (Parakeet Ultra, a parakeet-tdt-0.6b-v3 derivative, Mac ANE) with `fallback: [whisper]` | 2026-07-22 (role primary, #350); 2026-10-02 (checkpoint → Ultra, #640) | A speed-over-accuracy trade with known regressions (dropped wake phrase, jargon mangling; #401 stays open). This run (2026-11-27) found a dated, verified lead worth a local test — Nemotron ASR Streaming Multilingual's decode-time vocabulary biasing (§7.1) — but no swap: untested against the actual jargon corpus. |
| **audio_translate** | `whisper_translate` (whisper-medium, lazy CPU) | 2026-05-10 | Still the configured default — the local pre-flight test (#920/PR #990, 2026-11-07) found Canary-1b-v2 beats this specific model but loses to the two-stage default, and no hub-side Canary server is planned. No swap. |

---

*Generated by the `/frontier-refresh` skill (`.claude/skills/frontier-refresh/SKILL.md`), which owns the research brief and this report's output contract. This is the November 27, 2026 snapshot.*
