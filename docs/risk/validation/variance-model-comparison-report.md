# 變異數模型比較：VT-GARCH vs VT-GJR vs Yang-Zhang Realized GARCH vs GJR-GARCH-X

日期：2026-12-02
程式：`src/EquityLens.Mathematics/src/equitylens_mathematics/research/variance_model_comparison.py`
（模型：`vt_gjr.py`、`realized_garch.py`、`gjr_garch_x.py`；測試：`tests/test_variance_model_comparison.py`）
輸出：`docs/risk/validation/variance-model-comparison-v3/`
資料：私有 seed `seed-v3-20261105`（Yahoo split-adjusted OHLC + dividend adjusted close）
前置：`var-attribution-report.md`（有限樣本違約率）、`../backtests/five-year-backtest-report.md`（先前 VT-GJR 結果）

## 1. 摘要

> **2026-12-02 後續：** 本報告的 GJR-X 結果屬探索性。事前指定的 long9 長樣本驗證
> （2005–2026，5,268 日，FinMind 日內 OHLC）已複製等權 97.5% 的改善（p ≤ .0001；
> 不與本報告重疊的 2005–2019 子樣本 p = .0004），見 `variance-model-comparison-long9-report.md`。

1. **GJR-GARCH-X（GJR＋前一日 Yang-Zhang 變異數）最好**：等權 95%／97.5% 的 QL 與
   FZ0 都顯著優於 production VT-GARCH（QL p=.008／.003），Holm 校正後仍成立
   （.040／.016）。等權 97.5% 八個年度全部勝出，且違約集中由 C p=.035 改善為 .264。
2. **VT-GJR 次之**：六格點估計全部優於 VT-GARCH；等權 97.5% Holm 校正後顯著（.013）。
   與五年回測報告「等權 95% GJR 常勝」方向一致。
3. **Yang-Zhang Realized GARCH 沒有改善**：只有市值 95% 未校正 p=.040，Holm 後 .238；
   等權打平。在等權軌顯著輸給 GJR-X（95%／97.5% QL p=.018／.016）。
4. **市值軌（台積電 57.8%）四個模型都無顯著差異。** 優勢集中在分散組合。
5. 同一份 Yang-Zhang 資訊，**作為 GJR 的外生項有用，作為 Realized GARCH 的量測方程沒用。**
   個股 QLIKE 中 GJR-X 對 VT-GARCH 9/10 檔點估計改善（3 檔 p<.05），GJR 本身 10 檔皆打平。
6. **不建議直接 promotion。** GJR-X 是本次事後加入的第四個模型，存在規格搜尋風險；
   persistence p95 已達 .994（上限 .995）。建議以 shadow challenger 累積樣本外證據。

## 2. 設計

所有模型共用 production 回測外殼：lookback 252、每 21 個交易日重估、重估之間以
固定參數逐日濾波、標準化殘差 joint-vector FHS（直接呼叫 production
`one_day_distribution`）、每日 10,000 次模擬、相同 per-day seed（namespace `yzrg`）。
只有邊際變異數模型不同，因此配對損失差只反映變異數模型。單元測試斷言 VT-GARCH
replay 與 `es_backtest.collect_forecasts_multi` 逐日一致。

| 代號 | 模型 | 變異數方程（百分比報酬） |
|---|---|---|
| vtgarch | VT-GARCH-t（production） | σ²ₜ = ω + α r²ₜ₋₁ + β σ²ₜ₋₁ |
| vtgjr | VT-GJR-GARCH-t | σ²ₜ = ω + (α + γ·1[rₜ₋₁<0]) r²ₜ₋₁ + β σ²ₜ₋₁ |
| yz_rgarch | Realized GARCH-t（log-linear, Hansen–Huang–Shek 2012） | log hₜ = ω + β log hₜ₋₁ + γ log xₜ₋₁；log xₜ = ξ + φ log hₜ + τ₁zₜ + τ₂(zₜ²−1) + uₜ |
| gjrx | VT-GJR-GARCH-X-t | σ²ₜ = ω + (α + γ·1[rₜ₋₁<0]) r²ₜ₋₁ + β σ²ₜ₋₁ + δ xₜ₋₁ |

- **Variance targeting**：GARCH/GJR 令 ω = target·(1−persistence)；GJR-X 令
  ω = target·(1−α−γ/2−β) − δ·mean(x)，persistence = α+γ/2+β+δκ，κ = mean(x)/target。
  Realized GARCH 為完整概似估計，persistence = β+φγ。四者皆限制 persistence < 0.995。
- **起始值**：GARCH/GJR/GJR-X 依 production 慣例（`arch` 初估 + 固定 fallback，取第一個
  成功者）。Realized GARCH 以前一次重估參數 warm start 加預設起點，取概似較高者
  （對 challenger 略有利）。
- **Yang-Zhang 日內變異數**：xₜ = oₜ² + k·cₜ² + (1−k)·RSₜ，k = 0.34/(1.34+(n+1)/(n−1))，
  n = 252 → k = 0.1448。o 為隔夜、c 為開收、RS 為 Rogers–Satchell。OHLC 乘以
  adjusted_close/close，隔夜項不含除息缺口。x 與 r² 的樣本均值比為 0.94–1.09。
- **漲跌停**：鎖死日 O=H=L=C 只剩隔夜項。Realized GARCH 需取 log，低於窗口正值中位數
  10% 的 x 以下限取代（樣本外濾波日共 95 次）。GJR-X 為線性項，不需下限。

## 3. 資料

| 項目 | 值 |
|---|---|
| 標的 | 2330、2454、2317、2308、3711、1303、2383、2881、2891、2303 |
| 權重 | 市值軌：seed selection 使用者提供快照（2330 = 57.8%，非歷史權重）；等權軌 1/10 |
| 報酬期間 | 2018-05-02 ~ 2026-11-04（2,055 個 session；起點受 3711 掛牌日限制） |
| 樣本外 | **2019-05-29 ~ 2026-11-04，1,803 日** |
| 剔除 | 964 筆 volume=0 且 O=H=L=C 的供應商補值列；13 個非相鄰 session（停牌）報酬不計 |
| Bootstrap | circular block，block = 21，10,000 次 |

不 carry-forward 價格；任何一檔缺價的 session 及其相鄰報酬整列剔除。與 eval `top10`
匯出（1,817 日）的差異來自本研究的 OHLC 品質規則，兩者不可逐日對齊。

## 4. 結果

Δ = 挑戰者 − VT-GARCH，**負值代表挑戰者較好**。p 為雙尾 paired block bootstrap。

### 4.1 等權軌

| 水準 | 模型 | 違約（名目期望 / 有限樣本期望） | Kupiec p（有限樣本） | Christoffersen p | mean QL | ΔQL p | ΔFZ0 p |
|---|---|---|---|---|---|---|---|
| 95% | VT-GARCH | 106（90.2 / 93.6） | .196 | **<.001** | 1.7747e-3 | — | — |
| | VT-GJR | 103 | .324 | **.002** | 1.7505e-3 | **.017** | **.014** |
| | YZ-RGARCH | 104 | .277 | **<.001** | 1.7783e-3 | .760 | .653 |
| | **GJR-X** | 103 | .324 | **.017** | **1.7342e-3** | **.008** | **.009** |
| 97.5% | VT-GARCH | 56（45.1 / 48.7） | .299 | **.035** | 1.1186e-3 | — | — |
| | VT-GJR | 56 | .299 | **.008** | 1.0903e-3 | **.002** | **.002** |
| | YZ-RGARCH | 59 | .147 | **.003** | 1.1164e-3 | .822 | .953 |
| | **GJR-X** | 52 | .633 | .264 | **1.0710e-3** | **.003** | **.004** |
| 99% | VT-GARCH | 28（18.0 / 21.6） | .188 | .076 | 5.7944e-4 | — | — |
| | VT-GJR | 31 | .057 | .114 | 5.6876e-4 | .062 | **.018** |
| | YZ-RGARCH | 30 | .087 | .100 | 5.8482e-4 | .450 | .621 |
| | **GJR-X** | 31 | .057 | .114 | **5.6534e-4** | .110 | .149 |

### 4.2 市值軌

| 水準 | 模型 | 違約 | Kupiec p（有限樣本） | Christoffersen p | ΔQL p | ΔFZ0 p |
|---|---|---|---|---|---|---|
| 95% | VT-GARCH / GJR / YZ-RG / GJR-X | 98 / 99 / 100 / 103 | .641 / .568 / .500 / .324 | **.001** / **.024** / .151 / .203 | — / .242 / **.040** / .180 | — / .238 / .170 / .228 |
| 97.5% | 同上 | 57 / 57 / 56 / 57 | .239 / .239 / .299 / .239 | .142 / .142 / .127 / .142 | — / .141 / .540 / .310 | — / .138 / .826 / .370 |
| 99% | 同上 | 24 / 27 / 23 / 28 | .615 / .264 / .770 / .188 | .327 / .422 / .298 / .455 | — / .588 / .802 / .955 | — / .327 / .851 / .766 |

有限樣本期望違約率取自 `var-attribution-report.md`：252 情境最近秩分位數在模型
正確時為 5.19%／2.70%／1.20%。以名目 1% 計，等權 99% 四模型 Kupiec 皆 ≤ .03，
但這主要是分位數估計偏誤，非模型特有缺陷。

### 4.3 多重比較（Holm，各挑戰者 6 個 QL 檢定）

| 挑戰者 | 等權 95% | 等權 97.5% | 等權 99% | 市值 95% | 市值 97.5% | 市值 99% |
|---|---|---|---|---|---|---|
| VT-GJR | .084 | **.013** | .247 | .483 | .423 | .588 |
| YZ-RGARCH | 1.000 | 1.000 | 1.000 | .238 | 1.000 | 1.000 |
| GJR-X | **.040** | **.016** | .440 | .540 | .620 | .955 |

只在每個挑戰者內部校正；跨挑戰者未再校正，見第 6 節限制。

### 4.4 挑戰者之間

| 比較（前者 − 後者） | 等權 95% QL p | 等權 97.5% QL p | 等權 99% QL p | 說明 |
|---|---|---|---|---|
| VT-GJR − GJR-X | .087 | **.028** | .582 | 正值：加入 YZ 項後再改善 |
| YZ-RGARCH − GJR-X | **.018** | **.016** | **.038** | 正值：GJR-X 顯著優於 Realized GARCH |
| VT-GJR − YZ-RGARCH | .106 | .056 | .103 | 負值：GJR 優於 Realized GARCH |

市值軌所有挑戰者間比較 p ≥ .29。

### 4.5 年度穩定性（等權 97.5% ΔQL ×10⁻⁵，相對 VT-GARCH）

| 年 | 2019 | 2020 | 2021 | 2022 | 2023 | 2024 | 2025 | 2026 |
|---|---|---|---|---|---|---|---|---|
| VT-GJR | −0.9 | −2.9 | −0.2 | −2.2 | −3.2 | **+1.2** | −7.8 | −6.7 |
| YZ-RGARCH | −0.1 | **+4.6** | −0.7 | −0.1 | −2.4 | −0.6 | **+0.7** | −3.7 |
| GJR-X | −1.1 | −5.8 | −2.0 | −3.0 | −2.9 | −2.1 | −11.6 | −8.7 |

GJR-X 八年全負；VT-GJR 唯一輸的 2024 年是 AI 多頭單邊上漲，不對稱項派不上用場，
加入 YZ 項後補回。2019 年為部分年度（5 月起）。

### 4.6 個股變異數預測（QLIKE，以 r² 為 proxy）

| 標的 | VT-GJR − GARCH | YZ-RGARCH − GARCH | GJR-X − GARCH | VT-GJR − GJR-X |
|---|---|---|---|---|
| 2330 | +.001 (.955) | −.019 (.333) | −.022 (.125) | +.023 (.072) |
| 2454 | +.006 (.768) | +.005 (.788) | −.015 (.439) | **+.021 (.046)** |
| 2317 | +.016 (.120) | +.033 (.178) | −.010 (.588) | +.025 (.124) |
| 2308 | +.011 (.480) | −.020 (.282) | −.008 (.525) | +.020 (.220) |
| 3711 | +.000 (.992) | +.012 (.469) | +.014 (.311) | −.014 (.408) |
| 1303 | +.005 (.727) | +.061 (.209) | **−.026 (.041)** | +.031 (.056) |
| 2383 | +.014 (.380) | −.017 (.373) | −.013 (.266) | +.028 (.114) |
| 2881 | +.002 (.855) | **+.066 (.020)** | −.002 (.937) | +.004 (.846) |
| 2891 | −.001 (.930) | +.017 (.806) | **−.052 (.003)** | **+.051 (.007)** |
| 2303 | −.001 (.907) | **−.057 (.025)** | **−.037 (.013)** | **+.036 (.012)** |

負值代表前者較好。VT-GJR 在個股層級與 VT-GARCH 無差異，卻在組合層級勝出：其優勢來自
下跌後各檔波動**同步**放大，經 joint FHS 疊加到組合左尾，故分散的等權軌受益、集中於
單一標的的市值軌不受益。GJR-X 則在個股層級亦有改善，YZ 項提供了 r² 之外的資訊。

### 4.7 擬合健康

| 模型 | 重估失敗（沿用前次） | persistence 中位數 | persistence p95 |
|---|---|---|---|
| VT-GARCH | 0 | .890 | .987 |
| VT-GJR | 0 | .891 | .993 |
| YZ-RGARCH | 1（2026-08-06） | .889 | .974 |
| GJR-X | 0 | .869 | **.994** |

GJR-X 常見 α→0，衝擊由 γ（負報酬）與 δ（YZ）分擔；δ 在多數窗口 > 0。

## 5. 為何 Realized GARCH 失效而 GJR-X 有效（推論，未正式檢定）

- Realized GARCH 以 log x 驅動 log h，並以量測方程將 x 視為 h 的雜訊觀測。日 OHLC 的
  四個價格雜訊遠大於高頻 RV，鎖漲跌停日 x 近零、log 後成為極端離群值，量測方程權重
  被高估雜訊稀釋。
- GJR-X 保留 r² 與不對稱項為主幹，YZ 只是線性附加項；雜訊大的日子 δ 會自動縮小，
  近零的鎖死日也不會被 log 放大。
- 以上為機制推論，未以消融實驗驗證（例如 Realized GARCH 改用 RS-only 或剔除鎖死日）。

## 6. 限制

1. **規格搜尋**：GJR-X 是在看到 GJR 與 Realized GARCH 結果後才加入的第四個模型。
   Holm 只在各挑戰者內校正；若三個挑戰者 × 六格共 18 個檢定一起以 Bonferroni 校正，
   門檻為 .05/18 ≈ .0028，GJR-X 等權 97.5%（p=.003）與 VT-GJR 等權 97.5%（p=.002）
   都落在門檻邊緣，不應視為確認性證據。
2. **權重**：市值軌是使用者提供的單一快照，非歷史權重；集中度效果需以 Dirichlet 掃描驗證。
3. **資料**：Yahoo 還原因子未逐事件官方核對（見 seed manifest）。OHLC 的 open 品質未獨立驗證。
4. **數值敏感度**：浮點最後一位差異（np.log vs math.log，~1e-17）經 SLSQP 放大後，VaR
   逐日差最大約 1e-4（相對 < 0.5%）。本報告數字一律為本 commit 程式輸出；結論在重構前後
   一致。
5. **ES 檢定**：只用 FZ0 joint loss；Z1/Z2/U_ES 的模型自身虛無分配在 FHS 下會誤拒
   （見 `var-attribution-report.md`），本次不使用。
6. **單一樣本期間**：樣本外僅 2019-05 起約 7.5 年，含 2020、2022、2025-04 壓力期，
   但不含 2008。

## 7. 結論與建議

- **不 promotion。** GJR-X 證據最強但為事後加入；VT-GJR 證據中等且與五年回測一致。
- **建議 shadow**：以 GJR-X 與 VT-GJR 為 shadow challenger，事前固定本報告的指標與
  等權 97.5% 為主要檢定，累積新的樣本外資料再判定。
- **Realized GARCH（日 OHLC）放棄**，除非取得盤中資料改用高頻 RV。
- 後續研究：GJR-X 長樣本（long9，2004 起，排除 3711）、Dirichlet 集中度掃描、
  GJR-X + EVT 尾部（`fhs_tail.py`）、Realized GARCH 消融。

## 8. 重現

```bash
B=/path/to/equitylens-seed-v3.json.gz
OUT=/tmp/vmc
for m in vtgarch vtgjr yz_rgarch gjrx; do
  python -m equitylens_mathematics.research.variance_model_comparison \
    --seed-bundle $B --output $OUT --run $m &      # 可平行，各約 5–15 分鐘
done; wait
python -m equitylens_mathematics.research.variance_model_comparison --seed-bundle $B --output $OUT
```

`--run` 產生的 `model_*.npz` 為中間快取，不提交。比較步驟輸出
`variance_model_comparison_summary.json` 與 `daily_{cap,equal}.csv`（各模型每日 VaR/ES）。
