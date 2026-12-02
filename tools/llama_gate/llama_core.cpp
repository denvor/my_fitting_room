// 进程内 llama.cpp 编码核心 —— 独立节点用（不经过 socket，没有第二个进程）。
//
// 与 llama_gate.cpp（服务版）的关系：**同一份解算逻辑，两种壳**。
// 服务版的解算循环在这个文件里被抽成了 core_encode，服务版自己那份保持不动
// （它已经过逐位回归，不该为了复用去动它）。两份的切行规则都对着 keep_rows.py。
//
// 三个不显然的点（与 llama_gate.cpp 头注释同源，别改回去）：
//  1) logits_last 必须给 false。qwen3vl.cpp:126 在最后一层按 inp_out_ids 裁剪，只有标了 logits 的行留下来。
//  2) n_batch 要 ≥ 单个 chunk 的 token 数（人像那 chunk 是 1728），否则 embeddings 缓冲只保留最后一次
//     decode 的内容 —— 所以逐 chunk 收割，不等全部跑完。
//  3) 媒体标记来自 mtmd_context_params.media_marker（本机默认 "<__media__>"）；
//     prompt 里标记数必须等于 bitmap 数，否则 mtmd_tokenize 返回 1。
//
// 为什么节点版要"能放"：服务版靠 systemd 杀进程释放，节点版要 core_close 主动放 ——
// 那 11.87 GB 占着不放，ComfyUI 显存紧张时没人能把它挤下去（实测 torch 的 mem_get_info
// 能看见 ggml 的占用，所以账本对得上）。
//
// 编译：tools/llama_gate/build.sh（同一个 .so 出两个产物：服务 + 核心）

#include "llama.h"
#include "mtmd.h"
#include "mtmd-helper.h"
#include "llama-ext.h"

#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <string>
#include <vector>

static bool read_file(const std::string & p, std::vector<uint8_t> & out) {
    std::ifstream f(p, std::ios::binary);
    if (!f) return false;
    f.seekg(0, std::ios::end);
    const std::streamoff n = f.tellg();
    f.seekg(0, std::ios::beg);
    out.resize(static_cast<size_t>(n));
    if (n > 0) f.read(reinterpret_cast<char *>(out.data()), n);
    return static_cast<size_t>(f.gcount()) == out.size();
}

// 句柄：模型 + mmproj 常驻，context 每请求新建（与服务版一致）。
struct CoreState {
    llama_model * model = nullptr;
    mtmd_context * mctx = nullptr;
    int32_t n_layer = 0;
    int32_t n_embd = 0;
};

extern "C" {

// 载模型 + mmproj。失败返回 0 并把原因写 err（至少留 err_len 字节）。
int64_t core_open(const char * gguf, const char * mmproj, int n_ctx, int n_batch,
                  char * err, int err_len,
                  int32_t * out_n_embd, int32_t * out_n_layer) {
    (void) n_ctx; (void) n_batch;
    auto * st = new CoreState();
    llama_backend_init();
    llama_model_params mp = llama_model_default_params();
    mp.n_gpu_layers = -1;
    llama_model * model = llama_model_load_from_file(gguf, mp);
    if (!model) {
        std::snprintf(err, err_len, "模型载不动：%s", gguf);
        delete st;
        return 0;
    }
    mtmd_context_params cp = mtmd_context_params_default();
    cp.use_gpu = true;
    cp.print_timings = false;
    cp.media_marker = "<__media__>";
    mtmd_context * mctx = mtmd_init_from_file(mmproj, model, cp);
    if (!mctx) {
        std::snprintf(err, err_len, "mmproj 载不动：%s", mmproj);
        llama_model_free(model);
        delete st;
        return 0;
    }
    st->model = model;
    st->mctx = mctx;
    st->n_layer = llama_model_n_layer(model);
    st->n_embd = llama_model_n_embd_out(model);
    *out_n_embd = st->n_embd;
    *out_n_layer = st->n_layer;
    return reinterpret_cast<int64_t>(st);
}

// 跑一次编码，回全序列行数（**不切行**，切行交给 keep_rows.py）。
// meta 写进 meta_out（JSON：{"n_embd":..,"total_rows":..,"chunks":[{kind,n_tokens,ids?}]}），
// 向量写进 out（调用方按 n_ctx * n_embd 分配）。失败返回 -1 并写 err。
int64_t core_encode(int64_t h, const char * prompt,
                    const char ** imgs, int n_imgs,
                    int n_ctx, int n_batch,
                    float * out, int64_t out_cap,
                    int32_t * n_embd, long long * ms,
                    char * err, int err_len,
                    char * meta_out, int meta_len) {
    auto * st = reinterpret_cast<CoreState *>(h);
    const int32_t n_layer = st->n_layer;
    const int32_t n_embd_v = st->n_embd;

    const auto t0 = std::chrono::steady_clock::now();

    mtmd_input_text itext;
    itext.text = prompt;
    itext.text_len = std::strlen(prompt);
    itext.add_special = false;
    itext.parse_special = true;

    std::vector<mtmd_helper_bitmap_wrapper> wraps;
    std::vector<const mtmd_bitmap *> bitmaps;
    for (int i = 0; i < n_imgs; ++i) {
        std::vector<uint8_t> buf;
        if (!read_file(imgs[i], buf)) {
            std::snprintf(err, err_len, "图读不了：%s", imgs[i]);
            return -1;
        }
        wraps.push_back(mtmd_helper_bitmap_init_from_buf(
            st->mctx, buf.data(), buf.size(), false, mtmd_helper_init_opt_default()));
        if (!wraps.back().bitmap) {
            std::snprintf(err, err_len, "第 %d 张图解码失败", i + 1);
            for (auto & w : wraps) if (w.bitmap) mtmd_bitmap_free(w.bitmap);
            return -1;
        }
        bitmaps.push_back(wraps.back().bitmap);
    }

    mtmd_input_chunks * chunks = mtmd_input_chunks_init();
    if (mtmd_tokenize(st->mctx, chunks, &itext, bitmaps.data(), bitmaps.size())) {
        std::snprintf(err, err_len, "mtmd_tokenize 失败（prompt 里的媒体标记数要与图数相等）");
        mtmd_input_chunks_free(chunks);
        for (auto & w : wraps) if (w.bitmap) mtmd_bitmap_free(w.bitmap);
        return -1;
    }

    llama_context_params lp = llama_context_default_params();
    lp.n_ctx = n_ctx;
    lp.n_batch = n_batch;
    lp.n_ubatch = n_batch;
    lp.pooling_type = LLAMA_POOLING_TYPE_NONE;
    lp.embeddings = true;
    llama_context * ctx = llama_init_from_model(st->model, lp);
    if (!ctx) {
        std::snprintf(err, err_len, "context 建不起来（n_ctx/n_batch 或显存不够）");
        mtmd_input_chunks_free(chunks);
        for (auto & w : wraps) if (w.bitmap) mtmd_bitmap_free(w.bitmap);
        return -1;
    }
    llama_set_embeddings(ctx, true);
    llama_set_embeddings_layer_inp(ctx, static_cast<uint32_t>(n_layer), true);

    const size_t n_chunks = mtmd_input_chunks_size(chunks);
    size_t total_rows = 0;
    std::vector<float> all;
    std::string meta = "{\"n_embd\":" + std::to_string(n_embd_v) + ",\"chunks\":[";
    llama_pos n_past = 0;
    for (size_t i = 0; i < n_chunks; ++i) {
        const mtmd_input_chunk * chunk = mtmd_input_chunks_get(chunks, i);
        const enum mtmd_input_chunk_type type = mtmd_input_chunk_get_type(chunk);
        size_t n_tokens = 0;
        const llama_token * ids = nullptr;
        if (type == MTMD_INPUT_CHUNK_TYPE_TEXT) {
            ids = mtmd_input_chunk_get_tokens_text(chunk, &n_tokens);
        } else {
            n_tokens = mtmd_input_chunk_get_n_tokens(chunk);
        }
        // n_batch 守卫：embeddings 缓冲只有 n_batch 行，chunk 超过它会被拆成多次 decode，
        // 只留最后一次的内容（越界读，而且**静默出错**）。换模型时这个值最容易被忘掉。
        if (n_tokens > static_cast<size_t>(n_batch)) {
            std::snprintf(err, err_len, "第 %zu 段有 %zu 个 token，超过 n_batch=%d（会静默出错）",
                          i, n_tokens, n_batch);
            llama_free(ctx); mtmd_input_chunks_free(chunks);
            for (auto & w : wraps) if (w.bitmap) mtmd_bitmap_free(w.bitmap);
            return -1;
        }
        llama_pos new_past = n_past;
        const int32_t rc = mtmd_helper_eval_chunk_single(
            st->mctx, ctx, chunk, n_past, 0, n_batch, false, &new_past);
        if (rc) {
            std::snprintf(err, err_len, "第 %zu 段解算失败（rc=%d）", i, rc);
            llama_free(ctx); mtmd_input_chunks_free(chunks);
            for (auto & w : wraps) if (w.bitmap) mtmd_bitmap_free(w.bitmap);
            return -1;
        }
        const float * pre = llama_get_embeddings_layer_inp(ctx, static_cast<uint32_t>(n_layer));
        if (!pre) {
            std::snprintf(err, err_len, "拿不到 pre 向量 —— 补丁没生效或 layer_inp 没请求");
            llama_free(ctx); mtmd_input_chunks_free(chunks);
            for (auto & w : wraps) if (w.bitmap) mtmd_bitmap_free(w.bitmap);
            return -1;
        }
        for (size_t t = 0; t < n_tokens; ++t)
            for (int32_t e = 0; e < n_embd_v; ++e)
                all.push_back(pre[t * n_embd_v + e]);
        // meta：切行要靠它重建坐标（ids 是锚点，绝不能写死行号 —— §18 那次整块错 14 行）
        if (i) meta += ",";
        meta += std::string("{\"kind\":") + (ids ? "\"text\"" : "\"image\"") +
                ",\"n_tokens\":" + std::to_string(n_tokens);
        if (ids) {
            meta += ",\"ids\":[";
            for (size_t t = 0; t < n_tokens; ++t) {
                if (t) meta += ",";
                meta += std::to_string(static_cast<long long>(ids[t]));
            }
            meta += "]";
        }
        meta += "}";
        total_rows += n_tokens;
        n_past = new_past;
    }
    llama_free(ctx);
    mtmd_input_chunks_free(chunks);
    for (auto & w : wraps) if (w.bitmap) mtmd_bitmap_free(w.bitmap);

    meta += "],\"total_rows\":" + std::to_string(total_rows) + "}";
    if (static_cast<int>(meta.size()) >= meta_len) {
        std::snprintf(err, err_len, "meta 比调用方给的缓冲长（%zu > %d）", meta.size(), meta_len);
        return -1;
    }
    std::memcpy(meta_out, meta.data(), meta.size() + 1);

    if (all.size() > static_cast<size_t>(out_cap)) {
        std::snprintf(err, err_len, "调用方缓冲不够：要 %zu 只有 %lld",
                      all.size(), static_cast<long long>(out_cap));
        return -1;
    }
    std::memcpy(out, all.data(), all.size() * sizeof(float));
    *n_embd = n_embd_v;
    *ms = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now() - t0).count();
    return static_cast<int64_t>(total_rows);
}

void core_close(int64_t h) {
    auto * st = reinterpret_cast<CoreState *>(h);
    if (!st) return;
    if (st->mctx) mtmd_free(st->mctx);
    if (st->model) llama_model_free(st->model);
    delete st;
    llama_backend_free();
}

}   // extern "C"
