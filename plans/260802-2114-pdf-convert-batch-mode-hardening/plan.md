---
status: pending
created: 2026-08-02 21:14 +07
brainstorm: plans/reports/brainstorm-260802-2043-pdf-convert-tos-clearance-and-batch-mode-consolidation-report.md
baseline_commit: ecb7c9c
---

# Plan — pdf-convert: hợp thức hoá batch mode + hardening

## Mục tiêu

Đưa logic sản xuất từ `/tmp/pdf_convert_v5.sh` vào repo thành `run-folder.sh --batch`, sửa 3 lỗi P1, thêm throttle, để chạy nốt **44 file** Nam phái an toàn và có thể lặp lại.

## Bối cảnh đã xác lập

- ToS **không cấm** scripting `agy --print` — Google endorse trong docs headless. Việc dừng 02/08 dựa trên tiền đề sai (xem brainstorm report §2).
- Tier **Ultra** → quota reset 5h, rộng. Throttle chỉ cần nhẹ, không cần trần ngày cứng.
- Baseline `ecb7c9c` đã commit, test 125 passed.
- Output đã gộp: `SÁCH CONVERT/Tử vi Nam phái (Tam hợp phái)/` và `SÁCH CONVERT/Tử vi Tứ hóa Bắc phái/`.

## Trạng thái nguồn (đo 02/08 21:14)

| Chỉ số | Giá trị |
|---|---|
| Source Nam phái | 106 pdf |
| Đã có output (theo số hiệu) | 62 |
| **Còn lại** | **44** |
| Job dở | `069` part2 — 92/161 trang đã convert, resume ledger còn nguyên |

---

## Phase 1 — Sửa `cleanup_state()` giết nhầm owner (P1-2)

**Vì sao trước tiên:** đây là lỗi nguy hiểm nhất. `pkill -f 'batch_supervisor'` giết mọi supervisor bất kể của ai. Kernel lock chống được 2 supervisor song song, không chống được `pkill` từ ngoài.

**File:** `skill/pdf-vision-parser/scripts/batch_cleanup.sh` (mới) — tách riêng vì v5 hiện gọi inline.

**Thay đổi:**
- Bỏ hoàn toàn `pkill -f` theo tên tiến trình.
- Chỉ dọn unit khớp owner của chính mình: `systemctl --user stop "pdfc-${OWNER}-*"`.
- `OWNER` lấy từ `owner-lease.json` nếu lease còn hiệu lực, hoặc sinh mới.
- Không `rm -rf jobs/*/` vô điều kiện — chỉ xoá job có `checkpoint.json` với `status` thuộc `{completed, failed}`; giữ `aborted` để resume.

**Verify:** test mới `tests/test_batch_cleanup.py` — tạo 2 unit giả khác owner, chạy cleanup, khẳng định unit của owner khác còn sống.

---

## Phase 2 — Đưa v5 vào repo thành `--batch` (P2-2)

**File:**
- `skill/pdf-vision-parser/scripts/batch_folder_driver.sh` (mới, ~180 dòng) — logic v5 đã sửa
- `run-folder.sh` — thêm nhánh `--batch <folder>`, giữ nguyên `--file`/`--folder`/`prune`

**Kế thừa từ v5 (đã chứng minh qua 62 file):**

| Logic | Chi tiết |
|---|---|
| Split | `MAX_PAGES=250` (env `PDF_BATCH_MAX_PAGES`), Ghostscript `-dFirstPage/-dLastPage` |
| Skip | Nhận diện theo **số hiệu tài liệu** (`^\d{3}`) thay vì job_id — xem Phase 2b |
| `get_pages()` | 4 tầng: `pdfinfo` → `pdfinfo -upw ""` → `qpdf --show-npages` → grep `/Type /Page` |
| Thứ tự | Sắp xếp nhỏ→lớn, có kết quả sớm |
| QA policy | `PDF_SOFT_QA_POLICY=allow-with-warning` |

**Sửa so với v5:**
- Hậu xử lý (`step3_merge.py`, fix grounding) chạy qua `mem_scope` + venv python — xem Phase 3.
- Gọi `batch_cleanup.sh` thay vì inline `pkill`.
- Split part ghi vào `$XDG_RUNTIME_DIR/pdf-split-work/` thay vì `/tmp` (nhất quán với yêu cầu XDG của supervisor).

### Phase 2b — Sửa lỗ hổng skip với file đã split

**Vấn đề phát hiện khi đo:** `job_id = sha256(path+dev+ino+digest)` deterministic cho file nguyên, nhưng file split ra part trong `/tmp` → job_id thuộc về file part, không phải file gốc. Kết quả: `059` đã convert đủ 2 part nhưng job_id file gốc không khớp → **sẽ convert lại từ đầu**. Đo thực tế: khớp job_id chỉ 36/106, khớp số hiệu 62/106.

**Giải pháp:** thêm sidecar `batch-manifest.json` trong output dir, ghi `{document_number, source_basename, source_sha256, parts: [output_names], completed_at}`. `is_converted()` đọc sidecar trước, fallback về so khớp số hiệu.

**Verify:** test `tests/test_batch_folder_driver.py::test_skip_split_file` — file 2 part đã xong phải được skip.

---

## Phase 3 — Bọc hậu xử lý trong cgroup + venv (P1-1)

**File:** `batch_folder_driver.sh`

**Thay đổi:**
- `python3` → `$HOME/.claude/skills/.venv/bin/python3` (nơi PyMuPDF được pin trong `scripts/requirements.txt`).
- Mọi lệnh hậu xử lý bọc `mem_scope "$PREP_MEM_CAP"` — helper đã có sẵn trong `run-folder.sh` từ `9ff541d`, cần export hoặc source lại.
- Merge là bước từng gây phình RAM (report 13/07) — đây là lỗ hổng "uncapped fallback" mà plan safe-batch tuyên bố không được tồn tại.

**Verify:** chạy merge một file lớn đã có sẵn pages, kiểm tra `/proc/<pid>/cgroup` chứa `run-r*.scope`.

---

## Phase 4 — Throttle (điều chỉnh cho Ultra tier)

**File:** `batch_folder_driver.sh`

| Tầng | Mặc định | Env |
|---|---|---|
| Nghỉ giữa file | 30s | `PDF_BATCH_COOLDOWN` |
| Backoff khi lỗi quota/429 | 15 phút, thử lại 3 lần rồi dừng sạch | `PDF_BATCH_BACKOFF` |
| Trần ngày | **không đặt** (Ultra quota rộng) | `PDF_BATCH_DAILY_LIMIT` nếu muốn bật |

Mục tiêu: nhịp giống dùng bình thường, không phải tải liên tục 29 giờ như lần trước.

**Verify:** test đếm thời gian nghỉ; giả lập exit code quota → khẳng định backoff kích hoạt.

---

## Phase 5 — Guard test suite + oomd (P2-3, P3-2)

- `tests/conftest.py` (mới): fixture session-scope fail-fast nếu `owner-lease.json` còn hiệu lực hoặc có unit `pdfc-*` đang chạy. Lý do: suite đụng systemd user units; phiên audit 02/08 đã chạy pytest khi batch đang sống.
- Bật oomd backstop: `sudo bash /home/dung/VIBE_CODING/plans/ops-scripts/m6-ram-livelock-backstop.sh` (không cần reboot).

---

## Phase 6 — Kiểm chứng thật

1. **Resume `069` part2** — 92/161 trang có sẵn, chứng minh đường resume hoạt động khi `active-batch.json` đã mất.
2. **3-5 file nhỏ** (`076`, `062`, `009` — đều <1MB) — xác nhận `--batch` chạy đúng end-to-end.
3. **44 file** với throttle.

**Gate:** không sang bước sau nếu bước trước có file fail không giải thích được.

---

## Rủi ro

| Rủi ro | Giảm thiểu |
|---|---|
| Chưa từng chạy 100+ file thật với agy (test 120-file dùng worker giả) | Phase 6 chia 3 bước tăng dần |
| Figure wall — 8/24 file Tứ hóa từng kẹt phải cứu tay; chưa rõ pipeline mới xử lý sao | Theo dõi ở Phase 6 bước 2 |
| File 221MB (`102`) — lớn nhất từng gặp | Để cuối cùng, sau khi 43 file kia xong |
| Sửa `cleanup_state` làm hỏng đường dọn hiện tại | Test Phase 1 trước khi dùng thật |

## Câu hỏi mở

1. Pipeline mới xử lý figure wall thế nào? Chưa có dữ liệu — chỉ biết được sau Phase 6 bước 2.
2. `pdf-convert-output/` (72 file bản gốc) có xoá sau khi verify bản copy trong `SÁCH CONVERT/` không?
3. Thư viện cũ trong 2 folder phái (22 + 27 file, schema có `.quality.json`) có cần chuyển sang schema ADE mới không, hay để nguyên?
