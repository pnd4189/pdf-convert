# Handoff — pdf-convert skill workflow: tồn đọng & việc cần làm

- **Ngày:** 2026-08-02 20:34 (+07)
- **Từ:** phiên audit read-only (không sửa code, không sửa config repo này)
- **Cho:** phiên tiếp theo fix/tối ưu skill workflow
- **Repo:** `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert`, branch `master`
- **Phạm vi audit:** trạng thái runtime, cgroup thật, git, test suite, bề mặt expose cho agy CLI. **Chưa đọc** chi tiết `step3_merge.py`, `bounded_vision_runner.py`, `safe_pdf_pipeline.py`.

---

## 1. Kết luận một dòng

Kiến trúc safe-batch **hoạt động đúng như thiết kế** (verify bằng cgroup thật, không tin `systemctl show`), nhưng toàn bộ nó **chưa commit**, đường chạy sản xuất thật nằm ở `/tmp` **ngoài mọi bảo vệ**, và một batch vừa **chết ngầm** lúc 20:31:47 làm mất ~19 phút convert.

---

## 2. Đã verify OK (đo hôm nay, không phải đọc tài liệu cũ)

| Hạng mục | Bằng chứng |
|---|---|
| Test suite | `125 passed, 1 skipped` trong 2,8s. Skip = `tests/test_resource_service.py:198` (OOM probe destructive, opt-in `PDFC_OOM_PROBE=1`). Tester 26/07 báo 126 vì bật cờ đó → **không regression** |
| Cgroup cap thật | Slice `pdfc3df747afa46835134adb4da7`: `memory.max=23239106560` (21,6 GiB), `memory.swap.max=0` |
| Cap có tác dụng thật | Journal: vision service peak `295.1M` / `221.0M`, **swap peak 0B**; worker `17.1M`; supervisor `21.2M` |
| Shim RAM cap agy | `~/.local/bin/agy` (shim 13/07) còn nguyên sau khi agy tự update lên 1.1.9 — update chỉ ghi đè `agy.real` (31/07) |
| `/pdf-convert` trên agy | **Cố ý không expose**. `~/ANTIGRAVITY/.agent/workflows/` chỉ còn `pdf-convert.md.bak-20260621-082433`. Đúng quyết định trong plan: *"a Markdown workflow is not a security boundary"* |
| Symlink skill | `~/ANTIGRAVITY/.agent/skills/pdf-vision-parser/{SKILL.md,scripts}` → resolve đúng về repo |
| Plan | Phase 1–4 Implemented; Phase 5 In progress / release evidence partial |

> **Không đảo ngược quyết định này:** đường an toàn duy nhất là `bash run-folder.sh --file|--folder`. Đừng "khôi phục" slash command `/pdf-convert` cho agy trừ khi chứng minh được agy có pre-dispatch hook.

---

## 3. Sự cố live 2026-08-02 20:31:47 — batch chết ngầm

**Timeline (journal `--user`):**

| Giờ | Sự kiện |
|---|---|
| 19:35:30 | v5 split `069 - TV_chan_thuyen.pdf` 322 trang → 2 part × 161 trang |
| 19:35:33 → 20:12:37 | Part 1/2 **SUCCESS** (37 phút). Output: `pdf-convert-output/069-tv-chan-thuyen-part1-e8ff12cd22d4.json` (1,48 MB) |
| 20:12:40 | Part 2/2 bắt đầu |
| 20:31:22–24 | Pipeline vẫn khỏe: slice 00089 QA **PASS** (hard 0, soft 0), slice 00093 render OK, vision slice 00093-00096 khởi động |
| **20:31:47** | `pdfconv5-main.service` dừng (CPU 1h29min, mem peak 73 MB — **không phải OOM**). **Cùng giây đó** cả cây bị stop: vision → worker → supervisor |
| 20:34:31 | `pdfconv5-main.service: Failed to open /run/user/1000/systemd/transient/... No such file or directory` |

**Hậu quả:**
- Part 2/2 **không có output**. Chỉ part1 tồn tại. ~19 phút convert (20:12→20:31) mất trắng.
- Log `~/ANTIGRAVITY/pdf_convert_v5.log` **không có dòng kết thúc** cho part2 — từ góc nhìn operator là im lặng hoàn toàn.
- `active-batch.json` **đã bị xoá**, nhưng `.active-batch.json.lock` (0 byte) còn lại. Ledger bền vững mà Phase 4 giới thiệu không sống sót qua teardown này.
- Còn lại để resume: `~/.local/state/pdf-convert/jobs/1e69b0a29c33a86e7b7778fe/`, `work/`, `completion-ledger.json` (15 KB), `owner-lease.json`.

**Nguyên nhân — chưa chốt.** Giả thuyết mạnh nhất: driver v5 thoát → kéo sập cả cây pdfc trong cùng một giây. Chưa loại trừ được `cleanup_state()` của v5 tự chạy.

**Tiết lộ:** phiên audit có chạy `pytest` toàn bộ lúc ~20:26 khi batch đang sống. Kiểm tra sau đó cho thấy các test sweep dùng stub/mapping tiêm sẵn (`tests/test_resource_service.py:142,166`; `tests/test_batch_supervisor.py:38,47`) và owner test là `"owner"` chứ không phải `1000-7cdbbfb5107e`, nên khả năng test giết batch là thấp — **nhưng không loại trừ 100%**. Chạy test khi có batch sống là việc không nên làm; xem P2-3.

---

## 4. Tồn đọng cần xử lý

### P1-1 — `pdfconv5-main.service` chạy hoàn toàn không cap

`memory.max=max`, `memory.swap.max=max`, `TasksMax=33633`. Chạy liên tục từ 01/08 15:17 đến 02/08 20:31.

- Phần convert **an toàn**: `/tmp/pdf_convert_v5.sh:74` gọi `bash run-folder.sh --file` → agy luôn rơi vào slice có cap.
- Phần hậu xử lý **không an toàn**: dòng `:100`, `:111` (`step3_merge.py`), `:119` (`/tmp/fix_grounding_ids.py`) chạy **trực tiếp, uncapped**, bằng `python3` hệ thống — **không phải** `~/.claude/skills/.venv/bin/python3` nơi PyMuPDF được pin trong `scripts/requirements.txt`.
- Merge chính là bước từng gây phình RAM (report 13/07). Đây đúng là "uncapped fallback" mà plan tuyên bố không được tồn tại.

**Fix:** bọc hậu xử lý trong `systemd-run --user --scope -p MemoryMax=… -p MemorySwapMax=0`, đổi sang venv python.

### P1-2 — `cleanup_state()` của v5 giết supervisor của người khác

`/tmp/pdf_convert_v5.sh:28-29`:
```bash
systemctl --user stop 'pdfc-*'
pkill -f 'batch_supervisor'; pkill -f 'safe_pdf_pipeline'; pkill -f 'bounded_vision_runner'
```
Wildcard `pdfc-*` + `pkill` theo tên không phân biệt owner. Kernel lock của supervisor chống được 2 supervisor chạy song song, **không** chống được `pkill` từ ngoài. Đây là ứng viên số 1 cho sự cố mục 3.

**Fix:** chỉ dọn unit thuộc owner của chính mình, bỏ `pkill -f` theo tên tiến trình.

### P1-3 — Teardown làm mất kết quả đã convert

Khi cây bị stop giữa chừng, các slice đã hoàn thành (tới 00093) không được gom thành output nào. Cần: hoặc checkpoint từng slice ra output tạm có thể merge lại, hoặc `run-folder.sh` resume được job dở dang từ `jobs/<id>/` mà không cần `active-batch.json`.

**Fix trước tiên:** thử resume job `1e69b0a29c33a86e7b7778fe` xem đường resume có thật sự hoạt động khi ledger đã mất.

### P2-1 — Toàn bộ kiến trúc safe-batch chưa commit

Commit cuối: `9ff541d` **13/07**. Hiện trạng: **41 untracked + 22 modified**, diff tracked `1.705 thêm / 924 xoá`.

Chưa vào git: `batch_supervisor.py` (1.356 dòng), `bounded_vision_runner.py` (352), `safe_pdf_pipeline.py` (994), 7 module `lib/` (`ade_stream_contract`, `atomic_state`, `batch_policy`, `job_identity`, `json_token_cursor`, `resource_evidence`, `resource_policy`), cả thư mục plan + 12 report.

Không có điểm rollback. Repo còn lưu `plans/reports/stash-skill-dev-260518.patch` và `uncommitted-skill-diff-260518.patch` — **sự cố y hệt đã xảy ra hồi 18/05 và đang lặp lại**.

**Fix: làm trước mọi thứ khác.** Commit lấy baseline rồi mới sửa.

### P2-2 — Script sản xuất nằm ở `/tmp`

`/tmp/pdf_convert_v5.sh` (7,2 KB) và `/tmp/fix_grounding_ids.py` là đường chạy thật hiện nay. Reboot là mất. Chúng chứa logic có giá trị chưa được đưa vào repo/test:
- `MAX_PAGES=250` — split để lách trần 256 fresh session (lý do file 449 trang bị refuse)
- `PDF_SOFT_QA_POLICY=allow-with-warning`
- `PDF_MODEL=gemini-3.1-pro-high`
- Skip file đã done, xử lý PDF mã hoá / trang trắng

**Fix:** đưa vào `skill/pdf-vision-parser/scripts/` hoặc thành mode của `run-folder.sh`, kèm test cho logic split.

### P2-3 — Test suite chưa có guard chống chạy khi đang có batch

Suite đụng systemd user units. Cần fail-fast nếu `owner-lease.json` còn hiệu lực hoặc có unit `pdfc-*` đang chạy.

### P3-1 — `.pyc` được commit vào git

Nhiều `__pycache__/*.pyc` là tracked-modified → `git status` nhiễu, diff giả mỗi lần chạy. Thêm `.gitignore` cho `__pycache__/`, `*.pyc`, `pdf-convert-output/` (91 MB), `.pytest_cache/`.

### P3-2 — Lớp oomd backstop vẫn chưa bật

`ManagedOOMSwap=auto`, `Swap Monitored CGroups` rỗng — đúng lỗ hổng report 13/07 chỉ ra, chưa xử lý sau 3 tuần.
```
sudo bash /home/dung/VIBE_CODING/plans/ops-scripts/m6-ram-livelock-backstop.sh
```
Không cần reboot.

### P3-3 — Slice rác tồn đọng

`pdfc3df747afa46835134adb4da7.slice` vẫn active sau khi batch chết. Tester 26/07 cũng ghi nhận slice legacy còn giữ page cache. Cần đường dọn cho operator (`run-folder.sh prune` đã có — kiểm tra xem nó có dọn được slice không).

---

## 5. Gate chưa được claim (theo `plans/reports/tester-260726-pdf-convert-safe-batch.md`, vẫn đúng)

- **Chưa từng chạy 100+ file thật với agy.** Test 120-file dùng worker giả để khỏi đốt 120 session model.
- File 275 MB / 449 trang bị **từ chối an toàn** trước khi gọi agy (449 session > trần 256). Cách split của v5 chưa vào repo/test.
- agy không expose token telemetry → giới hạn byte/pixel/process/cgroup/session có enforce, nhưng context ngữ nghĩa phía provider không đo được.
- Output watchdog poll 100 ms không phải filesystem quota.
- `batch_supervisor.py` và `safe_pdf_pipeline.py` cố ý >200 dòng; nếu tách sau này phải giữ nguyên file ownership và contract.

---

## 6. Thứ tự đề xuất

1. **Commit baseline** toàn bộ safe-batch + `.gitignore` (P2-1, P3-1). Không sửa gì trước bước này.
2. Thử **resume job `1e69b0a29c33a86e7b7778fe`** — chứng minh đường resume hoạt động khi `active-batch.json` đã mất (P1-3).
3. Đưa v5 vào repo, đổi `python3` → venv, bọc hậu xử lý trong scope có cap (P1-1, P2-2).
4. Sửa `cleanup_state()` chỉ dọn owner của mình (P1-2).
5. Guard test suite (P2-3), chạy backstop oomd (P3-2), dọn slice rác (P3-3).
6. Chỉ sau đó mới thử batch thật quy mô lớn — và bắt đầu từ 3–5 file.

---

## 7. Câu hỏi mở

1. **Vì sao `pdfconv5-main.service` dừng lúc 20:31:47?** Không phải OOM (peak 73 MB). Cần đọc `~/ANTIGRAVITY/pdf_convert_v5.log` đầy đủ + journal `_COMM` quanh mốc đó.
2. Teardown cây pdfc là do systemd kéo theo khi driver thoát, hay do `cleanup_state()` tự chạy? Quyết định cách fix P1-2.
3. Kết quả các slice đã xong của part 2 (tới 00093) có cứu được từ `work/` không, hay phải convert lại từ đầu?
4. Ai xoá `active-batch.json` mà để lại `.lock`? Nếu là teardown path thì ledger "durable" của Phase 4 chưa đạt yêu cầu.
5. Quota agy còn lại bao nhiêu — chưa xác định được tier Antigravity (free = reset tuần, Pro/Ultra = reset 5h). Ảnh hưởng trực tiếp tới việc có chạy nổi 100 file hay không.
