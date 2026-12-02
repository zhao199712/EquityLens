# long9 長樣本驗證：事前指定

日期：2026-12-02（在執行任何 long9 模型之前提交）
前置：`variance-model-comparison-report.md`（top10，2019-05 起，1,803 日）

top10 的 GJR-GARCH-X 結果是在看過 GJR 與 Realized GARCH 之後才加入的（探索性）。
本次以不重疊的長樣本做驗證；以下規格在看到任何 long9 結果前固定，結果不得回頭修改。

## 資料與組合

- 標的：long9 = top10 去掉 3711（2330、2454、2317、2308、1303、2383、2881、2891、2303），
  與 `evals/equitylens_eval/history_seed.py` 相同；價格自 2004-01-01 起。
- 報酬：seed v3 Yahoo adjusted close 對數報酬，與 top10 相同規則（剔除 volume=0 平盤補值列、
  不跨停牌、不補值）。樣本外 2005-01-13 ~ 2026-11-04，5,268 日。
- 日內 OHLC：**FinMind 原始 OHLC**，逐日以 Yahoo 還原收盤 / FinMind 原始收盤縮放。
  理由：Yahoo 2008–2009 年 2330、2454、2881、2303 有 20–40% 的交易日 O/H/L 偏離 FinMind
  > 0.5%（例：2330 2009-01-12 Yahoo 開 43.63、FinMind 40.50），Yahoo YZ/r² 比值達 3–6。
  FinMind 缺漏的 24 個 session 保留 Yahoo OHLC。
- 權重：快照權重在九檔內正規化（市值軌，2330 = 76.2%）與等權軌。
- 模型與回測外殼與 top10 相同（lookback 252、每 21 日重估、FHS 10,000 次）；seed namespace
  `yzrg:long9`。

## 主要假說（唯一的確認性檢定）

**H1：GJR-X 在等權軌 97.5% 的平均 QL 低於 VT-GARCH。**
以 circular block bootstrap（block 21、10,000 次）雙尾 p < 0.05 且 ΔQL < 0 判定成立。

## 次要（描述性，不做確認性宣稱）

1. GJR-X − VT-GARCH：等權 95%／99%、市值三個水準的 ΔQL 與 ΔFZ0。
2. VT-GJR − VT-GARCH、GJR-X − VT-GJR、YZ-RGARCH − VT-GARCH 的同組指標。
3. 年度 ΔQL 符號一致性（top10 為 8/8 年為負）；2008 金融海嘯（2008-09-01 ~ 2009-03-31）分段。
4. 敏感度：GJR-X 改用 Yahoo OHLC（`gjrx@yahoo`），量化資料品質影響。
5. 覆蓋率：Kupiec 以 252 情境有限樣本期望違約率 5.19%／2.70%／1.20% 為主。

## 判讀規則

- H1 成立且年度多數為負：GJR-X 的等權優勢在長樣本複製，支持進入 shadow。
- H1 不成立：top10 結果視為樣本特定，GJR-X 不進入 shadow。
- 無論結果，不 promotion；不因結果改變主要假說、資料來源或期間。
