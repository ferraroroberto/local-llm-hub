# Local LLM + ASR Efficient Frontier — Results

Run date 2026-12-24. RTX 5060 Ti 16 GB, Ryzen 7 7800X3D, 128 GB DDR5, Windows 11.

## 0. Verdict

| role | incumbent | verdict | best alternative | gap | reason |
|------|-----------|---------|-------------------|-----|--------|
| `agentic_light` | `qwen35_4b_nothink` (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) | — | No qualifying 4B-class challenger this window (2026-12-10 to 2026-12-24). Qwen4 still ships only the 35B-A3B tier (smaller tiers remain undated). Nanbeige4.2-3B was sourced and dropped: vendor-only benchmarks (coding-shaped, 0% weight here), zero multilingual/Catalan data anywhere in its model card — not sourceable against a 25%-weighted axis |
| `agentic_heavy` | `gemma4_26b` (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B | tie (≤3%) | Fourteenth consecutive tie. New entrant Muse Glimmer 1.5 (Meta, dense 30B, Apache 2.0, shipped 2026-12-18) sourced and dropped: smallest usable quant (Unsloth UD-Q4_K_XL, 15.7 GB) leaves zero KV-cache headroom alongside the always-on Tier A model, dense architecture with no transferable tok/s figure on comparable hardware, no Spanish/Catalan benchmark data. Qwen4-35B-A3B's community LoRA fix trims German-only language mixing and doesn't touch its oversized-footprint disqualifier |
| `audio_transcribe` | `parakeet` (Parakeet Ultra, Mac ANE) + whisper fallback | watch | Nemotron 3.5 ASR Streaming Multilingual (decode-time vocabulary biasing, untested locally) | — | Carries forward unchanged. No FluidAudio release past v0.18.4 confirmed; FluidAudio's own current docs still describe Parakeet TDT's vocabulary path as the same post-hoc CTC rescorer — re-open trigger not met. The NVIDIA hosted-endpoint caveat remains unresolved either way. New entrant TranscribePsy2 (Tether AI Research, ~2026-12) claims to beat Parakeet Ultra on the Open ASR Leaderboard's European sets but is vendor-self-reported with no formal leaderboard submission and an unclear commercial licence |
| `audio_translate` | `whisper_translate` (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B MoE | — | No change. No new Canary-1b-v2 data on spontaneous/dictation speech; no FluidAudio fix for the ≤15s decode-window seam issue. A preprint (RosettaSpeech) reports a strong ES→EN BLEU for a different zero-shot architecture but publishes no code/weights link — not sourceable yet |
| `image_generation` | `flux2_klein` (default) + `flux1_local` (counts, 4K) | watch | FLUX 3 Image Klein | +202 Elo alt (self-reported, vs klein 4B) | ComfyUI's engine-version blocker cleared this window (stable reached v0.47.1, past the v0.41.0 floor), but confidence in the published Elo gap weakened — FLUX 3 Klein isn't listed on Artificial Analysis's live open-weights board and the figure traces to Black Forest Labs' own evaluation, not an independent measurement. Upgrade still needs a local benchmark, which waits on the owner's OK to download 10.69 GB |

**Diff vs. previous run (2026-12-10):** no verdict changes on any of the five roles. Three new entrants were sourced and dropped this window — Nanbeige4.2-3B for `agentic_light` (vendor-only benchmarks, zero multilingual data), Muse Glimmer 1.5 for `agentic_heavy` (oversized at its smallest usable quant, no multilingual data) — plus TranscribePsy2 flagged untested/license-unclear for `audio_transcribe`'s candidate table. `image_generation`'s best-alternative evidence shifted from "published Elo gap" to "self-reported Elo gap, not on the live board" while its ComfyUI-version blocker cleared.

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

1. **Inputs read:** the 2026-12-10 full report + `frontier.json`, `config/models.yaml` → `roles:`, and `docs/frontier/local-findings.md` (five binding entries on LLM and ASR candidates — see §0/§7).
2. **Five parallel research passes** (one per role) swept the two-week window since 2026-12-10 for: any new or updated open-weight model in the relevant size/VRAM class, licence and context fit, Spanish/Catalan coverage, and fixes/updates to every standing lead (Qwen4-35B-A3B's language-mixing bug, FluidAudio releases, Canary-1b-v2 benchmark data, the Artificial Analysis image leaderboard and ComfyUI version), with coding benchmarks excluded throughout per the brief.
3. **Local-findings override applied:** none of this run's candidates match an unresolved `local-findings.md` entry closely enough to trigger a re-open — Canary-1b-v2, the FluidAudio rescorers, faster-whisper, and Nemotron 3 Nano 4B remain cited, not re-tested.
4. **Verdicts computed** per the fixed quality weights; honesty rules applied (date-stamping, estimate flags, tie band ≤3%, license surfacing, vendor-only-benchmark flags).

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

**Dominated, why dropped:** Qwen3 4B (2507) — superseded on context/multilingual/quality by Qwen 3.5 4B. Llama 3.2 3B — unreliable triage per 2026 community testing. Granite 4.1 8B — slower than Qwen 3.5 4B, lower quality than Qwen3.5 9B at similar VRAM. **New this run:** Nanbeige4.2-3B (3B dense, FP8, license unverified) — sourced and dropped: every published number traces only to the vendor's own model card and arXiv preprint (no independent eval), all of it coding-shaped (0% weight here), and zero multilingual/Spanish/Catalan data anywhere — a hard disqualifier against the 25%-weighted multilingual axis regardless of any agentic strength.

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

**Dominated, why dropped:** Qwen3.5 9B — loses to both MoE leaders on speed and quality. Gemma 4 12B Unified — dominated on both axes; its niche (native audio input) isn't a current-role need. Mistral Small 3.2, Ministral 3 14B — dominated on speed by the MoE alternatives. Gemma 3 12B, Gemma 3 27B, Qwen 3.6 27B, Qwen3.8-27B — dense architectures lose the decode-speed race to the tier-B MoE leaders by 3-4x. Qwen4-35B-A3B — sourced and dropped on 2026-12-10, carried forward unchanged (oversized footprint, unconfirmed Spanish/Catalan coverage, coding-only benchmarks); this window's community LoRA fix for its language-mixing bug (German-only, 71%→40%) doesn't change that.

### Tier C — Quality (CPU offload)

| model | params | quant | VRAM | tok/s | quality | ctx | license | on frontier |
|-------|--------|-------|------|-------|---------|-----|---------|-------------|
| **Qwen3 32B dense** *(incumbent)* | 32B | Q4_K_M | 19.5 GB | 11 | 84 | 128k | Apache 2.0 | yes |

**Dominated, why dropped:** every other Tier C entrant sourced to date (Hermes 4.3 36B — English-only; Hy4 Flash — oversized at ~157 GB; Arete-27B — no quality gain over its already-dominated base; Mistral Large 4 — 1.8-3.9x over the ~144 GB combined budget; GLM-5.3-Flash, Nemotron 3 Super, Qwen3.8-Flash-Next, Nemotron 3.5 Lightning/Bolt, GLM-5.2/5.3, Kimi K3/K3.1 Pro, DeepSeek V4/V4.1, Nemotron 3 Ultra, Muse Spark Open, Ripple-65B Preview — oversized, license-restricted, or unscored for lack of multilingual data). **New this run:** Muse Glimmer 1.5 (Meta, dense 30B, Apache 2.0, shipped 2026-12-18) — sourced and dropped: Q4_K_M GGUF is 17.3 GB, doesn't fit 16 GB alone; the smallest dynamic quant (Unsloth UD-Q4_K_XL, 15.7 GB) fits but leaves zero headroom for KV cache or the concurrent Tier A model this box always runs; dense architecture with no transferable tok/s figure on comparable hardware (the one GPU number found is INT4 on an RTX 5090, ~4x this box's memory bandwidth); no Spanish/Catalan benchmark data.

### Image generation

Download sizes are transformer + text encoder + VAE, in GB.

| model | params | files (GB) | speed on a 16 GB card (published) | Elo | license | ComfyUI | outcome |
|-------|--------|------------|-----------------------------------|-----|---------|---------|---------|
| FLUX.2 [klein] 4B *(incumbent, default)* | 4B | on disk | ~14 s at 1024² (measured here, 2026-08) | 836 | Apache 2.0 | v0.31.0 works | incumbent |
| FLUX.1 [dev] *(incumbent)* | 12B | on disk | ~42 s at 1024² (measured here, 2026-08) | 811 | FLUX.1 non-commercial | v0.31.0 works | incumbent |
| FLUX 3 Image Klein | 5.6B | 5.83 + 4.86 + 0.34 (int8) | 6.0 s at 1024² warm, 12.2 s with upsampler, 40 s at 2048² ([5060 Ti](https://computingforgeeks.com/flux-3-klein-comfyui/)) | 1038* | [FLUX Kommunity](https://huggingface.co/black-forest-labs/flux-3-image-klein): non-commercial, plus commercial outputs under US$5M revenue; gated download | v0.41.0+ (stable now at v0.47.1 — gate cleared) | **benchmark first** |
| Ming-Image-0.2-Design | 6B | 6.18 + 12.81 + 0.25 (int8 + w4a8) | ~16.5 s warm on a 4060 Ti, about 16.5 GB peak ([community](https://huggingface.co/takato0725/Ming-Image-0.2-workflow)) | 1094 | MIT | needs v0.38.0+ | second challenger |
| Cosmos3-Super-Text2Image | 64B | not checked | not checked | 1230 | NVIDIA OpenMDW-1.1 (commercial use permitted) | not checked | dropped: oversized, far outside a 16 GB budget at any quant |
| H3-Image | not checked | 12.54 + 15.69 + 1.17 (nvfp4) | not checked | 1066 | [MiniMax H3 community](https://huggingface.co/MiniMaxAI/MiniMax-H3-Image): excludes the EU, UK, South Korea and USA | v0.45.0+ | dropped: licence territory |
| GLM-Image | not checked | not checked | not checked | 1057 | not checked | not checked | sourced, not yet scored |
| Qwen-Image-2.1 | not checked | 7.26 + 6.31 + 0.68 (int8 + w4a8) | ~18.5 s at 1024², 25 steps (5060 Ti, [community](https://github.com/quitedob/qwenimage2.1)) | 1046 | [Qwen Research](https://huggingface.co/Qwen/Qwen-Image-2.1): research or evaluation only | v0.37.0+ | dropped: licence |
| Fibo 2.0 | not checked | 8.41 + 4.86 + 0.34 (int8) | not checked | 1035 | CC BY-NC 4.0 | not checked | dropped: ties FLUX 3 Klein, larger, non-commercial |
| Ideogram 4.0 | not checked | 9.59 + 9.35 + 0.34 (4.6-dev int8) | not checked | 1001–1023 (4.0) | Ideogram non-commercial; gated | v0.48.0+ for 4.6 | dropped: scores below FLUX 3 Klein with larger files; no score for 4.6-dev |
| ERNIE-Image | 8B | not checked | not checked | — | Apache 2.0 | not checked | sourced, not yet scored |
| Z-Image-Turbo | 6B | 6.20 + 3.48 + 0.34 (int8 + fp4) | not checked | 935 | Apache 2.0 | v0.31.0+ not verified | dropped: dominated by FLUX 3 Klein on quality |
| FLUX.2 [klein] 9B | 9B | not checked | not checked | 930 | FLUX non-commercial | not checked | dropped: lower score than every challenger above |
| Krea 2 Turbo | 12B | 12.90 + 5.24 + 0.25 (fp8) | not checked | not listed | Krea 2 community | v0.26.0+ | dropped: no score on the board used |

\* **Confidence downgrade this window (2026-12-24):** FLUX 3 Klein's 1,038/1,043 Elo figure is not currently listed on Artificial Analysis's live open-weights board — two independent write-ups (OrcaRouter, Gradually.ai) trace the number back to Black Forest Labs' own evaluation, not an independent AA measurement. Still likely ahead of both incumbents, but read it as self-reported, not independently verified.

**Prompt behaviour (third-party, none measured here).**

- Text: a [428-render test](https://stuubzzz.studio/blog/flux-3-klein-vs-qwen-image-2-1-comfyui/) (RTX 5090) found FLUX 3 Klein ahead of Qwen-Image 2.1 on short text and layouts. Ming-Image garbles unspecified small text on short prompts without its prompt enhancer ([hands-on](https://agihunt.info/p/1a22ffc43f36bf844f3ff5395fb)).
- Counting: the results disagree. A [118-prompt test](https://hausmer.com/posts/flux-3-klein-vs-qwen-image/) scored FLUX 3 Klein 1.00 on counts with its prompt enhancer, against 0.90 for Qwen Turbo; the 428-render test saw it draw six apples when asked for seven, on both seeds. This is the weakness that keeps `flux1_local` here, so only a local run settles it.
- 16:9 high resolution: FLUX 3 Klein renders 4K natively ([BFL](https://bfl.ai/blog/flux-3-image-klein), vendor claim); on a 5090 the 428-render test took 76 to 89 s per native 4K image. Not measured on 16 GB.

**Why FLUX 3 Klein first and not the higher-scoring Ming-Image:** it is the direct successor to the default row, its files are 11 GB against 19 GB, it leaves headroom on the card, and Ming-Image is tuned for visual design. Ming-Image is the one to add if FLUX 3 Klein disappoints on text. The ComfyUI version gate that would have blocked a local test has cleared (stable now v0.47.1, past the v0.41.0 floor) — the remaining blockers are the local benchmark itself and the owner's download OK.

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
| **Cohere Transcribe 2 (2B) + Nano (450M)** | 2B / 450M | 2 GB | ~4.39% WER | yes | no | Apache 2.0 | watch |
| TranscribePsy2 (Tether AI Research) | 627M / 250M | 1.5 GB | n/a — vendor claims #1 vs Parakeet-TDT-0.6B-v3 | yes | no | "research/educational" — commercial unclear | watch — new |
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

No change. Parakeet Ultra remains the incumbent; Whisper Large v3 Turbo is the automatic failover leg. No FluidAudio release past v0.18.4 (19 Nov 2026) could be confirmed this window — FluidAudio's own current docs still describe Parakeet TDT's custom-vocabulary path as "batch mode only... CTC-based," the same post-hoc swap-only rescorer disproven locally (#401); the re-open trigger is not met. The one dated, testable lead — Nemotron 3.5 ASR Streaming Multilingual's decode-time vocabulary biasing (PR #866, shipped 2026-09-10) — still has no measurement against this project's own jargon/wake-phrase corpus. The hosted-endpoint caveat (an NVIDIA forum report that the *hosted* multilingual NIM endpoint defaults to English) remains unresolved either way; NVIDIA's own NIM docs confirm a multilingual selector tag exists, suggesting a configuration issue rather than a model defect, but this still concerns the hosted endpoint, not FluidAudio's on-device build (the actual integration path). Cohere Transcribe 2 picked up a caution flag this window: an independent small-sample test found the *original* Cohere Transcribe scored worse than Whisper-large-v3 on Spanish content (19.6% vs 12.4% WER) — not a disproof of v2, but it undercuts "Cohere is a serious ES candidate." A new entrant, TranscribePsy2 (Tether AI Research, ~2026-12), claims to beat Parakeet Ultra on all 25 Open ASR Leaderboard European-language sets, but it's vendor-self-reported with no formal leaderboard submission and an unclear commercial licence — sourced, not actionable.

### 7.3 Workload G — ES audio → English: which architecture?

| Architecture | Headline | Verdict |
|---|---|---|
| (i) Single-model (repurposed ASR decoder) | faster-whisper Large v3, `task=translate` | Fallback when the LLM slot is occupied |
| (ii) Two-stage *(primary, de facto default)* | Whisper Turbo (ES) → Gemma 4 26B MoE (translate + polish + disfluency) | Default for batch audio translation |
| (iii) Canary-1b-v2 native speech translation | NVIDIA Canary-1b-v2 via FluidAudio ANE | Tested 2026-11-07 (#920/PR #990) — beats `whisper_translate` on speed/reliability but loses to the two-stage default on BLEU (25.4 vs 32.6); no hub-side server exists; confirmed ≤15s decode-window limitation on longer audio, unchanged this window |

No swap this run. No new Canary-1b-v2 benchmark data appeared (model card or community) on spontaneous/dictation-style Spanish speech, and no FluidAudio fix for the decode-window/seam-instability issue was found. A preprint, RosettaSpeech (arXiv 2511.20974), reports a strong 29.86 ASR-BLEU on CVSS-C Spanish-to-English for a different zero-shot speech-to-speech architecture, but publishes no code/weights link — unconfirmed as open-weight, not sourceable yet. NVIDIA's own roadmap guidance (pre-window) separately describes a Nemotron 3.5 ASR + Riva Translate 1.6B NMT stack for streaming translation, reserving Canary-1b-v2 for single-model batch translation — architecture guidance, not a new release, and doesn't change the verdict. The configured role model (`whisper_translate`) stays weak but unseated by nothing tested so far, Canary included.

### 7.4 Workload H — disfluency / filler-word removal

No change. Folded into the LLM polishing pass (Gemma 4 26B MoE or Qwen 3.6 35B-A3B handle filler/false-start removal as part of an instruction-following prompt). Dedicated disfluency models remain research-grade with sparse Spanish coverage and zero Catalan coverage; no new search turned up anything beyond the previously-noted unvalidated hobbyist Spanish fine-tune.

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
| 2026-12-24 | image_generation | flux2_klein (flux2-klein-4b) | watch | FLUX 3 Image Klein (Elo now flagged self-reported; ComfyUI version gate cleared) |
| 2026-12-24 | agentic_light | qwen35_4b_nothink (qwen3.5-4b-nothink) | keep | Gemma 3 4B (Catalan niche) |
| 2026-12-24 | agentic_heavy | gemma4_26b (gemma4-26b-a4b-it) | keep | Qwen 3.6 35B-A3B (tie) |
| 2026-12-24 | audio_transcribe | parakeet (Parakeet Ultra, Mac ANE) + whisper fallback | watch | Nemotron 3.5 ASR Streaming Multilingual (still untested on jargon corpus) |
| 2026-12-24 | audio_translate | whisper_translate (whisper-medium) | watch | two-stage Turbo → Gemma 4 26B (no new data this window) |

**Reading the progression:** fourteen consecutive runs now (2026-05-10 through 2026-12-24) have kept `agentic_heavy` on the Gemma 4 26B / Qwen 3.6 35B-A3B tie despite seventeen genuinely new entrants across that span — every one dominated by architecture, size/fit, license, or unverified speed/quality, most recently Muse Glimmer 1.5's oversized-at-smallest-quant footprint. `agentic_light` has been unchanged in substance since 2026-05-10 across fifteen runs. `audio_translate` has held `watch` for fourteen of the last fifteen runs (the one exception, 2026-10-29's `upgrade`, closed out with a local test rather than a swap). `audio_transcribe` stays at `watch` for a third consecutive run on the same specific, dated capability gap identified 2026-11-27 — Nemotron ASR Streaming Multilingual's decode-time vocabulary biasing remains unmeasured against this project's own jargon corpus, and nothing new moved that needle this window. `image_generation` enters its second run at `watch`, with its ComfyUI-version blocker now cleared but its Elo evidence downgraded to self-reported — still waiting on a local benchmark of FLUX 3 Image Klein.

---

## 9. Open questions / uncertainty

- Whether Alibaba's promised smaller open-weight Qwen4 tiers will land at a 4B-class size competitive with the incumbent, and when.
- Whether Qwen4-35B-A3B's reported mixed-language token-insertion bug extends to Spanish/Catalan (all documented mixing and the one community LoRA fix cover German/Russian/Thai/Japanese only), and whether a future checkpoint fixes it natively rather than via a third-party adapter.
- Whether Nemotron 3.5 ASR Streaming Multilingual's decode-time vocabulary biasing actually helps on this project's own "Claude Code"/"YOLO" jargon corpus — still nobody has run the test, on-device or hosted. The NVIDIA forum report about the hosted endpoint's English-only hardcoding is unconfirmed as fixed or unfixed, though NVIDIA's own NIM docs suggest a selector/config fix is plausible.
- Whether Cohere Transcribe 2's WER improvement (5.77%→4.39%) carries over to Spanish and to this project's jargon domain — no per-language or domain breakout exists yet, and an independent small-sample test found the *predecessor* model weaker than Whisper on Spanish content.
- Whether TranscribePsy2's claimed leaderboard-beating performance survives a formal Open ASR Leaderboard submission, and what its actual commercial licence terms are.
- Whether Canary-1b-v2's BLEU gap vs. the two-stage default (25.4 vs 32.6) would narrow on a larger (~350 FLEURS sentence) test set, and whether it holds up on spontaneous dictation rather than read speech — still untested on either axis.
- Whether RosettaSpeech (arXiv 2511.20974) ever ships open weights — if so, it's a new ES→EN single-model candidate worth benchmarking against Canary-1b-v2.
- No image-generation challenger has run on this box: counts, spatial relations, rendered text, 4K and seconds per image are all published figures, and FLUX 3 Klein's Elo figure itself is now flagged as vendor-self-reported rather than independently verified.
- A local image-generation run through the hub now only needs a workflow graph and a `config/models.yaml` row for the challenger — the ComfyUI version floor (v0.41.0+) is already cleared by the installed stable release (v0.47.1).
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

*Generated by the `/frontier-refresh` skill (`.claude/skills/frontier-refresh/SKILL.md`), which owns the research brief and this report's output contract. This is the December 24, 2026 snapshot.*
