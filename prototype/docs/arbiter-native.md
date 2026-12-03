# 裁決模型（arbiter）的自有格式與計算規格

n-gram＋charlm 沒把握時（第一、二名的分數很接近），交給一個小型通用語言模型重新決定。
效果與參數的來源見 `llm-arbiter.md`。這是**選用的擴充元件**，不屬於標準級，預設不安裝（2026-12-03 決定）。

參考實作是 `prototype/bopogram/arbiter.py`（numpy），Rust 引擎照本文件實作，
用 `prototype/tools/arbiter_vectors.py` 產生的測試向量驗收。算術規則與 charlm 相同（`charlm-native.md`）：
8 位元整數乘積精確計算，步驟之間是 f32，步驟內部用 f64，結果捨入成 f32 一次。

## 檔案

| 檔案 | 位置 | 說明 |
|---|---|---|
| `arbiter.bin` | `~/bopogram-data/neural/export/arbiter-qwen3-0.6b/` | 權重（約 598 MB） |
| `arbiter-tokenizer.json` | 同上 | 分詞表：`{"vocab": {token: id}, "merges": ["a b", ...]}`，merges 依優先順序 |
| `LICENSE-arbiter` | 同上 | 模型的授權（Qwen3-0.6B-Base，Apache-2.0），隨元件一起散布 |
| `training/neural/export_arbiter.py` | repo | 從 Hugging Face 格式匯出 |
| `arbiter_vectors.jsonl` | `~/bopogram-data/golden/` | 測試向量 |

模型：Qwen3-0.6B-Base。28 層、`d_model` 1024、16 個 query head、8 個 key/value head（每 2 個 query head 共用一組）、
`head_dim` 128、`d_ff` 3072、詞表 151,936、RMSNorm eps 1e-6、RoPE θ = 1,000,000，輸出層與 embedding 共用權重，
所有線性層沒有 bias。

### `arbiter.bin`

```
0   8 bytes   magic  "BPARB" 00 00 01
8   u32 LE    標頭長度 n
12  n bytes   標頭（UTF-8 JSON）
    資料區從 12 + n 之後第一個 64 的倍數開始；每個張量的 offset 相對資料區開頭，也對齊 64
```

標頭：`{"format": 1, "arch": "qwen3", "source", "d_model", "n_layers", "n_heads", "n_kv_heads", "head_dim", "d_ff",
"vocab", "rms_eps", "rope_theta", "start", "tensors": [{"name", "dtype": "i8"|"f32", "shape", "offset"}]}`。
`start` 是起始 token（`<|endoftext|>`，151643）。張量都是 row-major、little-endian。

| 張量 | 型別 | 形狀 |
|---|---|---|
| `emb.q`、`emb.scale` | i8、f32 | [151936, 1024]、[151936] |
| `{i}.attn_norm.w`、`{i}.mlp_norm.w` | f32 | [1024] |
| `{i}.q.q`、`.scale` | i8、f32 | [2048, 1024]、[2048] |
| `{i}.k.q`、`{i}.v.q`（各有 `.scale`） | | [1024, 1024]、[1024] |
| `{i}.o.q`、`.scale` | | [1024, 2048]、[1024] |
| `{i}.q_norm.w`、`{i}.k_norm.w` | f32 | [128] |
| `{i}.gate.q`、`{i}.up.q`（各有 `.scale`） | | [3072, 1024]、[3072] |
| `{i}.down.q`、`.scale` | | [1024, 3072]、[1024] |
| `norm.w` | f32 | [1024] |

`{i}` 是 0 到 27。權重量化與 charlm 相同：每一列 `scale = max|列| / 127`（全 0 的列為 1），
`q = round(w / scale)`，round 是「0.5 遠離 0」。

## 分詞（byte-level BPE，與 Qwen 的分詞器逐 token 相同）

1. 文字先做 Unicode **NFC** 正規化。
2. **前置切分**：從頭開始，在每個位置依序試下面幾條，第一條成立的就切下來（等同 Qwen 的正規表示式
   `(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\r\n\p{L}\p{N}]?\p{L}+|\p{N}| ?[^\s\p{L}\p{N}]+[\r\n]*|\s*[\r\n]+|\s+(?!\S)|\s+`）。
   字母 L = Unicode 類別 L*；數字 N = 類別 N*；空白 = Unicode White_Space；「其他」= 都不是。
   1. `'s 't 're 've 'm 'll 'd`（不分大小寫，撇號是 ASCII `'`）。
   2. 一串字母；或者「一個不是 \r、\n、字母、數字的字元」後面接一串字母（例：「，我們」是一段，「 hello」是一段）。
   3. 一個數字字元（數字一個一個切）。
   4. 可有可無的一個 ASCII 空白，接一串「其他」（至少一個），再接任意個 \r、\n。
   5. 一串空白（取到最長）：其中有 \r 或 \n 時，切到最後一個 \r／\n 為止。
   6. 同一串空白沒有換行時：若它在文字結尾，或長度是 1，整串切下；否則留下最後一個空白（切 長度 − 1）。
      （長度 1 且後面接非空白時，第 6、7 條的結果相同：整串。）
   7. 其他情況切一個字元（實際上不會發生）。
3. 每一段轉成 UTF-8 位元組，每個位元組換成 GPT-2 的「可列印替代字元」
   （`!`–`~`、`¡`–`¬`、`®`–`ÿ` 對應自己；其餘 0–255 依序對應 U+0100 起的字元）。
4. **BPE**：反覆找相鄰兩個符號中，`merges` 排名最前（索引最小）的一對；把那一對在整段中由左到右、不重疊地全部合併；
   直到沒有任何一對在 `merges` 裡。每個符號用 `vocab` 換成 id。

測試向量 `kind: "tokens"` 有各種邊界情況（全形空白、表情符號、組合字元、\x1c、連續空白、換行）。
原型對 11 萬句（開發集、有前文的開發集、測試集的前文與候選）與 Hugging Face 的分詞器逐 token 比對，完全相同。

## 輸入

1. **前文窗口** `context_window(text)`：`text` 是游標前的文字（與 charlm 用的相同來源）。
   不超過 300 字就全部用；超過時從第 `(len / 150 − 1) × 150` 個字開始（整數除法），保留 150–300 字。
   切點只在每多 150 字時移動一次，所以文字往後增加時，前文的快取大多仍然有效。
2. `ctx = [start] + encode(窗口)`；每個候選 `seq = ctx + encode(候選)`。前文與候選**分開**分詞
   （兩者交界不合併成同一個 token），前文的狀態才能快取。
3. `first = len(ctx) − 1`；分數 = Σ ln P(seq[i+1] | seq[0..i])，i 從 `first` 到 `len(seq) − 2`，依序以 f64 相加。
   候選分詞後是空的時候分數為 0。

## 計算

| 步驟 | 定義 |
|---|---|
| embedding | `x[p] = f32(emb.q[id] × emb.scale[id])`（f64 乘法） |
| RMSNorm | f64：`x / sqrt(mean(x²) + eps) × w`，結果捨入成 f32 |
| 量化線性層 | 見下（**輸入分組量化**，與 charlm 不同） |
| q、k、v | `h = RMSNorm(x, attn_norm)`；`q = Q(h)` 切成 16 個 head、`k = K(h)`、`v = V(h)` 各 8 個 head，每個 128 維 |
| q／k norm | 每個 head 各自做 RMSNorm（權重 `q_norm`／`k_norm`，128 維） |
| RoPE | 位置 p（序列中的索引，從 0 開始，`start` 是 0）；j = 0..63：`inv = 1 / θ^(2j/128)`、`a = p × inv`（f64）。`x'[j] = x[j]·cos a − x[j+64]·sin a`，`x'[j+64] = x[j+64]·cos a + x[j]·sin a`（f64，結果捨入成 f32）。q 與 k 都做 |
| 注意力 | query head h 用 key/value head `h / 2`（整數除法）；其餘與 charlm 相同：分數 `f32(f32(q·k) / sqrt(128))`、因果遮罩、`e = f32(exp(s − max))`、`p = f32(e / Σe)`、輸出 `f32(Σ p·v)`（皆 f64） |
| block | `x = x + O(attn)`；`h = RMSNorm(x, mlp_norm)`；`x = x + Down(f32(silu(Gate(h)) × Up(h)))`，silu(g) = g / (1 + exp(−g))（f64）；加法是 f32 |
| 輸出 | `h = RMSNorm(x, norm)`；`logits = E(h)`（量化線性層，權重 `emb.q`／`emb.scale`）；f64：`logp = logit[目標] − logsumexp(logits)` |

**量化線性層** `y = W x`，W 是 `.q`（[out, in]）與 `.scale`：

1. 每個位置的輸入向量 x（f32）切成每組 **128** 個值。每組：`sx[g] = f32(max|x_g| / 127)`（f64 除法），
   為 0 時把除數當成 1；`qx = clamp(round(x / sx[g]), −127, 127)`，除法用 f64，round 是「0.5 遠離 0」。
2. 每組 `acc[g] = Σ qx·q`（i32，最大 127 × 127 × 128，精確）。
3. `y[j] = f32((Σ_g acc[g] × sx[g]) × scale[j])`：f64，g 由小到大依序相加。

為什麼分組：Qwen 的殘差中有少數維度高達約 6,800，整個向量共用一個尺度時，其他維度只剩幾個量化級距。
每 128 個一組時，分數與 fp32 的差距減半，80 組候選挑出的第一名與 fp32 全部相同（整個向量一組時 78/80）。

## 前綴快取（建議，不影響結果）

與 charlm 相同：每層的 K（RoPE 之後）、V 與最後的 `h` 可以留著，給開頭相同的序列使用，
`ln P` 也一起保留。前文在送出文字時逐步加進快取；裁決時只算候選的 token。
5 個候選建成前綴樹時，平均只要算 26 個 token（P95 52）。
每個 token 的 K、V 共 28 層 × 2 × 1024 × 4 bytes ≈ 229 KB（f32），300 字的前文約 50 MB。

## 什麼時候裁決（`engine.py` 的 `arbitrate`）

charlm 重排算出每個結果的合計分數 `z = n-gram ＋ weight × charlm ＋ 最近用詞加分`（`charlm-native.md`）之後：

1. 前文（傳給重排的同一段文字）長度 < `short_context`（20 字）用 `short` 設定，否則用 `long` 設定。
2. `z` 的第一名與第二名相差 > `margin` 時，照原本的選擇。
3. 否則對同一批結果（最多 5 個）算裁決分數 `a`，改選 `z + weight × a` 最高者（同分取較前面的）。
4. 之後才套用正式模式的的／地／得規則（與原本相同）。

設定（`config.json` 的 `arbiter`）：`{"model": "arbiter/arbiter.bin", "short_context": 20,
"short": {"margin": 1.5, "weight": 0.25}, "long": {"margin": 4.0, "weight": 1.0}}`。沒有這一節就不裁決。
這組參數只在 Qwen3-0.6B（int8）上調過，換模型要重新挑。
Windows 的選用模型包（`crates/installer/make_arbiter_pack.py` 產生）把這組參數寫在包裡的 `arbiter.json`；
換模型或重新調參數時，要通知 Windows 端改這個檔（2026-12-03）。
Rust 引擎在輸入法中背景裁決，`serve`／`eval` 仍同步算，所以包含裁決的對照答案照原型的結果比。

## 執行方式（Rust 端的建議）

- 裁決比 charlm 慢很多（Rust 實測：高階桌機每次 P50 54、P95 86 ms，`llm-arbiter.md`），不要讓按鍵等它：組字區先顯示沒有裁決的結果，
  在背景執行緒算完、而且組字內容沒變時，再把組字區換成裁決後的結果。內容變了就丟掉，用新內容重來。
  **已送出的文字不回頭修改**；送出時若裁決還沒算完，可以等待一個很短的上限（例如 150 ms），超過就照原本的選擇。
- 模型約 0.6 GB，載入後常駐。對照答案以「裁決完成後的結果」為準。

## 驗收

`arbiter_vectors.jsonl`：

- `kind: "tokens"`：`pieces`（前置切分）與 `ids` 完全相同。
- `kind: "window"`：長度 `text_len` 的文字，窗口從 `start` 開始。
- `kind: "call"`：`window`、`seqs`、`first` 完全相同；`logp`（每個序列從頭計算）每個值差 ≤ 1e-6。
  第一行另有 `trace`：第一個序列前 8 個位置在 embedding 之後與每一層之後的 `x`（四捨五入到 6 位小數）。

28 層比 charlm 的 6 層深，f64 加法順序造成的 f32 捨入差異比較有機會出現並放大；
遇到超過容許值的行，回報那一行與 `trace` 從哪一層開始不同，兩邊一起看。
