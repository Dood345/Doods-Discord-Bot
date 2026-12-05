# What the 16 GB card unlocks

Research notes, 2026-12-04. The gaming PC went from an RTX 3080 (10 GB) to an **RTX 4080 SUPER (16 GB)**.
This covers the two things on that card the bot uses: ComfyUI images and the Ollama chat model.
The chat-model routing numbers and the Krea 2 A/B were measured on the card; file sizes come from the Ollama
library and Hugging Face on the day, and quality claims are marked where they are only vendor or blog claims.
Follows on from [IMAGE_PIPELINE.md](IMAGE_PIPELINE.md).

## TL;DR

1. **Images: try Krea 2 Turbo as a fourth `/imagine model:`.** It is the one clearly bigger image model that now
   fits (official 13.5 GB int8 build), and it reuses the text encoder we already have. 13.7 GB download.
2. **Chat: keep the current 12B for now.** Measured: it routes 34/34, so no bigger model can beat it on routing.
   `gpt-oss:20b` is the only step-up that fits fully on the card and it was the fastest; it is worth a proper
   look (more runs, and how it sounds as Cave). Gemma 26B-A4B spills, and Cydonia 24B can't call tools.
3. **The GPU handoff stays.** Chat model + image model still don't fit together, so the unload/`/free` dance and
   the one-job lock don't change.

## The memory budget (measured from this PC's Ollama log)

- 16,376 MiB total; Windows and the desktop hold 1.5–2.4 GB, so **about 14 GB is usable**.
- The Ollama server runs with a **32,768-token context** for every model (`OLLAMA_CONTEXT_LENGTH`), q8 KV cache
  and flash attention. The bot doesn't set `num_ctx`, so it inherits that.
- Real data point: Cydonia 24B IQ4_XS (a 12 GB file) loaded at **13.1 GiB with a 16k context (all on the GPU)**
  and **14.9 GiB with 32k (1.4 GiB spilled to system RAM)**.
- Rule of thumb from that: a chat model file up to **~12 GB fits at 16k**, up to **~11 GB at 32k**. Anything
  larger spills and slows down.
- Don't give the bot its own `num_ctx`: a request with different options makes Ollama reload the model
  ("runner options changed" in the log), which would thrash against the other projects that share this server.

## 1. Chat model (Ollama)

**What the bot needs**, in order: reliable tool routing with `think: false` (the agent path), Cave's voice,
fast first token (replies stream), and a quick reload after each image job.

| Candidate | File | Fits at 32k? | For | Against |
|---|---|---|---|---|
| HauhauCS Gemma4 12B QAT uncensored (**what production runs**, see below) | 7.6 GB | ✅ 8.1 GB loaded, all on the GPU | Routing is tuned on it: 34/34 measured | — |
| `gemma4:12b` (stock, Q4_K_M; the code's default) | 8.0 GB | ✅ easily | 34/34 measured, slightly faster; vision input | Refuses more than the uncensored tune (not measured here) |
| `gemma4:12b-it-q8_0` | 13 GB | ❌ spills at 32k, fits at 8–16k | Same model, zero prompt risk | Q4 → Q8 is a small quality step for a 2× larger, slower-loading file. Low value. |
| **Gemma 4 26B-A4B** (mixture-of-experts, ~4B active per token) | Ollama's `26b-a4b-it-qat` is 16 GB (too big). [bartowski](https://huggingface.co/bartowski/google_gemma-4-26B-A4B-it-GGUF): Q3_K_M 13.0, Q3_K_L 13.2, IQ4_XS 14.2, Q4_0 14.8 GB | ❌ at 32k. Q3_K_M/L fit at ~8k | Same family, so the system prompt and tool format carry over; blogs call it the smartest general model in this class and fast for its size | Needs a 3-bit quant or a smaller context to fit. Both cost something. Untested here. |
| `gpt-oss:20b` | 14 GB | ❌ | Known for clean tool-call JSON | **Thinking can't be switched off** ([Ollama docs](https://docs.ollama.com/capabilities/thinking): lowest level only), and the bot relies on `think: false`. Text only. Tight even at 8k. |
| `mistral-small3.2:24b` (Q4_K_M) | 15 GB | ❌ | Tools + vision | Too big; a year old. |
| Cydonia 24B v4.3 IQ4_XS (**already installed** for another project) | 12 GB | ⚠️ 1.4 GiB spill at 32k, fits at 16k | Zero download. A roleplay tune of Mistral Small, so Cave's voice may be better. If it worked, two projects would share one loaded model. | Roleplay tunes are often worse at tool calls. 12.9 tok/s in the one logged run (while spilled). |
| `qwen3.6:27b` (Q4_K_M) | 17 GB | ❌ | — | Doesn't fit. |

**Measured 2026-12-04 on the 4080 SUPER** (`scripts/route_bench.py --runs 2`, 17 cases × 2, 32k context):

| Model | Routing | Median per message | First message (cold load) | Loaded |
|---|---|---|---|---|
| HauhauCS Gemma4 12B (production's `OLLAMA_MODEL`) | **34/34** | 1.5 s | 19.9 s | 8.1 GB, 100% GPU |
| `gemma4:12b` stock | **34/34** | 1.3 s | 11.4 s | 100% GPU |
| `gemma4:26b-a4b-it-qat` (one run per case) | **17/17** | 2.2 s | 48.4 s | 15 GB, **16% on CPU** |
| `gpt-oss:20b` (one run per case) | 16/17 (called a tool for "capital of Australia") | **0.9 s** | 38.9 s | 12 GB, 100% GPU |
| Cydonia 24B IQ4_XS (one run per case) | **3/17: never called a tool** | 1.7 s | 14.2 s | 15 GB, 10% on CPU |

- **Cydonia is out.** It answered every tool request in plain text. Either the tune or its GGUF chat template
  doesn't do tool calls through Ollama; not investigated further.
- **Gemma 26B-A4B routes perfectly but doesn't fit**: it spills at 32k, is slower per message than the 12B
  and takes far longer to load, which every image job would pay. A 13 GB quant would fit; untested.
- **`gpt-oss:20b` is the surprise**: it fits entirely on the GPU at 32k and was the fastest per message, even
  though the bot asks for `think: false` and it can only go down to its lowest thinking level. One miss in 17
  on a single run is not enough to call it worse or equal. Its voice as Cave was not judged.
- The 26B and gpt-oss numbers are one run per case; the two 12B rows are two.

- Production does **not** run stock `gemma4:12b`: the server's `.env` names the HauhauCS fine-tune, and the stock
  model wasn't even installed on this PC until today. `.env.example`, `config.py`'s default and `CLAUDE.md` all
  say `gemma4:12b`.
- The baseline is perfect on this benchmark, so a bigger model **can't score higher on routing here**. It could
  only win on voice or on harder cases the benchmark doesn't have, and it would be slower. That raises the bar
  for switching.
- The cold-load difference (19.9 s vs 11.4 s) is one sample each and the first model also paid for a cold
  disk cache, so don't read much into it.

**Recommendation: stay on the 12B.** The benchmark above settles routing. The only open question is
`gpt-oss:20b` (kept installed for it): if it's ever tried, run `scripts/route_bench.py --runs 3` with
`OLLAMA_MODEL=gpt-oss:20b`, read 10 replies for Cave's voice, and switch only if routing is at least equal.
A 12 GB model also makes the reload after every image job slower. Gemma 26B-A4B and the q8 12B were deleted.

**Shared server.** Three projects use this Ollama. The audiobook project has its own bake-off planned
(`gemma4:12b`, Gemma 26B-A4B, `gpt-oss:20b`, Qwen 3.6) but **hasn't run it yet**, and it judges JSON speaker
labels, not tool routing or persona, so its winner isn't automatically ours. Two things carry over:
- its downloads (any candidate it pulls is free for us to benchmark);
- if both projects land on the same model, nothing is evicted when they alternate.

`OLLAMA_MAX_LOADED_MODELS=2` no longer helps for two large chat models (they can't both fit); it still matters for the
CPU embedding model.

## 2. Images (ComfyUI)

**Free wins from the hardware, no changes needed:**
- The 4080 SUPER is a faster chip, so every model gets quicker. Re-measure the timings in IMAGE_PIPELINE.md.
- Z-Image's diffusion model (6.2 GB) and text encoder (5.6 GB) now fit on the card together, so ComfyUI no
  longer swaps one out for the other inside a job.
- Int8 builds are still the right format: Ada has int8 acceleration, and `nvfp4` files still need an RTX 50.

**Models that now fit:**

| Option | Files (official Comfy builds) | Download | Licence | Verdict |
|---|---|---|---|---|
| **Krea 2 Turbo** (12B, 8 steps, CFG 1) | [Comfy-Org/Krea-2](https://huggingface.co/Comfy-Org/Krea-2): `krea2_turbo_int8_convrot` 13.49 GB + `qwen_image_vae` 0.25 GB. Encoder `qwen3vl_4b_int8_convrot` is **already on disk** (FLUX.3 uses it). | 13.7 GB | Krea 2 Community (free under $1M revenue; asks deployers to filter content) | **Try first.** Twice Z-Image's parameters; one guide ranks it best for photorealism (blog claim). The repo ships official style LoRAs (`vintagetarot`, `retroanime`, `dotmatrix`, `softwatercolor`, a style-reference one), which is the poster-style route we couldn't confirm for Z-Image. At 13.5 GB it's at the edge of the budget, so watch for a spill. |
| **Qwen-Image 2.1 Turbo** (7B, 8 steps, CFG 1; generation **and** editing) | [Comfy-Org/Qwen-Image-2.1](https://huggingface.co/Comfy-Org/Qwen-Image-2.1): `qwen_image_2.1_turbo_int8_convrot` 7.26 GB + `qwen3vl_8b_int8_convrot` 9.35 GB (or `w4a8` 6.31 GB) + VAE 0.68 GB | 17.3 GB (14.3 with w4a8) | qwen-research (non-commercial) | **Second.** The family is known for on-image text, which would let `/poster` draw its own slogan, and it edits images ("restyle this"). No independent test of the Turbo build was found. |
| Z-Image Turbo bf16 | `z_image_turbo_bf16` 12.31 GB | 12.3 GB | Apache 2.0 | Skip for quality (int8 ConvRot is near-lossless). Only worth it if Z-Image LoRAs turn out not to load on the int8 file. |
| FLUX.3 klein bf16, or its 9B prompt upsampler | 11.1 GB / 9.75 GB | — | FLUX community | Skip. Marginal over int8; Cave's enhancer already does the upsampler's job. |
| Z-Image-Edit / Omni | — | — | — | Still not released. |

**Pipeline options that were too heavy on 10 GB:**
- **Bigger output.** Krea 2 is trained for 2K. For Z-Image, the hires-fix second pass (IMAGE_PIPELINE.md §4) now
  has the headroom. Only worth it as an opt-in (`hd:`), since Discord previews are small.
- **Editing / img2img** becomes practical with Qwen-Image 2.1 or FLUX klein's reference mode. The rule from the
  first doc stands: never on someone's avatar by default.

**What doesn't change:** `gemma4:12b` (8 GB) plus any image model is still over 14 GB, so `ImageService` keeps
unloading Ollama and calling `/free`. A bigger chat model makes that more true, not less.

**Experiment** (reuse the 8 prompts and scoring from IMAGE_PIPELINE.md §7): Z-Image vs FLUX.3 klein vs Krea 2
Turbo, then Qwen-Image 2.1 Turbo on the two text prompts and the poster. Record cold and warm time and peak
dedicated VRAM, and check Windows' "shared GPU memory" for a spill.

**Measured 2026-12-05 on the 4080 SUPER** (6 prompts through the bot's enhancer, 1024², models alternating so
every job reloads its model from the file cache, as production does after `/free`):

| Model | Per image | VRAM after the job |
|---|---|---|
| Z-Image Turbo (8 steps) | 10.9 s median (13.9 s first) | 12.6–13.0 GB |
| FLUX.3 klein (16 steps) | 11.1 s median | 10.3–10.7 GB |
| Krea 2 Turbo (8 steps) | 16.4 s median | 13.4–13.5 GB, no spill |

- All 18 images generated. Krea 2 is now `/imagine model: krea2` (experimental; `utils/image_krea2_turbo.json`,
  the official int8 template's core nodes: encoder type `krea2`, zeroed negative, euler/simple, CFG 1).
- By eye, one seed per prompt, so treat as impressions: Krea 2's photo and portrait are the most natural-looking
  of the three, and all three spelled the two-line shop sign correctly. It isn't a clear enough step up over
  Z-Image to change the default, and it costs ~5 s more per image.

**Editing works with what's installed** (official edit graphs, one reference image scaled to ~1 MP, aspect kept):
FLUX.2 klein 4B edits in ~9 s and FLUX.3 klein in ~17 s. Five test edits each (add a hat and glasses, swap the
background, photo → watercolour, summer → winter, change a pose on a non-square image) all did what was asked.
FLUX.3 kept the person's face closer to the input; FLUX.2 drifted on the restyle. No download needed, so
Qwen-Image 2.1 is only worth it if on-image text edits matter.

## 3. Not researched, but now plausible

- **Short video** (`/animate`): 16 GB is the entry point for the current open video models. Needs its own look.
- **A local voice for Cave** in place of edge-tts: the audiobook project already runs local TTS on this card.
- **Vision**: `gemma4:12b` already accepts images, so "Cave, look at this" needs no new hardware at all.

## Ranked list

| # | Change | Effort | Download | Expected gain |
|---|---|---|---|---|
| 1 | ~~Re-measure current image timings on the new card~~ | Done | — | ~11 s per image (table above) |
| 2 | ~~Krea 2 Turbo as `/imagine model: krea2`~~ | Done | — | Experimental choice; not a new default |
| 3 | ~~Route-bench bigger chat models~~ | Done | — | Confirmed the 12B (table above) |
| 4 | Qwen-Image 2.1 Turbo for posters with real lettering, and editing | M | 14–17 GB | New capability more than quality |
| 5 | Opt-in `hd:` second pass | M | none | Sharper full-size images |
| 6 | ~~Update `CLAUDE.md`'s "10 GB card" wording~~ | Done | — | — |

## Sources

- Sizes and licences: [Ollama library](https://ollama.com/library) tag pages (`gemma4`, `gpt-oss`, `qwen3.6`,
  `mistral-small3.2`), [bartowski Gemma 26B-A4B GGUFs](https://huggingface.co/bartowski/google_gemma-4-26B-A4B-it-GGUF),
  [Comfy-Org/Krea-2](https://huggingface.co/Comfy-Org/Krea-2), [Comfy-Org/Qwen-Image-2.1](https://huggingface.co/Comfy-Org/Qwen-Image-2.1),
  [black-forest-labs/flux-3-image-klein-comfy](https://huggingface.co/black-forest-labs/flux-3-image-klein-comfy),
  [Comfy-Org/z_image_turbo](https://huggingface.co/Comfy-Org/z_image_turbo).
- [Ollama thinking docs](https://docs.ollama.com/capabilities/thinking) (gpt-oss can't disable thinking).
- [ComfyUI blog: Qwen-Image 2.1](https://blog.comfy.org/p/qwen-image-21-in-comfyui-open-weight).
- Blog claims, unverified: [runaihome 16 GB roundup](https://www.runaihome.com/blog/best-local-llm-16gb-vram-2026/),
  [localaimaster 16 GB picks](https://localaimaster.com/vram/best-ollama-models-16gb-vram),
  [tutorial3d ComfyUI model guide](https://www.tutorial3d.it/en/ai-artificial-intelligence/comfyui-image-models-guide/),
  [Krea 2 vs Z-Image prompting](https://civarchive.com/articles/33736/z-image-turbo-vs-krea-2-how-prompting-actually-differs).
- Local: this PC's Ollama `server.log` (context size, Cydonia load sizes, token rate).
