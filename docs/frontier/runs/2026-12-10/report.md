# Local LLM + ASR Efficient Frontier — Results

Run date 2026-12-10. RTX 5060 Ti 16 GB, Ryzen 7 7800X3D, 128 GB DDR5, Windows 11.

## 0. Verdict

| role | incumbent | verdict | best alternative | gap | reason |
|------|-----------|---------|-------------------|-----|--------|
| `agentic_light` | `qwen35_4b_nothink` (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) | — | No qualifying 4B-class challenger. Alibaba's Qwen4 launch (2026-12-03/04) shipped only the 35B-A3B tier; its own model card still says smaller open-weight tiers are "on its way" with no size or date. Undated community chatter (Nanbeige4.2-3B, Spark-X2.5-4B, Ling-3.0-tiny) claims small-model wins but has no independent benchmark — not sourceable yet |
| `agentic_heavy` | `gemma4_26b` (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B | tie (≤3%) | Thirteenth consecutive tie. New entrant Qwen4-35B-A3B (Apache 2.0, shipped 2026-12-03/04) sourced and dropped: ~56.8B stored params needing heavy CPU offload (35-37GB Q4_K_M vs Gemma's 13.4GB fully GPU-resident), a reported mixed-language token-insertion bug with no confirmed Spanish/Catalan coverage, and coding-only published benchmarks (0% weight here) |
| `audio_transcribe` | `parakeet` (Parakeet Ultra, Mac ANE) + whisper fallback | watch | Nemotron 3.5 ASR Streaming Multilingual (decode-time vocabulary biasing, untested locally) | — | Carries forward unchanged. No one has run Nemotron ASR Streaming against a jargon/wake-phrase corpus since 2026-11-27. FluidAudio's own docs confirm boosting exists generically, but an NVIDIA forum thread (Aug 2026) reports the *hosted* multilingual endpoint hardcoded to English with no confirmed fix — a caveat, not a verdict change. No FluidAudio release past v0.18.4 (19 Nov) confirmed |
| `audio_translate` | `whisper_translate` (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B MoE | — | No change. Canary-1b-v2 still has no spontaneous/dictation benchmark; new detail confirms its ≤15s decode window/seam instability on long-form audio reinforces the known chunking weakness. No hub-servable Canary integration exists or is planned |
| `image_generation` | `flux2_klein` (default) + `flux1_local` (counts, 4K) | watch | FLUX 3 Image Klein | +202 Elo alt (published, vs klein 4B) | Published evidence only, researched 2026-12-10 (see §5). Upgrade needs a local benchmark, which waits on the owner's OK to download 10.69 GB and bump ComfyUI |

**Diff vs. previous run (2026-11-27):** no verdict changes on any of the five roles. Two new entrants were sourced and dropped this run — Qwen4-35B-A3B for `agentic_heavy` (oversized, unconfirmed multilingual coverage, coding-only benchmarks) and Cohere Transcribe 2 for the `audio_transcribe` candidate table (supersedes the already-tracked Cohere Transcribe, still untested on this project's domain corpus) — and `image_generation` carries in unchanged from this same day's dedicated research pass.

---

## 1. Objective

An efficient frontier here means: for each role (agentic fast lane, agentic deep lane, ASR transcribe, ASR translate, image generation), find the open-weight model that is Pareto-optimal on this specific box for this specific workload mix — not a generic leaderboard leader, and never judged on coding ability, which this stack explicitly excludes.

---

## 2. System & workloads

RTX 5060 Ti (16 GB VRAM, Blackwell, FP4-capable), Ryzen 7 7800X3D (8c/16t, 96 MB L3), 128 GB DDR5-3600, 2 TB NVMe + 11 TB HDD, Windows 11 Pro. Primary runtime: llama.cpp/GGUF via this repo's launchers.

Text workloads: (A) fast-lane agentic routing/classification, (B) deep-lane hard agentic reasoning/planning, (C) transcript cleanup/polish (EN/ES/CA), (D) document extraction/summarization, (E) EN↔ES/EN↔CA translation. Audio workloads: (F) EN/ES transcription, (G) ES→EN audio translation, (H) disfluency/filler removal. Image generation: open-weight text-to-image on the ComfyUI path, fitting 16 GB at fp8/int8/GGUF, under a licence allowing everyday personal use.

Quality weights (fixed): agentic/tool-use 0.35, polish/writing 0.25, multilingual/translation 0.25, long-context 0.15. Concurrency assumption: 2-3 models resident at once — an always-hot Tier A model, a Tier B/C model on GPU or partial offload, and an occasional CPU/spill quality model for batch runs.

---

## 3. Methodology

1. **Inputs read:** the 2026-11-27 full report + `frontier.json`, `config/models.yaml` → `roles:`, and `docs/frontier/local-findings.md` (three binding entries on ASR candidates — see §7).
2. **LLM lanes (agentic_light, agentic_heavy):** a dedicated research pass swept the ~2-week window since 2026-11-27 for any new or updated open-weight model in the relevant size classes, checking license, context, quantization fit, and Spanish/Catalan coverage, with coding benchmarks excluded per the brief.
3. **ASR lanes (audio_transcribe, audio_translate):** a dedicated research pass checked for any jargon/wake-phrase-style test of Nemotron ASR Streaming, any new FluidAudio release, any new Canary-1b-v2 data (especially spontaneous/dictation speech), and swept the HF Open ASR Leaderboard and adjacent ASR model families for new entrants.
4. **Image generation:** researched the same day (2026-12-10) in a dedicated pass — the [Artificial Analysis open-weights text-to-image leaderboard](https://artificialanalysis.ai/image/leaderboard/text-to-image/open-weights) (v2.1, pairwise human preference Elo), Hugging Face model cards/licences, and ComfyUI release notes against the pinned `v0.31.0`. Nothing downloaded or run on this box.
5. **Local-findings override applied:** none of this run's candidates match an unresolved `local-findings.md` entry closely enough to trigger a re-open — Canary-1b-v2 and the FluidAudio rescorers remain cited, not re-tested.
6. **Verdicts computed** per the fixed quality weights; honesty rules applied (date-stamping, estimate flags, tie band ≤3%, license surfacing).

---

## 4. How to read the chart

Filled markers are on the Pareto frontier (nothing available at this VRAM class beats them on both speed and quality); hollow markers are dominated. Bubble size is proportional to VRAM at the recommended quantization. Tier A = fast lane (small, fully GPU-resident), Tier B = balanced (fits in 16 GB, the workhorse zone), Tier C = quality (CPU offload, slower but highest accuracy).

**Worked memory-budget example:** Gemma 4 26B-A4B IT (25.2B total parameters, 3.8B active per token, MoE) at IQ4_XS quantization: weights ≈13.4 GB on GPU, plus an 8K-context KV cache adding a few hundred MB more. Direct measurement on this box (co-resident with `qwen35_4b`, 2026-07-23) confirmed ≈13,400 MB total — fits under the 16 GB ceiling with roughly 2.6 GB of headroom. Verdict: fully-in-VRAM.

---

## 5. Results — shortlist by tier

### Tier A — Fast lane

| model | params | quant | VRAM | tok/s | quality | ctx | license | on frontier |
|-------|--------|-------|------|-------|---------|-----|---------|-------------|
| **Qwen 3.5 4B** *(incumbent)* | 4B | Q4_K_M | 3 GB | 110 | 65 | 262k native | Apache 2.0 | yes |
| Gemma 3 4B | 4B | Q4_K_M | 3 GB | 100 | 60 | 128k | Gemma | yes (Catalan niche) |
| Phi-4 Mini | 3.8B | Q4_K_M | 2.5 GB | 120 | 49 | 16k | MIT | yes (EN-only niche) |
| Qwen3 4B (2507) | 4B | Q4_K_M | 3 GB | 100 | 63 | 32k (256k YaRN) | Apache 2.0 | no |
| Llama 3.2 3B | 3B | Q4_K_M | 2 GB | 120 | 43 | 128k | Llama 3.2 | no |
| Granite 4.1 8B | 8B | Q4_K_M | 5 GB | 60 | 64 | 128k | Apache 2.0 | no |

**Dominated, why dropped:** Qwen3 4B (2507) — superseded on context/multilingual/quality by Qwen 3.5 4B. Llama 3.2 3B — unreliable triage per 2026 community testing. Granite 4.1 8B — slower than Qwen 3.5 4B, lower quality than Qwen3.5 9B at similar VRAM.

### Tier B — Balanced

| model | params | quant | VRAM | tok/s | quality | ctx | license | on frontier |
|-------|--------|-------|------|-------|---------|-----|---------|-------------|
| **Gemma 4 26B MoE** *(incumbent)* | 26B/4B active | native W4 | 14 GB | 99 | 83 | 256k | Gemma | yes |
| Qwen 3.6 35B-A3B | 35B/3B active | Q4_K_M | 13.5 GB | 98 | 84 | 262k (1M ext.) | Apache 2.0 | yes (tied) |
| GPT-OSS 20B | 21B/3.6B active | MXFP4 | 12 GB | 100 | 72 | 131k | Apache 2.0 | yes |
| Qwen3.5 9B | 9B | Q4_K_M | 5.5 GB | 80 | 71 | 250k+ | Apache 2.0 | no |
| Gemma 4 12B Unified | 12B | Q4_K_M | 7 GB | 45 | 76 | 256k | Apache 2.0 | no |
| Mistral Small 3.2 | ~22B | Q4_K_M | 13 GB | 30 | 74 | 128k | Apache 2.0 | no |
| Ministral 3 14B | 14B | Q4_K_M | 8.5 GB | 35 | 70 | 256k | Apache 2.0 | no |

**Dominated, why dropped:** Qwen3.5 9B — loses to both MoE leaders on speed and quality. Gemma 4 12B Unified — dominated on both axes; its niche (native audio input) isn't a current-role need. Mistral Small 3.2, Ministral 3 14B — dominated on speed by the MoE alternatives. Gemma 3 12B, Gemma 3 27B, Qwen 3.6 27B, Qwen3.8-27B — dense architectures lose the decode-speed race to the tier-B MoE leaders by 3-4x. **New this run:** Qwen4-35B-A3B — sourced and dropped (see §0).

### Tier C — Quality (CPU offload)

| model | params | quant | VRAM | tok/s | quality | ctx | license | on frontier |
|-------|--------|-------|------|-------|---------|-----|---------|-------------|
| **Qwen3 32B dense** *(incumbent)* | 32B | Q4_K_M | 19.5 GB | 11 | 84 | 128k | Apache 2.0 | yes |

**Dominated, why dropped:** every other Tier C entrant sourced to date (Hermes 4.3 36B — English-only; Hy4 Flash — oversized at ~157 GB; Arete-27B — no quality gain over its already-dominated base; Mistral Large 4 — 1.8-3.9x over the ~144 GB combined budget; GLM-5.3-Flash, Nemotron 3 Super, Qwen3.8-Flash-Next, Nemotron 3.5 Lightning/Bolt, GLM-5.2/5.3, Kimi K3/K3.1 Pro, DeepSeek V4/V4.1, Nemotron 3 Ultra, Muse Spark Open, Ripple-65B Preview — oversized, license-restricted, or unscored for lack of multilingual data).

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

**Two lanes (default):** Qwen 3.5 4B (GPU ~3 GB) + Gemma 4 26B MoE (GPU ~14 GB) — both at full speed, ~17 GB total with minor shared-memory spill handled gracefully on Blackwell. The GPU has been exclusively agentic since the 2026-07-22 audio placement move (#343).

**Qwen 3.6 stack (Apache 2.0 only):** Qwen 3.5 4B + Qwen 3.6 35B-A3B — an all-Apache stack for when license clarity matters (e.g. Macaya Bank work), at speed parity with the default.

**Quality batch:** Qwen 3.5 4B (GPU) + Qwen3 32B dense (GPU + ~3.5 GB CPU spill) — fast lane unaffected, 32B runs ~10-11 t/s for overnight transcript reprocessing.

**Three concurrent:** Qwen 3.5 4B + GPT-OSS 20B (GPU, ~15 GB) + Gemma 3 4B (CPU-only, RAM) — the 7800X3D's 96 MB L3 makes the CPU-side Gemma run ~10 t/s, useful as a Catalan specialist.

An image-generation row is on-demand and one at a time (`flux1_local` or `flux2_klein`), which a challenger model wouldn't change — it would just replace one of the two rows after a local benchmark.

---

## 7. Audio (ASR) annex — workloads F, G, H

### 7.1 Candidates

| model | params | VRAM | RTFx | EN/ES | translate | license | role |
|-------|--------|------|------|-------|-----------|---------|------|
| **Parakeet Ultra** *(incumbent, Mac ANE)* | 0.6B | 2 GB | 126.7x | yes | no | NVIDIA-derivative/MIT | current |
| Whisper Large v3 Turbo *(fallback)* | 809M | 1.6 GB | 40x Windows / 19.3x gaming | yes | no | MIT | fallback |
| **Canary-1b-v2** (NVIDIA, FluidAudio ANE) | 1B | 2.2 GB | 8.3 median (measured) | yes | yes | CC-BY-4.0 | tested-no-swap |
| **Whisper Large v3 (medium)** *(audio_translate incumbent)* | — | 0 (CPU) | n/a | yes | yes | MIT | current |
| Nemotron 3.5 ASR Streaming Multilingual | 0.6B | 2 GB | TBD (domain) | yes | no | OpenMDW-1.1 | priority watch |
| Nemotron Unified ASR 0.6B | 0.6B | 2 GB | sub-100ms TTFT | yes | no | OpenMDW-1.1 (tentative) | watch |
| Nemotron 3.5 Transcribe Lite | 0.6B-class | 1.5 GB | ~540x est. | unclear | no | OpenMDW-1.1 (tentative) | watch |
| Cohere Transcribe (2B) | 2B | 2 GB | ~5.77% WER | yes | no | Apache 2.0 | dropped — superseded |
| **Cohere Transcribe 2 (2B) + Nano (450M)** | 2B / 450M | 2 GB | ~4.39% WER | yes | no | Apache 2.0 | watch — new |
| Salesforce SOV-Transcribe-1 | MoE, ~53 GB BF16 | 53 GB | n/a (claims #1 AA-WER) | yes | no | Apache 2.0 | watch |
| Reson8 Rumble-2-Flash | 0.5B | 1 GB | n/a | yes | no | Apache 2.0 | watch |
| Granite Speech 4.1 2B Plus | 2B | 2 GB | WER 5.71% | yes | yes | Apache 2.0 | watch |
| Granite Speech 4.1 2B | 2B | 2 GB | ~5.96% WER | yes | yes | Apache 2.0 | watch |
| Qwen3-ASR (1.7B) | 1.7B | 1.5 GB | ~5.40% WER EN | yes | no | Apache 2.0 | watch |
| faster-whisper Turbo (CTranslate2) | 809M (CT2) | 1 GB | 1.0x vs whisper.cpp | yes | no | MIT | disproven |
| Parakeet + FluidAudio CustomVocabularyContext | 0.6B + CTC | 2 GB | n/a | yes | no | NVIDIA/MIT | disproven |
| Parakeet TDT v3 | 0.6B | 2 GB | 128.6x | yes | no | NVIDIA/MIT | dropped (superseded) |
| Granite Speech 5.0 Turbo CTC | 470M | 1 GB | ~5.00% WER | EN only | no | Apache 2.0 | dropped (scope) |
| Canary-Qwen 2.5B | 2.5B | 5 GB | 20-40x | EN-strong | no | NVIDIA | dropped (scope) |

### 7.2 Workload F — transcription

No change. Parakeet Ultra remains the incumbent; Whisper Large v3 Turbo is the automatic failover leg. No new checkpoint shipped this window. The one dated, testable lead — Nemotron 3.5 ASR Streaming Multilingual's decode-time vocabulary biasing (PR #866, shipped 2026-09-10) — still has no measurement against this project's own jargon/wake-phrase corpus. This window also found an NVIDIA developer-forum thread (Aug 2026) reporting the *hosted* multilingual NIM endpoint for this model was hardcoded to English with no confirmed fix; this concerns the hosted endpoint, not the FluidAudio on-device build this project would actually integrate, so it tempers confidence without changing the verdict. Cohere Transcribe 2 (2026-12-07, 4.39% WER) is a genuinely new entrant but has no domain-specific data.

### 7.3 Workload G — ES audio → English: which architecture?

| Architecture | Headline | Verdict |
|---|---|---|
| (i) Single-model (repurposed ASR decoder) | faster-whisper Large v3, `task=translate` | Fallback when the LLM slot is occupied |
| (ii) Two-stage *(primary, de facto default)* | Whisper Turbo (ES) → Gemma 4 26B MoE (translate + polish + disfluency) | Default for batch audio translation |
| (iii) Canary-1b-v2 native speech translation | NVIDIA Canary-1b-v2 via FluidAudio ANE | Tested 2026-11-07 (#920/PR #990) — beats `whisper_translate` on speed/reliability but loses to the two-stage default on BLEU (25.4 vs 32.6); no hub-side server exists; confirmed ≤15s decode-window limitation on longer audio this window |

No swap this run. The configured role model (`whisper_translate`) stays weak but unseated by nothing tested so far, Canary included.

### 7.4 Workload H — disfluency / filler-word removal

No change. Folded into the LLM polishing pass (Gemma 4 26B MoE or Qwen 3.6 35B-A3B handle filler/false-start removal as part of an instruction-following prompt). Dedicated disfluency models remain research-grade with sparse Spanish coverage and zero Catalan coverage; this window's search turned up only one unvalidated hobbyist Spanish fine-tune (blank model card, rising eval loss — not credible).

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
| 2026-12-10 | image_generation | flux2_klein (flux2-klein-4b) | watch | FLUX 3 Image Klein |
| 2026-12-10 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-12-10 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-12-10 | audio_transcribe | parakeet (Parakeet Ultra, Mac ANE) + whisper fallback | watch | Nemotron 3.5 ASR Streaming Multilingual (still untested on jargon corpus) |
| 2026-12-10 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B (Canary-1b-v2 tested, no swap) |

**Reading the progression:** thirteen consecutive runs now (2026-05-10 through 2026-12-10) have kept `agentic_heavy` on the Gemma 4 26B / Qwen 3.6 35B-A3B tie despite sixteen genuinely new entrants across that span — every one dominated by architecture, size/fit, license, or unverified speed/quality, most recently Qwen4-35B-A3B's oversized footprint and unconfirmed multilingual coverage. `agentic_light` has been unchanged in substance since 2026-05-10 across fourteen runs. `audio_translate` has held `watch` for thirteen of the last fourteen runs (the one exception, 2026-10-29's `upgrade`, closed out with a local test rather than a swap). `audio_transcribe` stays at `watch` for a second consecutive run on the same specific, dated capability gap identified 2026-11-27 — Nemotron ASR Streaming Multilingual's decode-time vocabulary biasing remains unmeasured against this project's own jargon corpus, and nothing new moved that needle this window. `image_generation` enters its second run at `watch`, still waiting on a local benchmark of FLUX 3 Image Klein.

---

## 9. Open questions / uncertainty

- Whether Alibaba's promised smaller open-weight Qwen4 tiers will land at a 4B-class size competitive with the incumbent, and when.
- Whether Qwen4-35B-A3B's reported mixed-language token-insertion bug is a training artifact that a future checkpoint fixes, and whether Spanish/Catalan coverage is simply undocumented rather than absent.
- Whether Nemotron 3.5 ASR Streaming Multilingual's decode-time vocabulary biasing actually helps on this project's own "Claude Code"/"YOLO" jargon corpus — still nobody has run the test, on-device or hosted. The NVIDIA forum report about the hosted endpoint's English-only hardcoding is unconfirmed as fixed or unfixed.
- Whether Cohere Transcribe 2's WER improvement (5.77%→4.39%) carries over to Spanish and to this project's jargon domain — no per-language or domain breakout exists yet.
- Whether Canary-1b-v2's BLEU gap vs. the two-stage default (25.4 vs 32.6) would narrow on a larger (~350 FLEURS sentence) test set, and whether it holds up on spontaneous dictation rather than read speech — still untested on either axis.
- No image-generation challenger has run on this box: counts, spatial relations, rendered text, 4K and seconds per image are all published figures.
- A local image-generation run through the hub needs ComfyUI raised from `v0.31.0` to at least `v0.41.0`, which also moves the two incumbent rows, plus a workflow graph and a `config/models.yaml` row for the challenger.
- The FLUX 3 repo's `flux2-vae.safetensors` is 336,211,292 bytes against 336,213,556 on disk: not the same file, and whether the one on disk works for FLUX 3 is untested.
- The image-generation Elo board has no per-category score, so its ranking does not say which model counts or spells best.

---

## 10. Current decisions (live, edited by `/swap-model`)

The decisions below mirror `config/models.yaml` → `roles:` at the time
this section was last updated. `/swap-model` rewrites both this section
and the yaml together, so the two stay in sync.

| Role | Model | Decided | Why |
|---|---|---|---|
| **agentic_light** | `qwen35_4b_nothink` (qwen3.5-4b-nothink) | 2026-05-10 (model); 2026-08-12 (routing default, #489) | Tier A top pick since 2026-05-10 — hybrid Gated DeltaNet + sparse MoE on a 4B base, Q4_K_M ~3 GB, 262k native ctx, 201 languages, Apache 2.0. The role pointer moved to the no-think virtual alias on 2026-08-12 (same underlying weights); the thinking variant stays one alias away as `agentic_light_think`. |
| **agentic_heavy** | `gemma4_26b` (gemma4-26b-a4b-it) | 2026-05-10 | Tier B top pick. 99 t/s, 256k ctx, strong multilingual including Catalan. Tied with Qwen 3.6 35B-A3B (Apache 2.0) — Gemma stays default on Catalan track record. |
| **audio_transcribe** | `parakeet` (Parakeet Ultra, a parakeet-tdt-0.6b-v3 derivative, Mac ANE) with `fallback: [whisper]` | 2026-07-22 (role primary, #350); 2026-10-02 (checkpoint → Ultra, #640) | A speed-over-accuracy trade with known regressions (dropped wake phrase, jargon mangling; #401 stays open). Nemotron ASR Streaming Multilingual's decode-time vocabulary biasing (§7.1/§7.2) is the one dated, testable lead, but no swap: untested against the actual jargon corpus. |
| **audio_translate** | `whisper_translate` (whisper-medium, lazy CPU) | 2026-05-10 | Still the configured default — the local pre-flight test (#920/PR #990, 2026-11-07) found Canary-1b-v2 beats this specific model but loses to the two-stage default, and no hub-side Canary server is planned. No swap. |

---

*Generated by the `/frontier-refresh` skill (`.claude/skills/frontier-refresh/SKILL.md`), which owns the research brief and this report's output contract. This is the December 10, 2026 snapshot.*
