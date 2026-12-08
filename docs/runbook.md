# 重現操作手冊（Runbook）

> 所有命令在專用測試環境執行。腳本只操作：cluster `kubernetes-admin@wasabi`、namespace `wasabi-exp`、
> `knative-serving`/`kourier-system`、`/var/lib/wasabi`、本機 registry `localhost:5000`。不會修改其他 VM 或刪除既有資料。

## 0. 前提
- x86_64，≥ 8 CPU、≥ 16 GiB RAM（建議 32 GiB）、≥ 80 GiB 磁碟。
- Linux kernel 支援 cgroup v2 與 threaded cpu controller；systemd 為 PID 1。

## 1. 主機準備（二擇一）
### 1a. 專用 Ubuntu 24.04 VM（規格建議）
直接進入第 2 步。

### 1b. 本機 Windows 11 + WSL2（本專案目前硬體的備援方案）
現況：虛擬化韌體已開啟，但 Windows「虛擬機器平台」未安裝（`docs/blockers.md` B1）。以**系統管理員** PowerShell：
```powershell
dism.exe /online /enable-feature /featurename:VirtualMachinePlatform /all /norestart
dism.exe /online /enable-feature /featurename:Microsoft-Windows-Subsystem-Linux /all /norestart
wsl.exe --update
Restart-Computer
```
重開機後（系統管理員 PowerShell，於專案目錄）：
```powershell
powershell -ExecutionPolicy Bypass -File "D:\Vir final\wasabi-project\scripts\setup_wsl.ps1"
wsl --shutdown
wsl -d Ubuntu-24.04
```
`setup_wsl.ps1` 會備份並寫入 `%USERPROFILE%\.wslconfig`（cgroup v2 only、記憶體 26 GB、16 CPU），安裝獨立的 Ubuntu-24.04 distro
（既有 Ubuntu-22.04 不動）。驗證：WSL 內 `stat -fc %T /sys/fs/cgroup` 應為 `cgroup2fs`。
專案在 WSL 內的路徑：`/mnt/d/Vir final/wasabi-project`。建議複製到 Linux 檔案系統以避免 9p 效能影響：
`cp -r "/mnt/d/Vir final/wasabi-project" ~/wasabi-project && cd ~/wasabi-project`。

## 2. 工具與 cluster（一次性）
```bash
sudo bash scripts/setup_tools.sh        # containerd 1.7.x, docker, kubeadm/kubelet/kubectl 1.30, go1.22.8, ko, k6, wasmtime 24, rust, venv
exit; wsl --shutdown（WSL 才需要：讓 systemd 與 docker 群組生效）後重新進入
sudo bash scripts/setup_cluster.sh      # kubeadm 單節點（systemd cgroup、static CPU manager、保留最後 2 CPU 給 client）、flannel、registry、PV/PVC
make knative-stock                      # Knative Serving v1.15.2 + Kourier knative-v1.15.1
```
所有指令與輸出記錄在 `results/raw/setup/*.log`。

## 3. Build / 檢查 / 校準
```bash
make build        # workloads、golden.json（native vs wasm 交叉比對）、images（digest 寫入 deployment/images.yaml）
make preflight    # 全部 PASS（perf 可選）
make smoke        # stock flavor：N/W/S、cgroup、quota、trap、metrics
make pilot        # results/csv/pilot_workloads.csv、pilot_overhead.csv
```
**pilot 之後、正式實驗之前**：依 pilot 結果調整 `workloads/inputs.yaml` 的輸入級距、`exp06` 的 `budget_B_mib`、
`exp05` 的 `memory_capacity_mib`/`s_container_concurrency`/`load_levels_rps`、`exp03` 是否需要追加 RPS，並在本檔
「pilot 決策紀錄」寫下理由。**正式 run 開始後不得再改 SLO 或參數**（改了即 config hash 不同，舊 run 不會被 resume 重用）。

## 4. 正式實驗
```bash
make all-stock     # = knative-stock + smoke + 依 group N、W、S 跑 exp01-05,07,08
make all-fork      # = knative-fork（ko 由 pinned fork + F1/F2 建置）+ smoke + 依 group F、F-abl 跑 exp01-06,08
make analyze && make report
```
單項：`make exp03 ARGS="--group S --case rps0200 --runs 3"`；只列 case：`ARGS=--dry-run`；
中斷後重跑同指令即 resume（同 run_id + config hash 已完成者跳過）；強制重測：`ARGS=--rerun`（舊資料保留為 `*.attempt-<ts>`）。

| 實驗 | flavor | 預估時間（依 config） |
|---|---|---|
| exp01 | stock(N/W/S) + fork(F) | 長：每個 pod-cold 樣本需等 scale-to-zero（≈20–40 s）× 100 × 8 類 |
| exp02 | 兩者 | residency 20 case×3 ≈ 3.5 h；sustainable 每 probe ≈ 3–5 min |
| exp03 | 兩者 | 40 case × 3 × ≈3 min ≈ 6 h |
| exp04 | 兩者 | 12 case × 3 × (3–15 min + scale-to-zero) |
| exp05 | 兩者 | 41 case × 3 × ≈3 min |
| exp06 | fork | 33 case × 3 × ≈4 min |
| exp07 | stock | 16 case × 3 × ≈3 min |
| exp08 | 兩者 | 16 case × 3 × (10 min + scale-to-zero) |

## 5. 驗證輸出
- `docs/status.json`：每項實驗 PASS / PARTIAL / FAILED / BLOCKED / NOT_RUN（`make analyze` 依證據自動判定）。
- `results/raw/.../metadata.json`：validity 與 invalid 原因；`logs/commands.jsonl` 每個實際命令的 stdout/stderr/exit code。
- `make test`：分析程式對空資料、零值、缺測、重複 timestamp 的處理。

## 6. 疑難排解
| 症狀 | 原因 / 處理 |
|---|---|
| runner 報 `Knative flavor installed='stock' but case needs 'fork'` | 預期保護；`make knative-fork` 後重跑 |
| WasmBox log `Failed to write text to file ... cgroup.subtree_control` | cgroup 委派失敗（非 systemd driver、非 Burstable QoS、或 cgroup v1）。`make preflight` 的 delegation 測試必須 PASS |
| WasmBox 啟動後崩潰（stock） | 未套 P2（nil websocket）；確認 image 由 `make build` 產生 |
| 所有 Wasm 請求 500 `incompatible` | 模組不是由 wasmtime-go v24 序列化；重跑 `make build` |
| ksvc 不 Ready：`persistentVolumeClaim not allowed` | config-features 未開；`scripts/knative_common.sh` 會設定 |
| exp03 run 被標 `client bottleneck` | load generator lag > 200 ms 且有 drop；減少同機負載或改用獨立 client VM |

## pilot 決策紀錄
### 2026-12-03（OCI VM.Standard.E5.Flex，stock Knative，S 組單一 WasmBox）
原始資料：`results/raw/pilot/20261203T022844/`（上游行為，發現洩漏）、`results/raw/pilot/<第二次>/`（P5 後）、
`results/csv/pilot_workloads.csv`、`results/csv/pilot_overhead.csv`。

1. **WasmBox 記憶體洩漏（W13 / D5）**：第一次 pilot 中容器 memory.current 每個請求線性增加「該請求觸碰的記憶體量」
   （mem-32 +32 MiB/次 … mem-256 +256 MiB/次），累積到 4 GiB 上限後被 OOM kill（mem-224-hold r3：HTTP 502 EOF，
   之後 cgroup 計數歸零）。原因：pinned WasmBox 從不 Close() wasmtime 物件，只靠 Go finalizer；Go GC 看不到 C 端
   linear memory，而上游 manifest 的 `MEMORY_LIMIT=650000` 使 0.9 門檻的強制 GC 永不觸發。
   → 新增 **P5**（`WASM_EAGER_FREE`，image 預設 false＝上游；所有 Wasm 組 W/S/F 一律 true）。第二次 pilot：
   各輸入 peak 回到其工作集（mem-128 124 MiB、mem-256 261 MiB），19/19 正確，無 restart。
2. **prime 級距重新校準**（EPYC 9J14 比預設快）：n=20000→0.8 ms、150000→10 ms、600000→66 ms、3000000→0.62 s，
   全部低於目標帶。改為 n=60000 / 450000 / 2000000 / 9000000（native 量測 4 / 40 / 304 / 2506 ms）；第三次 pilot（WasmBox call）驗證：2.9 / 43.9 / 350 / 2914 ms，全部落在目標帶。
   各實驗的負載（Exp05 4/8/16 RPS、Exp07 aggressor、Exp03 prime-mid）原本即依目標帶設計，故其餘參數不改。
3. **Exp06 `budget_B_mib` = 3577**＝4096 − 7（閒置 WasmBox 最大 6.6 MiB）− 512（保留）。
4. **Exp05** `memory_capacity_mib` 維持 768：mem-224-hold 實測 peak 229.5 MiB，3 個並行（3×256 宣告）實際約 700 MiB < 1 GiB。
   `s_container_concurrency`=8、`load_levels_rps` 4/8/16 不變（high 對 mem 類別造成排隊壓力為設計目的）。
5. **Exp03** 不追加 800/1200 RPS：prime-mid ≈ 45 ms CPU，6 個 worker core 理論上限 ≈ 133 RPS ≪ 500，必然飽和。
6. 閒置 overhead：WasmBox 6.1 MiB（中位數）、queue-proxy 7.5 MiB。

### 2026-12-03 試跑（每項 stock 實驗 1 個 case，`results/raw/_trial_20261203/`，不列入正式結果）
7. **殘留 Pod**：上一個 case 的 Pod 仍在 Terminating 時下一個 case 已開始（exp02 n=10 記到 12 個 Pod）。
   修正：`delete_run_resources` 與 `assert_no_leftovers` 等到實驗 Pod 全部消失（≤300 s，否則拒絕執行）。
8. **CPU request 放不下**：節點 allocatable 6 CPU − 系統 1.95 = 4.05 可用。exp04 N 20 apps×(200m+25m)=4.5 → 2 個 app
   永遠排不上（全部 timeout）。只改 request（limit 不變）、各組等比例：exp04/08 N/W 200m→100m、S/F 1000m→500m；
   exp02 N/W 50m→10m、其 queue-proxy request 25m→10m（記憶體密度實驗不應被 CPU request 限制）。
9. **exp08 混合負載 OOM**：沿用 exp04 的組設定（只為 light 設計）→ S 在 2 GiB 被 OOM kill（dmesg 證據）。
   改為依記憶體推得的硬性 concurrency：N/W limit 320Mi、cc=1；S cc=7（2048/256）、target 5；F 不變（記憶體 admission）。
11. **N 組 Pod 終止要 300 s**（正式批次第一個 N pod_cold run invalid：未在 300 s 內縮到 0）：std-only native-server
   為容器 PID 1 且未處理 SIGTERM，kernel 忽略 → 等滿 Knative 300 s grace。native image 改以 tini 為 PID 1
   （`docker stop` 實測 104 ms、exit 143）。已跑的 exp01 run（舊 image）移至 `results/raw/_superseded_20261203_native_no_tini/`，
   全部 stock 批次以新 image 重新開始。
10. **exp05** runner 的 QueuePoller 與 collector 同樣以 `self._stop` 覆蓋 Thread 內部方法 → 修正並加回歸測試。

### 2026-12-04 正式 stock 批次檢查（all-stock，exp01–05 完成時）
12. **exp03 500 RPS：client bottleneck**（8/18 run invalid）。伺服器在 ~35–130 RPS 已飽和，500 RPS 下 30 s timeout 內
    同時掛著上萬個請求，單一 asyncio loop 被拖慢：**所有** 500 RPS run（含被判 valid 者）都有 384–512 個請求
    send lag > 200 ms，max 786–1158 ms；被判 invalid 者只是剛好超過 1 s 而產生 drop。≤ 200 RPS 的 max lag 皆 < 200 ms。
    修正：`loadgen.replay(procs=N)` 把 open-loop schedule 以 round-robin 分到 N 個 spawn process（共用同一 wall-clock 原點，
    合併為單一 requests.csv / summary，`client_procs` 記錄於 summary 與 metadata）；exp03 在 offered ≥ 500 RPS 時
    使用 N = taskset CPU 數（2），低於此維持 1 process → 同一負載等級所有組別用同一 client 方法。
    所有 stock 500 RPS run（含原 valid 者）以 `--rerun` 重跑，舊資料保留為 `*.attempt-<ts>`；判定規則不變。
13. **exp05 S 組 OOM 被誤判為環境失敗**（5/57 run invalid：S m10_10_80 mid/high、S-fair m33_34_33 mid）。
    count-based C=8 在 80% mem_heavy（mem-224-hold）下並行超過 1 GiB limit → warmup 中 user-container OOMKilled（exit 137，
    restartCount 2，state/pods.yaml），量測開始時剛好在 CrashLoopBackOff，runner 因「沒有 ready replica」丟棄該 run。
    OOM 是受測機制（count-based admission）的結果，丟棄會使 S 看起來較好（倖存者偏差）。修正：量測前最多等 90 s 讓 Pod 回到
    Ready，否則仍對同一 Pod 量測，失敗請求照實計入；metadata 記錄 `pod_ready_wait_s`、`pod_not_ready_at_measure_start`、
    `restarts_before/after_measure`、`replica_changed_during_measure`，analyze 輸出到 queuing.csv。只有 replica 不存在或多於 1 個
    才判 invalid。5 個 invalid run 以 resume 重跑（invalid 不算完成）。
14. **exp06 在 stock 批次 0 run**：只有 F 組（fork），符合預期，由 all-fork 執行。
15. **Client fd 上限 1024 → 假的 transport 失敗（2026-12-05，嚴重）**。tmux/SSH 啟動的 runner 繼承 soft `RLIMIT_NOFILE`=1024
    （hard 1048576）。目標飽和時 outstanding 請求 > ~1000，新的 connect 在 **client 端** 失敗（EMFILE →
    `transport:ClientConnectorError`），被計為伺服器失敗。全量掃描（`results/raw/**/requests.csv`）：exp03 51 run
    （N/W/S cpu 100/200/500、N/W mixed 100/200/500、S mixed 200/500；500 RPS 最高 89% 請求）、exp02 `sustainable__S` 3 run
    （3.4%）、exp08 `N__correlated` 2 run、`S__correlated` 3 run（尖峰時 0.2–2.7%）；exp01/04/05/07 為 0。
    重現（VM，server 獨立 process）：client soft=1024 同時 1500 個慢請求 → 484 筆
    `ClientConnectorError ... [Too many open files]`；soft=1048576 → 1500/1500 成功。
    修正：`loadgen.raise_nofile_limit()` 在每個 client process（含 spawn shard）把 soft 提到 hard，`client_nofile_soft`
    寫入 loadgen-summary；transport 錯誤改記完整訊息（前綴不變，統計相容）；回歸測試 `test_client_fd_limit_raised_to_hard`。
    重跑（stock，`--rerun`，舊資料保留為 `*.attempt-<ts>`）：exp03 所有 ≥ 100 RPS case（同一負載等級統一 client）、
    exp02 `sustainable__S`、exp08 `N__correlated`、`S__correlated`。其餘 case 的 client 連線錯誤為 0，不受影響。
    第 12 項的 500 RPS 重跑在此修正前中斷（W cpu/mixed r01 兩筆），一併由本次重跑取代。
16. **all-fork 第一次批次失敗（2026-12-05，fork 實驗 0 run）**。(a) `ko resolve -f config/core/` 未加 `-R`，只解析頂層檔案 →
    manifest 只有 1 個 CRD（images.caching），缺 serving CRD 與 deployments → `kc apply` NotFound
    (`certificates.networking.internal.knative.dev`)。修正：`-R`，並在 apply 前檢查 manifest CRD 數 ≥ 10。
    (b) gate 測試 `TestResourceBreakerNoOverAdmissionUnderCapacityChanges` 約 60% 機率卡死（第 2 輪 10 分鐘 timeout）：
    測試的 capacity flapper 停在 250 < 最大請求 320，且觸發 upstream 喚醒缺陷 K11（docs/upstream_analysis.md）。
    修正測試（排空前把 capacity 設回 1250，100/100 通過），新增 K11 決定性重現測試（非 gate），gate 加 `-timeout 300s`。
    (c) 串接 job 未傳遞 `make` 失敗，rc=0 且照樣跑了 analyze/report → 新 job 改為 `set -e` 式串接。
    失敗批次產生的 `docs/results_summary.md` 只有 stock 資料，已由重跑取代。
17. **逐 run 失敗診斷（2026-12-07，報告撰寫時）**。`scripts/diag_runs.py results/raw out.csv`（需 PyYAML）掃描每個 run 的
    requests.csv 錯誤種類與 `state/pods.yaml` 的 restart／`lastState.terminated.reason` → `results/csv/run_failure_diagnosis.csv`。
    發現：(a) Exp03 S（containerConcurrency=0）過載時是 **queue-proxy（limit 64Mi）OOMKilled → CrashLoop**，不是 WasmBox；
    Pod CPU 在 3.9 核與 0 之間交替，中位數 CPU 使用率因此為 0。(b) cgroup `oom_kill` 計數在 container 重啟後歸零，
    `oom_kills` 欄位低估（Exp06 synchronized r≥2 顯示 0，但每個 run 都有 user-container OOMKilled、5 次 restart）；
    報告以 Pod 狀態為準。Pod 快照只含結束時仍存在的 Pod，多 Pod 組為下限。
18. **優化批次 opt01–opt04（2026-12-07，`scripts/oci/opt_batch.sh`）**。276 run 全部有效，第二輪全部 resume 跳過。
    流程：fork（含 F3）→ opt01 → opt03 → opt02（非 fdm）→ `scripts/cgroup_favordynmods.sh on` → opt02 fdm 變體 → off
    → `make knative-stock` + smoke → opt04 → `make analyze-opt` → `diag_runs`。trap 保證離開時關閉 favordynmods。
    (a) VM 重開後核心自動更新 7.0.0-1013 → 1017；opt 實驗的基準組都在同批重跑，不與正式結果直接比較。
    (b) `mount -o remount` 無法移除 `favordynmods`（util-linux 會合併既有選項），改用 `scripts/cgroup2_remount.py` 直接呼叫 `mount(2)`。
    (c) 試跑時單次量測的「favordynmods 讓 P50 6.7 → 2.6 ms」在正式批次（交錯、各 3 次）無法重現；報告第 6.4 節已更正。
    (d) opt01 的 `micro_hol__F-abl__firstfit` 是開發時的試跑，analyze 會讀到但報告不使用。
19. **opt05 核心／映像檢查（2026-12-07）**。opt02 的 base 每請求 cgroup 成本（P99 約 0.4 ms）遠低於正式 Exp07（約 11 ms），
    而核心與映像在兩者之間都換過。opt05 在目前核心上用正式映像與 opt 映像重跑 Exp07 II/III（A = 0%）各 3 次來區分原因。
    第一次啟動失敗：job 中 `n=$(… | grep -c …)` 在計數為 0 時回傳 1，`set -e` 讓 job 在第一個 run 前就結束（rc=1、log 為空）；
    改為直接執行 smoke 後重新啟動。
    結果：核心與映像都不是原因（新核心上兩種映像都重現正式 Exp07）；差異來自負載型態（並行搬移執行緒的鎖競爭）。
    之後加跑 III＋P6/P7、III＋P6/P7＋favordynmods、III＋favordynmods（各 3 次，job opt05b/c/d），共 21 run 全部有效；
    favordynmods 由 job 開啟、trap 關閉，每個 run 檢查掛載狀態。分析：`scripts/analyze_opt05.py`。
20. **opt06：WasmBox P8 常駐 cgroup worker（2026-12-08，組員 PR #1）**。審查後在合併前修正：`cpu.max` 改由派送端在喚醒 worker 前寫入
    （原本由 worker 自己寫，若 cgroup 仍在 throttle 會多等最多一個 CFS 週期），並在 `scripts/build_wasmbox_opt.sh` 加上
    `go test -race -count=3 ./internal/cgroup_manager/`（在 golang:1.22 容器中執行）作為建置把關。`opt06_batch.sh` 在兩輪後仍有 invalid run 時回傳失敗。
    VM 12/8 07:28 UTC 開機，job `opt06`：`make wasmbox-opt-image`（Go 測試通過，映像 `wasmbox@sha256:6d93cb80…`，patches-sha `aef045f24f2f`）→ smoke 全部 PASS
    → 第一輪 non-fdm 30 個、fdm 6 個 run 全部有效 → 第二輪全部跳過 → `make analyze-opt06`（invalid 0 of 36）。09:15 UTC 完成、掛載已恢復、VM 已停止。
    本機資料：`../wasabi_opt06_light_20261208.tgz`（不含 requests.csv）；日誌 `results/vm_logs/opt06.log`。
