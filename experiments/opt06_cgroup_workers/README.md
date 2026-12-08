# opt06 — P8 常駐 worker thread（每請求 cgroup 成本，不改主機設定）

## 動機
opt05 發現並行負載下每請求 cgroup 的成本，來自「把 thread 寫進 `cgroup.threads`」這一步。
這一步要競爭核心的 `cgroup_threadgroup_rwsem`：Exp07 III 的 setup P50 為 4.1 ms、P99 為 12 ms。
P7（cgroup 池）省不掉這一步；能消除它的只有主機 cgroup2 掛載選項 `favordynmods`，但那是整台主機的設定。

## 改動（`patches/wasmbox/0006-P8-resident-cgroup-worker-threads.patch`）
- `CGROUP_WORKERS=true`：每個 worker goroutine 永久 `LockOSThread`。建立 worker 時把它的 thread 搬進專屬的 threaded cgroup（`worker-N`），**只搬一次**。
- 每個請求派給一個閒置的 worker，只改寫該 cgroup 的 `cpu.max`。改寫也會重設 CFS 配額，上一個請求的 throttle 不會延續。
- worker 依需求增加，上限 `CGROUP_WORKERS_MAX`（預設 256），不會在 WasmBox 內排隊。全部忙碌、建立 worker 失敗或寫入 `cpu.max` 失敗時，退回 P7 或上游的每請求路徑，**不會用舊的 quota 執行**。
- worker 上的 panic 會被 recover（上游由 net/http 處理）。
- 回應 header：`Wasmbox-Cgroup-Workers`（worker/fallback/off）、`Wasmbox-Worker-New`、`-Wait-Us`、`-Setcpu-Us`；loadgen 把模式附加在 `wasmbox_breakdown` 最後。
- 預設關閉，正式實驗與 opt01–opt05 的 manifest 不變。

## 本機驗證（實機實驗前）
| 驗證 | 結果 |
|---|---|
| Go 單元測試（假 cgroup，`-race -count=3`）：函式在被搬移的 thread 上執行、每個 worker 只搬一次、每個請求都寫 quota、達上限時拒絕、寫入失敗不執行、panic 後可繼續使用、並行下不共用 worker | 7/7 通過 |
| 真實 cgroup v2 整合測試（Docker Desktop，kernel 6.12.76-linuxkit，privileged 容器） | thread 在 `/app/worker-1`（threaded）；重複使用的 worker quota 250/500/1000m 量到 0.275/0.502/0.999 核；被 throttle 後下一個 1000m 請求跑 5 ms CPU 只花 5.4–5.7 ms（沒有延續） |
| 並行微測（8 並行，各 300 次） | P7 每請求搬進＋搬出：P50 24 µs／P99 243–265 µs；P8 只寫 `cpu.max`：P50 9.7 µs／P99 52–67 µs |
| `docker buildx --platform linux/amd64` 建置 WasmBox；patch 序列套用在 pinned `153a705` 上 | 成功 |

**注意**：本機的微測沒有重現 VM 上 4 ms 的搬移成本（那需要與 Go runtime 的 clone/exit 競爭，並等待 RCU 同步），所以實際效果以 opt06 為準。

整合測試的重現方式：在 `--privileged --cgroupns=private` 的 golang:1.22 容器中，把現有程序移到 `init/`，
在根 cgroup 開啟 `+cpu`，再建立 `app/`（把 shell 移入並開啟 `+cpu`），然後執行
`WORKERS_CGROUPFS_BASE=/sys/fs/cgroup/app go test -run CgroupFS -v ./internal/cgroup_manager/`。

## 實驗設計（`config.yaml`）
沿用 Exp07 的協定：共享 WasmBox（2 cores），B 為 prime-low 20 RPS，A 為 aggressor；每種情況 3 次，同一批、同一個 P1–P8 映像。

| case | 目的 |
|---|---|
| `II__A000__nocg_cache` | 不用 cgroup（P6）的下限 |
| `III__A000__base` | 上游路徑的同批基準 |
| `III__A000__cachepool` | opt05 中不改主機設定的最佳組合（P6＋P7） |
| `III__A000__cacheworkers` | **P6＋P8** |
| `III__A000__cachepool_fdm` / `cacheworkers_fdm` | 加上 favordynmods：P8 是否已經足夠、fdm 還能再加多少 |
| `III__A100/A200__{cachepool,cacheworkers}` | aggressor 下 CPU 隔離是否仍然成立 |
| `quota_microbench__{cachepool,cacheworkers}` | 依序送出 250/500/1000m 請求，檢查 quota |

**判讀標準（事先定好）**：`cacheworkers` 的 B P99 若落在 `nocg_cache` 的 +10% 內、`cgroup_setup_us_p50` < 500 µs、`fallback_share` 約 0，
且 A100/A200 下 B 的延遲不比 `cachepool` 差、quota 執行時間比例維持約 4:2:1，就視為「不改主機設定也能消除每請求 cgroup 成本」。

## 執行
```bash
make wasmbox-opt-image          # 以 P1–P8 重建 opt 映像；images.yaml 會寫入 patches-sha
bash scripts/oci/opt06_batch.sh # 非 fdm → fdm（切換掛載）各兩輪，最後執行 make analyze-opt06
```
輸出：`results/raw/opt06_cgroup_workers/`、`results/csv/opt06_cgroup_workers_{runs,summary,quota}.csv`。
