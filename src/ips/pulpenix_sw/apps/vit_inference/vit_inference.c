/*
 * vit_inference.c — ViT-Tiny INT8 inference firmware for PULPenix / XBOX.
 *
 * Phase 6: DDR weight loading infrastructure.
 *
 * Pipeline:
 *   1. DDR init + weight load  : weights.bin → DDR via ddr_store_from_hex_file
 *   2. Patch extraction        : 224×224×3 → 196 × 768 raw patches
 *   3. Patch embedding         : tr_matmul_ddr(DDR_ADDR_W_PATCH, ...)
 *   4. CLS prepend             : load_from_ddr → x[0]
 *   5. Positional embed        : load_from_ddr per token → tr_add
 *   6. 12 encoder blocks       : tr_vit_block_ddr(DDR_ADDR_W_Q(i), ...)
 *   7. Classification          : W_head @ x[0] streamed from DDR → argmax
 *
 * Memory footprint (Phase 6 steady state, all statics + globals):
 *   x             : 197 × 192 B ≈ 38 KB  (global)
 *   tr_vit_block_ddr statics:
 *     K_buf/V_buf/X_norm : 3 × 38 KB = 114 KB
 *     K_h / V_h_T        : 2 × 13 KB =  26 KB
 *   A_buf (_ddr_load_tile) :           ~  3 KB
 *   Total ≈ 181 KB ≤ 192 KB TCDM ✓ (classification argmax is streamed, no
 *   scores[] buffer — leaves headroom for the stack and float-printf .bss).
 */

#include <ddp23_libs.h>
#include <tr_tensor.h>
#include "../../../../../tools/data/scales.h"
#include "../../../../../tools/data/weight_layout.h"

/* ==========================================================================
 * Build-time configuration flags
 * --------------------------------------------------------------------------
 * All are optional -Dxxx firmware defines.  The defaults below are chosen per
 * target (FPGA vs RTL sim) so a plain build "just works" on either; override
 * only when you want the non-default behaviour.  Full reference lives in
 * docs/vit_inference.md §"Build-time flags".
 *
 *   Run mode  (mutually exclusive; auto-selected if neither is set):
 *     VIT_FULL_RUN   Full model: 196 patches, 12 blocks, 1000 classes.
 *                    Default on FPGA (FPGA_EMUL).
 *     SIM_QUICK_TEST 1 patch, 1 block, seq 4, 4 classes + synthetic
 *                    activations.  Default in RTL sim (guards against an
 *                    accidental multi-hour run).
 *
 *   Weight delivery to DDR:
 *     DDR_UART_LOAD    Stream weights_hex.txt into DDR over the pyshell UART.
 *                      Auto-enabled on FPGA (see below).
 *     DDR_HOST_PRELOAD A host script pre-loads DDR; skip the UART transfer.
 *     DDR_LOAD_BYTES=N Bytes to stream (auto: quick-test loads only layer 0,
 *                      full run loads everything).  Baked into the residency
 *                      sentinel so a size change forces a fresh reload.
 *
 *   Debug:
 *     SIM_NO_SYNTH_ACTIVATIONS  Disable the quick-test synthetic-activation
 *                               injection (use real embeddings instead).
 *     TR_VIT_DEBUG              Per-stage block prints (in tr_tensor.c).
 *
 *   FPGA_EMUL is set by the FPGA compile script (comp_app_*.cmd), never by hand
 *   — it is how the app distinguishes an FPGA build from an RTL-sim build.
 * ========================================================================== */
#if !defined(VIT_FULL_RUN) && !defined(SIM_QUICK_TEST)
#  if defined(FPGA_EMUL)
#    define VIT_FULL_RUN     /* FPGA: run the full model in real time */
#  else
#    define SIM_QUICK_TEST   /* sim guard: avoid a multi-hour RTL run by default */
#  endif
#endif

/*
 * On the FPGA (FPGA_EMUL build) the weights are not in DDR at power-up, so they
 * must be streamed in over the pyshell UART link.  In simulation they are
 * preloaded via $readmemh, so the default (no DDR_UART_LOAD) is correct there.
 * Opt out with -DDDR_HOST_PRELOAD if a host script populates DDR before release.
 */
#if defined(FPGA_EMUL) && !defined(DDR_UART_LOAD) && !defined(DDR_HOST_PRELOAD)
#define DDR_UART_LOAD
#endif

/*
 * Residency sentinel: a magic word stamped just past the weight blob after a
 * genuine UART load.  DDR2 powers up with *random* contents, so a "weights are
 * already there" heuristic based on reading back real weight data is unsafe —
 * random data can look non-zero.  We only skip the slow reload when this exact
 * marker is present, which is written solely on a successful load.
 */
#define DDR_WEIGHTS_SENTINEL_ADDR   (DDR_WEIGHT_BASE + VIT_WEIGHT_TOTAL_BYTES)
#define DDR_WEIGHTS_SENTINEL_MAGIC  0x56495444u   /* 'VITD' */

/*
 * Real-image input.  The host tool gen_image.py quantises an image into
 * VIT_N_PATCHES * VIT_PATCH_PIXELS INT8 patch values (image_hex.txt), streamed
 * to DDR just past the weight blob (+sentinel).  Each patch is then fed to the
 * on-device INT8 patch-embedding matmul, exactly as the tool's reference.
 * Re-streamed every run (unlike the cached weights) since the image changes.
 */
#define VIT_IMAGE_BYTES  (196u * 768u)                                  /* 150528 */
#define DDR_ADDR_IMAGE   (DDR_WEIGHT_BASE + VIT_WEIGHT_TOTAL_BYTES + 4096u)

/*
 * How many bytes of the weight blob to stream into DDR (see DDR_LOAD_BYTES in
 * the flag reference above).  Auto-sized by run mode: the quick-test runs only
 * 1 encoder block, so it needs nothing past the end of layer 0 (~820 KB, a
 * ~2-3 min load vs ~15-20 min for the full 5.69 MB), and its result is still
 * valid.  The size is baked into the residency sentinel, so changing it forces
 * a fresh (complete) reload.
 */
#ifndef DDR_LOAD_BYTES
#  ifdef SIM_QUICK_TEST
#    define DDR_LOAD_BYTES  (DDR_LAYER0_BASE + DDR_LAYER_STRIDE)  /* quick-test: layer 0 only ≈ 820 KB */
#  else
#    define DDR_LOAD_BYTES  VIT_WEIGHT_TOTAL_BYTES               /* full model: all weights */
#  endif
#endif

/* ── Activation buffer (row-major, token × dim) ─────────────────────────── */

static int8_t x[VIT_SEQ_LEN * VIT_DIM];   /* ≈ 38 KB */

#define X(s, d)  x[(s) * VIT_DIM + (d)]

/* ── Patch extraction ────────────────────────────────────────────────────── */

#define VIT_PATCH_SIZE   16
#define VIT_IMG_W        224
#define VIT_PATCH_PIXELS (VIT_PATCH_SIZE * VIT_PATCH_SIZE * 3)   /* 768 */
#define VIT_N_PATCH_ROWS (VIT_IMG_W / VIT_PATCH_SIZE)            /* 14  */
#define VIT_N_PATCHES    (VIT_N_PATCH_ROWS * VIT_N_PATCH_ROWS)   /* 196 */

static void extract_patch(const uint8_t *img, int ph, int pw,
                          int8_t *patch_out)
{
    int idx = 0;
    for (int row = 0; row < VIT_PATCH_SIZE; row++) {
        for (int col = 0; col < VIT_PATCH_SIZE; col++) {
            int base = ((ph * VIT_PATCH_SIZE + row) * VIT_IMG_W
                        + (pw * VIT_PATCH_SIZE + col)) * 3;
            for (int c = 0; c < 3; c++)
                patch_out[idx++] = (int8_t)((int)img[base + c] - 128);
        }
    }
}

/* ── Per-layer config builder ────────────────────────────────────────────── */

static TrVitBlockCfg make_layer_cfg(int i)
{
    TrVitBlockCfg cfg;
    cfg.seq_len        = VIT_SEQ_LEN;
    cfg.dim            = VIT_DIM;
    cfg.n_heads        = VIT_N_HEADS;
    cfg.ffn_dim        = VIT_FFN_DIM;
    cfg.proj_mult      = LAYER_PROJ_MULT[i];
    cfg.proj_shift     = LAYER_PROJ_SHIFT[i];
    cfg.score_mult     = LAYER_SCORE_MULT[i];
    cfg.score_shift    = LAYER_SCORE_SHIFT[i];
    cfg.attn_mult      = LAYER_ATTN_MULT[i];
    cfg.attn_shift     = LAYER_ATTN_SHIFT[i];
    cfg.oproj_mult     = LAYER_OPROJ_MULT[i];
    cfg.oproj_shift    = LAYER_OPROJ_SHIFT[i];
    cfg.ffn_gate_mult  = LAYER_FFN_GATE_MULT[i];
    cfg.ffn_gate_shift = LAYER_FFN_GATE_SHIFT[i];
    cfg.ffn_down_mult  = LAYER_FFN_DOWN_MULT[i];
    cfg.ffn_down_shift = LAYER_FFN_DOWN_SHIFT[i];

    /* Software LayerNorm + bias-add DDR addresses/scales -- see
     * tools/data/weight_layout.h and tools/data/scales.h. */
    cfg.ddr_norm1_w = DDR_ADDR_NORM1_W(i);
    cfg.ddr_norm1_b = DDR_ADDR_NORM1_B(i);
    cfg.ddr_norm2_w = DDR_ADDR_NORM2_W(i);
    cfg.ddr_norm2_b = DDR_ADDR_NORM2_B(i);
    cfg.ddr_b_Q     = DDR_ADDR_B_Q(i);
    cfg.ddr_b_K     = DDR_ADDR_B_K(i);
    cfg.ddr_b_V     = DDR_ADDR_B_V(i);
    cfg.ddr_b_O     = DDR_ADDR_B_O(i);
    cfg.ddr_b_gate  = DDR_ADDR_B_GATE(i);
    cfg.ddr_b_down  = DDR_ADDR_B_DOWN(i);
    cfg.ln1_scale       = LN_SCALE_LN1[i];
    cfg.ln2_scale       = LN_SCALE_LN2[i];
    cfg.proj_scale      = OP_SCALE_PROJ[i];
    cfg.oproj_scale     = OP_SCALE_OPROJ[i];
    cfg.ffn_gate_scale  = OP_SCALE_FC1[i];
    cfg.ffn_down_scale  = OP_SCALE_FC2[i];
    return cfg;
}

/* ── DDR helpers ─────────────────────────────────────────────────────────── */

/* Load exactly `num_words` words (must be multiple of 4) from a DDR byte
 * address into a local TCDM buffer.  Wrapper to hide the volatile casts. */
static inline void _ddr_read(void *dst, uint32_t ddr_addr, int num_words)
{
    load_from_ddr((volatile unsigned int *)dst,
                  (volatile unsigned int)ddr_addr,
                  num_words, 0);
}

/* ── Entry point ─────────────────────────────────────────────────────────── */

int main(void)
{
    bm_printf("\n=== VIT-TINY INFERENCE (%d layers, seq=%d, dim=%d) ===\n",
              VIT_N_LAYERS, VIT_SEQ_LEN, VIT_DIM);
    tr_tensor_init();

    int s, d, ph, pw, i;

    /* Cycle-count profiling.  The counter is 32-bit and wraps ~7 min at 10 MHz,
     * so each phase/block is timed separately (all well under a wrap) and summed
     * in 64-bit.  10 MHz → 10000 cycles/ms.  The weight load is not timed here
     * (it is UART-bound and already wall-clock-timed by the pyshell bar). */
    unsigned int _c0, _c1, _dc;
    unsigned int _ms_embed = 0, _ms_blocks = 0, _ms_head = 0;  /* 10000 cyc/ms @10MHz */
    /* Counter is enabled AFTER the weight load (below), not here — the one-time
     * UART load exceeds the counter's 2^32 range and it saturates rather than
     * wraps. */

    /* ── Step 1: Initialise DDR and load weights ────────────────────────── */
    bm_printf("[DDR] Initialising DDR...\n");
    init_ddr();   /* always needed: waits for DDR calibration (FPGA) or returns
                   * immediately with PSD_DDR fast-sim model */

    /*
     * Weight residency probe + load.
     *
     *   - Simulation: weights are already in DDR at time 0 ($readmemh in
     *     sim_psd_ddr_intrfc.v via +define+SIM_PRELOAD_DDR), so the probe passes
     *     immediately and no UART transfer happens.
     *   - FPGA (DDR_UART_LOAD): DDR is empty at power-up, so we stream
     *     weights_hex.txt into DDR over the pyshell UART link.  DDR contents
     *     persist across core resets, so on subsequent runs (no power cycle) the
     *     residency sentinel matches and we skip the slow (~15-20 min at 115200
     *     baud) transfer.  The sentinel (not raw weight data) is used because
     *     DDR2 powers up with random contents that could otherwise look valid.
     *
     * Either way, W_Q[0] is read back afterwards as a sanity check: a broken
     * load or address mapping reads all-zero, which would otherwise turn the
     * whole model into an undetected no-op.
     */
    int have_image = 0;   /* set once the real image is streamed to DDR */
    {
        int8_t wq0[VIT_DIM];
        int nz = 0;

#ifdef DDR_UART_LOAD
        unsigned int sentinel[4] = {0, 0, 0, 0};
        load_from_ddr((volatile unsigned int *)sentinel,
                      DDR_WEIGHTS_SENTINEL_ADDR, 4, /*do_print=*/0);

        /* Resident only if the magic AND the same load size were stamped. */
        if (sentinel[0] != DDR_WEIGHTS_SENTINEL_MAGIC ||
            sentinel[1] != (unsigned int)DDR_LOAD_BYTES) {
            bm_printf("[DDR] Loading weights via UART (%u bytes)... one-time; "
                      "DDR persists across resets\n", (unsigned)DDR_LOAD_BYTES);
            int fid = bm_fopen_r("app_src_dir/weights_hex.txt");
            if (fid < 0) {
                bm_printf("[DDR] ERROR: could not open weights_hex.txt\n");
                sim_finish();
                return 1;
            }
            ddr_store_from_hex_file(fid, (int)DDR_LOAD_BYTES,
                                    DDR_WEIGHT_BASE, /*do_print=*/0);
            bm_fclose(fid);
            /* Stamp the residency sentinel (magic + load size) so later runs
             * with the same size skip the reload, but a size change reloads. */
            unsigned int mark[4] = {DDR_WEIGHTS_SENTINEL_MAGIC,
                                    (unsigned int)DDR_LOAD_BYTES, 0, 0};
            store_to_ddr((volatile unsigned int *)mark,
                         DDR_WEIGHTS_SENTINEL_ADDR, 4, /*do_print=*/0);
            bm_printf("[DDR] Weights loaded via UART.\n");
        } else {
            bm_printf("[DDR] Weights already resident (sentinel OK, %u B) — skipping UART load.\n",
                      (unsigned)DDR_LOAD_BYTES);
        }
#else
        bm_printf("[DDR] Weights preloaded (skipping UART transfer).\n");
#endif /* DDR_UART_LOAD */

#ifdef DDR_UART_LOAD
        /* Stream the real image (INT8 patches from gen_image.py) to DDR — every
         * run, since the image changes.  Missing file → fall back to the zero
         * placeholder patches (degenerate functional test). */
        {
            int ifid = bm_fopen_r("app_src_dir/image_hex.txt");
            if (ifid >= 0) {
                ddr_store_from_hex_file(ifid, (int)VIT_IMAGE_BYTES,
                                        DDR_ADDR_IMAGE, /*do_print=*/0);
                bm_fclose(ifid);
                have_image = 1;
                bm_printf("[IMG] Real image loaded to DDR (%u B INT8 patches).\n",
                          (unsigned)VIT_IMAGE_BYTES);
            } else {
                bm_printf("[IMG] no image_hex.txt — using zero placeholder patches.\n");
            }
        }
#elif defined(SIM_PRELOAD_DDR)
        /* Sim: the image was $readmemh'd into DDR alongside the weights at
         * time 0 (see tools/scripts/vit_tiny/gen_ddr_sim_mem.py --image),
         * placed at DDR_ADDR_IMAGE — nothing to stream, just trust it's there.
         * Requires SIM_PRELOAD_DDR passed via BOTH XRUN_FLAGS (RTL $readmemh)
         * and INCDIR (this check) — see docs/apps/vit_inference.md. */
        have_image = 1;
        bm_printf("[IMG] Using $readmemh-preloaded image at DDR_ADDR_IMAGE.\n");
#endif /* DDR_UART_LOAD */

        /* Sanity check: a broken load / address mapping reads W_Q[0] back as
         * all-zero, which would silently turn the model into a no-op. */
        _ddr_read(wq0, DDR_ADDR_W_Q(0), 16 / 4);   /* first 16 bytes = 4 words */
        for (d = 0; d < 16; d++) if (wq0[d]) { nz = 1; break; }

        if (!nz) {
            bm_printf("[DDR] FATAL: W_Q[0] reads all-zero — weight preload/addressing broken.\n");
            sim_finish();
            return 1;
        }
        bm_printf("[DDR] Weight sanity OK (W_Q[0][:4] = %d %d %d %d)\n",
                  (int)wq0[0], (int)wq0[1], (int)wq0[2], (int)wq0[3]);
    }

    /*
     * SIM_QUICK_TEST (default — see top of file; disable with -DVIT_FULL_RUN):
     *   - 1 patch embedded (instead of 196) to exercise the DDR→matmul path.
     *   - 1 encoder block (instead of 12).
     *   - 4 classification scores computed.
     *   - synthetic activations injected (Step 5b) so the datapath is non-trivial.
     */
#ifdef SIM_QUICK_TEST
/* Shrink every loop dimension so one full pipeline pass finishes quickly.
 * seq_len=4 → 4×24=96 RMSNorm XLR2 calls per block (vs 4,728 at full seq). */
#define _N_PATCHES_RUN   1
#define _N_BLOCKS_RUN    1
#define _N_CLASSES_RUN   4
#define _SEQ_LEN_RUN     4
    bm_printf("[SIM] Quick-test mode: %d patch(es), %d block(s), seq=%d, %d class(es)\n",
              _N_PATCHES_RUN, _N_BLOCKS_RUN, _SEQ_LEN_RUN, _N_CLASSES_RUN);
#else
#define _N_PATCHES_RUN   VIT_N_PATCHES
#define _N_BLOCKS_RUN    VIT_N_LAYERS
#define _N_CLASSES_RUN   VIT_N_CLASSES
#define _SEQ_LEN_RUN     VIT_SEQ_LEN
#endif

#ifdef TR_DEEP_DEBUG
/* tr_vit_block_ddr's own internal dumps only ever inspect block 0 (see its
 * _dbg_active) -- but we still run block 1 too, for a boundary check: block
 * 0's own x_out[token] dump (below, at the end of its run) IS block 1's
 * input, so the only new data point block 1 adds is its OWN x_out[token]
 * (dumped from here, after the loop iteration, not from inside
 * tr_vit_block_ddr). That's enough to tell a cross-block state/indexing bug
 * (e.g. wrong per-layer DDR weight address) apart from a bug specific to
 * block 0's own internals, without paying for blocks 2..11
 * (~49.5s/block on FPGA -- 2 blocks here instead of 1 still fits the same
 * debug-run budget blocks 3+ would blow). */
#undef _N_BLOCKS_RUN
#define _N_BLOCKS_RUN 2
#ifndef TR_DEBUG_TOKEN
#define TR_DEBUG_TOKEN 1
#endif
#endif

    /* ── Step 2–3: Patch extraction + embedding ──────────────────────────── */
    /* Enable the cycle counter in WRAP mode (see enable_cycle_count): 32-bit
     * end-start deltas are then valid for any phase shorter than 2^32 cycles
     * (~7 min at 10 MHz), which every phase here is — no per-phase reset needed. */
    ENABLE_CYCLE_COUNT;
    GET_CYCLE_COUNT_START(_c0);
    bm_printf("[PATCH] Embedding %d patch(es)...\n", _N_PATCHES_RUN);
    {
        int8_t patch[VIT_PATCH_PIXELS];    /* 768 B on stack */
        int n_done = 0;

        for (ph = 0; ph < VIT_N_PATCH_ROWS && n_done < _N_PATCHES_RUN; ph++) {
            for (pw = 0; pw < VIT_N_PATCH_ROWS && n_done < _N_PATCHES_RUN; pw++) {
                int tok = ph * VIT_N_PATCH_ROWS + pw + 1;  /* tokens 1..196 */

                /* Real image patch from DDR (INT8), else zero placeholder.
                 * Patch index n_done matches gen_image.py's row-major order. */
                if (have_image)
                    _ddr_read(patch, DDR_ADDR_IMAGE + (uint32_t)n_done * VIT_PATCH_PIXELS,
                              VIT_PATCH_PIXELS / 4);
                else
                    for (d = 0; d < VIT_PATCH_PIXELS; d++) patch[d] = 0;

                tr_matmul_ddr(DDR_ADDR_W_PATCH, patch, &X(tok, 0),
                              VIT_DIM, VIT_PATCH_PIXELS,
                              PATCH_MULT, PATCH_SHIFT);
                /* Bias-add (software, RISC-V core) -- previously omitted
                 * entirely, see docs/platform/known_issues.md. Streamed from DDR
                 * (not preloaded) to keep this app's added TCDM footprint
                 * small -- see tr_vit_block_ddr's TCDM budget note. */
                tr_sw_add_bias_ddr(&X(tok, 0), DDR_ADDR_PATCH_B, VIT_DIM, OP_SCALE_PATCH_EMBED);
                n_done++;
            }
        }
    }
    bm_printf("[PATCH] Done. x[1][:4] = %d %d %d %d\n",
              (int)X(1,0), (int)X(1,1), (int)X(1,2), (int)X(1,3));

    /* ── Step 4: Prepend CLS token ──────────────────────────────────────── */
    _ddr_read(&X(0, 0), DDR_ADDR_CLS_TOKEN, VIT_DIM / 4);
    bm_printf("[CLS]   x[0][:4] = %d %d %d %d\n",
              (int)X(0,0), (int)X(0,1), (int)X(0,2), (int)X(0,3));

    /* ── Step 5: Add positional embeddings ──────────────────────────────── */
    {
        int8_t pe_row[VIT_DIM];
        for (s = 0; s < VIT_SEQ_LEN; s++) {
            _ddr_read(pe_row,
                      DDR_ADDR_POS_EMBED + (uint32_t)s * (uint32_t)VIT_DIM,
                      VIT_DIM / 4);
            tr_add(&X(s, 0), pe_row, VIT_DIM);
        }
    }
    GET_CYCLE_COUNT_END(_c1);
    _dc = _c1 - _c0;
    _ms_embed = _dc / 10000u;
    bm_printf("[POS]   x[0][:4] = %d %d %d %d\n",
              (int)X(0,0), (int)X(0,1), (int)X(0,2), (int)X(0,3));
    bm_printf("[PROFILE] embed: %u cyc (~%u ms)\n", _dc, _ms_embed);

    /* ── Step 5b: Synthetic activations (SIMULATION FUNCTIONAL TEST ONLY) ──
     * The real pipeline above produces small activations (zero placeholder
     * image + small pos/cls), whose per-8-group Σx² falls below the hardware
     * RMSNorm valid range (~3000).  rmsnorm_hw then collapses to ~0, zeroing
     * Q/K/V and making the encoder block a no-op — so it cannot verify the
     * attention/FFN datapath against the DDR-streamed weights.
     *
     * To exercise the datapath, overwrite x[] with deterministic values in
     * [-64,64] (Σx² per group ≈ 10900 ≫ 3000), mirroring vit_block_test.
     * This proves the DDR-weight matmul + flash-attn + FFN produce sensible
     * non-zero, layer-dependent output.  Auto-enabled under SIM_QUICK_TEST;
     * define SIM_NO_SYNTH_ACTIVATIONS to keep the real (degenerate) inputs.
     * Never compiled into the FPGA / full-inference build. */
#if defined(SIM_QUICK_TEST) && !defined(SIM_NO_SYNTH_ACTIVATIONS)
    {
        uint32_t lcg = 0x1234567u;   /* fixed seed → reproducible */
        for (s = 0; s < _SEQ_LEN_RUN; s++)
            for (d = 0; d < VIT_DIM; d++) {
                lcg = lcg * 1103515245u + 12345u;     /* glibc LCG */
                int v = (int)((lcg >> 16) % 129u) - 64;  /* [-64, 64] */
                X(s, d) = (int8_t)v;
            }
        bm_printf("[SIM] Injected synthetic activations in [-64,64] "
                  "(x[0][:4] = %d %d %d %d)\n",
                  (int)X(0,0), (int)X(0,1), (int)X(0,2), (int)X(0,3));
    }
#endif

    /* ── Step 6: Encoder blocks ──────────────────────────────────────────── */
    for (i = 0; i < _N_BLOCKS_RUN; i++) {
        bm_printf("[BLOCK %d] Running encoder layer %d (seq=%d)...\n",
                  i, i, _SEQ_LEN_RUN);
        TrVitBlockCfg cfg = make_layer_cfg(i);
        cfg.seq_len = _SEQ_LEN_RUN;   /* shrink for SIM_QUICK_TEST */
        GET_CYCLE_COUNT_START(_c0);
        tr_vit_block_ddr(x,
                         DDR_ADDR_W_Q(i),    DDR_ADDR_W_K(i),
                         DDR_ADDR_W_V(i),    DDR_ADDR_W_O(i),
                         DDR_ADDR_W_GATE(i), DDR_ADDR_W_DOWN(i),
                         &cfg);
        GET_CYCLE_COUNT_END(_c1);
        _dc = _c1 - _c0;
        _ms_blocks += _dc / 10000u;
        bm_printf("[BLOCK %d] x[0][:4] = %d %d %d %d  (%u cyc, ~%u ms)\n",
                  i, (int)X(0,0), (int)X(0,1), (int)X(0,2), (int)X(0,3),
                  _dc, _dc / 10000u);

#ifdef TR_DEEP_DEBUG
        /* Boundary check for block 1: block 0's own x_out[token] dump
         * (printed from inside tr_vit_block_ddr, at the end of its block-0
         * run) IS block 1's input -- already captured, no need to repeat it
         * here. This is the one new data point block 1 adds: its output for
         * the same token, in the same [DEEPDBG] format the reference-diff
         * tooling already parses. Deliberately NOT dumping block 1's
         * internals (X_norm/K_buf/... inside tr_vit_block_ddr only ever
         * fire for block 0) -- if this doesn't match the reference, the
         * next step is extending _dbg_active for block 1 too and re-running,
         * not re-deriving anything from this print alone. */
        if (i == 1) {
            bm_printf("[DEEPDBG] x_out[token] (post block 1: attn+oproj+ffn) (%d):",
                      VIT_DIM);
            for (d = 0; d < VIT_DIM; d++) {
                if (d % 16 == 0) bm_printf("\n  ");
                bm_printf(" %d", (int)X(TR_DEBUG_TOKEN, d));
            }
            bm_printf("\n");
            bm_printf("[DEEPDBG] === stopping after block 1 ===\n");
        }
#endif
    }

    /* ── Step 7: Classification head on CLS token ───────────────────────── */
    bm_printf("[HEAD] Computing %d score(s)...\n", _N_CLASSES_RUN);
    GET_CYCLE_COUNT_START(_c0);
    {
        static int8_t head_row_buf[4 * VIT_DIM];   /* 768 B */
        static int8_t cls_norm[VIT_DIM];           /* 192 B */
        static float norm_w[VIT_DIM], norm_b[VIT_DIM];
        int pred = 0;
        int32_t best = 0;   /* initialised on the first class (cls+m == 0) */
        int cls;

        /* Final LayerNorm before the head (software, RISC-V core) — the
         * pretrained head's weights were trained expecting real-LayerNorm-
         * normalized input (mean-subtract, variance-normalize, learned
         * affine); the HW RMSNorm-per-8-group primitive has neither and was
         * measured to collapse accuracy to 0% (docs/platform/known_issues.md).
         *
         * W_head is used as-is (int8, not dequantized): scaling every
         * class's accumulator by the same positive constant (the missing
         * weight_scale) does not change the argmax. W_head's bias is not yet
         * added here (a per-class additive term, unlike the uniform-scalar
         * weight case) — a known simplification, see docs/platform/known_issues.md. */
        {
            float norm_scale = LN_SCALE_FINAL_NORM;
            _ddr_read((void *)norm_w, DDR_ADDR_NORM_WEIGHT, VIT_DIM);
            _ddr_read((void *)norm_b, DDR_ADDR_NORM_BIAS, VIT_DIM);
            tr_sw_layernorm(&X(0, 0), cls_norm, VIT_DIM, norm_w, norm_b, norm_scale);
        }

        for (cls = 0; cls < _N_CLASSES_RUN; cls += 4) {
            int rm = (_N_CLASSES_RUN - cls < 4) ? _N_CLASSES_RUN - cls : 4;
            _ddr_read(head_row_buf,
                      DDR_ADDR_W_HEAD + (uint32_t)cls * (uint32_t)VIT_DIM,
                      rm * VIT_DIM / 4);
            for (int m = 0; m < rm; m++) {
                int32_t acc = 0;
                for (d = 0; d < VIT_DIM; d++)
                    acc += (int32_t)head_row_buf[m * VIT_DIM + d] * (int32_t)cls_norm[d];
                /* Argmax on the fly — avoids a full scores[VIT_N_CLASSES] buffer. */
                if ((cls + m) == 0 || acc > best) { best = acc; pred = cls + m; }
            }
        }

        bm_printf("[RESULT] Best of first %d classes: class %d  (score: %d)\n",
                  _N_CLASSES_RUN, pred, (int)best);
    }
    GET_CYCLE_COUNT_END(_c1);
    _ms_head = (_c1 - _c0) / 10000u;

    /* ── Profiling summary (compute only; excludes the UART weight load) ──── */
    {
        unsigned int total_ms = _ms_embed + _ms_blocks + _ms_head;
        bm_printf("[PROFILE] ---- compute time summary (10 MHz) ----\n");
        bm_printf("[PROFILE] embed    : ~%u ms\n", _ms_embed);
        bm_printf("[PROFILE] %d block(s): ~%u ms  (~%u ms/block)\n",
                  _N_BLOCKS_RUN, _ms_blocks, _ms_blocks / (unsigned)_N_BLOCKS_RUN);
        bm_printf("[PROFILE] head     : ~%u ms\n", _ms_head);
        bm_printf("[PROFILE] TOTAL    : ~%u ms  (~%u s)\n", total_ms, total_ms / 1000u);
    }

    bm_printf("=== VIT-TINY INFERENCE FINISH ===\n");
    sim_finish();
    return 0;
}