# Brainstorm — pdf-convert: giải toả ToS + hợp thức hoá batch mode

- **Ngày:** 2026-08-02 20:43 (+07)
- **Repo:** `/home/dung/VIBE_CODING/1. OTHERS/pdf-convert`, branch `master`
- **Nguồn vào:** `~/ANTIGRAVITY/PDF_CONVERT_HANDOFF.md`, `plans/reports/from-audit-to-implementer-260802-2034-*.md`, scout runtime trực tiếp
- **Trạng thái:** đã thống nhất phương án; chưa implement

---

## 1. Kết luận một dòng

Việc dừng batch ngày 02/08 dựa trên **tiền đề sai về dữ kiện**; cách chạy hiện tại (bash script gọi `agy --print`) **không vi phạm ToS** và còn là pattern Google chủ động khuyến khích — việc cần làm là hợp thức hoá v5 vào repo, sửa 3 lỗi P1, thêm throttle, rồi chạy nốt 45 file.

---

## 2. Giải toả ToS — bằng chứng

### 2.1 Cáo buộc gốc

`PDF_CONVERT_HANDOFF.md`: *"Vi phạm Google Antigravity ToS Điều 6 — using third-party software (Hermes Agent) to access the Service."*

### 2.2 Hermes thực sự làm gì

`~/.hermes/logs/agent.log`:

| Giờ | Hành động |
|---|---|
| 20:30:52 | `Running job 'agy-pdf-convert-monitor'` — cron **đọc log**, read-only |
| 20:31:12 | `completed successfully` |
| 20:31:47 | `Killed pdf_convert_v5.sh (PID 589461)` + `Stopped pdfc systemd services` |
| 20:32:00 | `Killed leftover agy.real` |

Hermes **chưa bao giờ gọi `agy` để convert**. Nó đọc file và giết tiến trình. Thứ gọi `agy` là `/tmp/pdf_convert_v5.sh` → `bash run-folder.sh --file` → `agy --print`, chạy dưới tài khoản người dùng trên máy người dùng.

### 2.3 ToS thật sự nói gì

[antigravity.google/terms](https://antigravity.google/terms) — điều khoản liên quan duy nhất, nằm trong mục *"You must not abuse, harm, interfere with, or disrupt the Service"*:

> *"Using third party software, tools, or services to access the Service (e.g. using OpenClaw with Antigravity OAuth) is a breach of this Agreement."*

- **Không có** điều khoản nào về automated access, scripting, batch processing, programmatic use.
- **Không có** điều khoản rate limit / fair use trong ToS.
- Ví dụ Google chọn (OpenClaw + Antigravity OAuth) chỉ đích danh harness cướp OAuth chọc thẳng backend.

[FAQ](https://antigravity.google/docs/faq) nêu lý do: third-party access *"severely degrades the experience for legitimate product users"* — mối lo là lách giá trợ cấp, không phải là shell script.

### 2.4 Google endorse chính pattern đang dùng

[docs/cli/headless](https://antigravity.google/docs/cli/headless):

> *"script agent tasks, integrate with CI pipelines, and capture machine-readable output"*
> *"Use it whenever you need the agent's output in a program instead of a terminal UI."*

Có hẳn mục **"Example: run the agent in CI"** với script bash mẫu, xử lý exit code, parse kết quả. `--print`, `--output-format json`, `--json-schema`, `--print-timeout` là bề mặt tự động **chính thức**.

[Thread cộng đồng 175462](https://discuss.ai.google.dev/t/is-invoking-the-official-antigravity-cli-agy-print-from-a-third-party-developer-tool-an-acceptable-use/175462) hỏi đúng câu này, kết luận: CLI chính thức không sửa đổi + interface có tài liệu + tài khoản của chính mình = chấp nhận được; harness hijack OAuth = cấm. **Lưu ý: không có Google staff trả lời** — đây là đồng thuận cộng đồng, không phải phán quyết chính thức.

### 2.5 Rủi ro thật nằm ở đâu

Không phải cơ chế, mà là **cường độ**. 61 file trong ~29 giờ liên tục. Google đang ban tài khoản vì tải nặng ([The Register 23/02/2026](https://www.theregister.com/2026/02/23/google_antigravity_compute_burden/), [Techzine](https://www.techzine.eu/news/privacy-compliance/139032/google-intervenes-in-heavy-use-of-antigravity-and-gemini/)) — lý do Google nêu là *"autonomous third-party agents"* gây tải liên tục vượt thiết kế.

→ Xử lý bằng **throttle**, không phải bằng bỏ pipeline.

### 2.6 Vì sao KHÔNG chuyển sang Gemini API trả tiền

Report gốc khuyến nghị phương án này. Bác bỏ vì:
- Lý do nền (vi phạm ToS) đã chứng minh là sai.
- Phải viết lại `bounded_vision_runner.py` → **mất 3 tháng tinh chỉnh**: prompt ADE, QA sweep, xử lý figure-wall.
- Output có thể khác chất so với 72 file đã có → thư viện không đồng nhất.
- Chi phí $5-15 là nhỏ, nhưng chi phí thật là rework + mất tính đồng nhất.

Giữ lại như **lối thoát dự phòng** nếu Google siết quota thật.

---

## 3. Ba bí ẩn trong report hardening — đã giải

| Câu hỏi mở | Đáp án | Bằng chứng |
|---|---|---|
| #1 Vì sao `pdfconv5-main.service` dừng 20:31:47? | Hermes kill theo lệnh audit ToS | `agent.log` 20:31:47 |
| #2 Teardown do systemd hay `cleanup_state()`? | Không phải cả hai — `kill` từ ngoài | `jobs/<id>/checkpoint.json`: `reason: "signal"` |
| #3 Cứu được slice đã xong của part2? | **Cứu được toàn bộ** | 92/161 `page_*.md` còn nguyên; `resume.json` v2 đủ 161 page binding; `source.pdf` snapshot sha256 khớp `f92c8f60…`; `/tmp/pdf-split-work/069_-_TV_chan_thuyen_part2.pdf` vẫn còn |

Dry-run resume: `status: ready`. `cleanup_state()` **không** phải thủ phạm — nhưng vẫn phải sửa (mục 5.2), vì lỗi thiết kế là thật.

---

## 4. Hiện trạng đã xác minh

### 4.1 Output — tốt hơn report mô tả

| Chỉ số | Giá trị |
|---|---|
| Output JSON | 72 (đủ cặp `.provenance.json`) |
| Tổng trang | 7.226 |
| Tổng chunks | 110.122 |
| Tổng markdown | 21,3M ký tự |
| File rỗng/hỏng | **0** |

10 dòng `SUCCESS` trong 1-2 giây ở log v5 **không phải fake**: đó là output có sẵn từ v4 (01/08 13:04-14:43), `run-folder.sh` skip đúng qua `_valid_output_pair()`.

### 4.2 Đã xử lý trong phiên này

- **Commit `ecb7c9c`** — baseline safe-batch: `batch_supervisor.py` (1.356), `safe_pdf_pipeline.py` (994), `bounded_vision_runner.py` (352), 7 module `lib/`. Gỡ 13 `.pyc` khỏi index; ignore `pdf-convert-output/` (91 MB), `.pytest_cache/`, `scripts/.cache/`. Test **125 passed, 1 skipped**. → P2-1, P3-1 xong.
- **Dọn slice rác** `pdfc3df747afa46835134adb4da7` → P3-3 xong.
- **Xác minh resume** khi `active-batch.json` đã mất → P1-3 trả lời xong.

### 4.3 Còn tồn

| ID | Vấn đề |
|---|---|
| P1-1 | Hậu xử lý v5 (`step3_merge.py`, `fix_grounding_ids.py`) chạy uncapped, dùng `python3` hệ thống thay vì venv có pin PyMuPDF |
| P1-2 | `cleanup_state()` dùng `systemctl stop 'pdfc-*'` + `pkill -f` → giết supervisor của owner khác |
| P2-2 | Đường chạy sản xuất nằm ở `/tmp` — mất khi reboot, không test, không version |
| P2-3 | Test suite không guard khi có batch sống |
| P3-2 | oomd backstop chưa bật |

---

## 5. Phương án: `run-folder.sh --batch`

Đưa logic v5 vào repo thành mode chính thức, kế thừa phần đã chứng minh, sửa phần hỏng.

### 5.1 Kế thừa từ v5 (đã chứng minh qua 61 file)

| Logic | Vì sao giữ |
|---|---|
| `MAX_PAGES=250` + split Ghostscript | Lách trần `SESSION_LAUNCHES_PER_FILE=256`. Đây chính là thứ chặn file 860 trang hôm 01/08 |
| `is_converted()` | Skip file đã xong → resume miễn phí, kể cả sau reboot |
| `get_pages()` 4 tầng | `pdfinfo` → `-upw ""` (PDF mã hoá) → `qpdf` → grep `/Type /Page`. Cần cho PDF hỏng/mã hoá |
| Sắp xếp nhỏ→lớn | File nhỏ xong sớm, có kết quả ngay; file lớn để cuối |
| `PDF_SOFT_QA_POLICY=allow-with-warning` | SOFT-only không chặn merge — đúng chuẩn ade_fix |

### 5.2 Sửa (P1)

**P1-1 — hậu xử lý uncapped.** Bọc trong `mem_scope` (đã có sẵn ở `run-folder.sh` từ commit `9ff541d`), đổi `python3` → `$HOME/.claude/skills/.venv/bin/python3`. Merge chính là bước từng gây phình RAM (report 13/07).

**P1-2 — `cleanup_state()` giết nhầm owner.** Bỏ `pkill -f` theo tên tiến trình. Chỉ dọn unit khớp owner của chính mình: `pdfc-${OWNER}-*`. Kernel lock chống được 2 supervisor song song, **không** chống được `pkill` từ ngoài.

**P1-3 — teardown mất kết quả.** Đã xác minh resume hoạt động. Bổ sung: khi `--batch` gặp job `aborted` cùng `source_sha256`, tự resume thay vì bắt đầu lại.

### 5.3 Thêm: throttle

Rủi ro thật duy nhất. Ba tầng:

| Tầng | Cơ chế |
|---|---|
| Giữa file | Nghỉ cố định (mặc định 60s), env `PDF_BATCH_COOLDOWN` |
| Trần ngày | Mặc định 20 file/ngày, env `PDF_BATCH_DAILY_LIMIT`; đếm trong `completion-ledger.json` |
| Backoff lỗi | Gặp lỗi quota/429 → nghỉ dài (15 phút), thử lại 3 lần, rồi dừng sạch |

Mục tiêu: nhịp dùng giống người dùng bình thường, không phải tải liên tục 29 giờ.

### 5.4 Test cần thêm

- Split: `pages=250` (không split), `251` (2 phần), `860` (4 phần), `0` (skip)
- `is_converted()` khớp đúng stem, không false-positive
- `cleanup_state()` không đụng unit của owner khác
- Throttle: đếm ngày đúng, backoff kích hoạt đúng
- Guard (P2-3): fail-fast nếu `owner-lease.json` còn hiệu lực

---

## 6. Phương án đã cân nhắc và loại

| Phương án | Vì sao loại |
|---|---|
| Chuyển sang Gemini API trả tiền | Lý do nền sai; mất 3 tháng tinh chỉnh ADE+QA; output không đồng nhất với 72 file đã có. Giữ làm dự phòng |
| Google Document AI | OCR tốt cho text, kém cho layout phức tạp (sơ đồ tử vi). Không cho ra ADE grounding |
| Chạy tay 2-5 file/ngày | 45 file mất ~2 tuần; không giải quyết gì vì cơ chế vốn không vi phạm |
| Giữ v5 ở `/tmp` | Mất khi reboot; không test; lặp lại đúng sự cố 18/05 |
| Nâng `SESSION_LAUNCHES_PER_FILE` > 256 | Đụng `MAX_METADATA_PAGES`, resume ledger, budget. Split ở tầng trên an toàn hơn |

---

## 7. Thứ tự thực hiện

1. ~~Commit baseline~~ — **xong** (`ecb7c9c`)
2. Sửa P1-2 (`cleanup_state` theo owner) — nguy hiểm nhất, làm trước
3. Đưa v5 vào repo thành `--batch`, sửa P1-1 (venv + cgroup scope)
4. Thêm throttle 3 tầng
5. Viết test (mục 5.4) + guard P2-3
6. Bật oomd backstop (P3-2): `sudo bash plans/ops-scripts/m6-ram-livelock-backstop.sh`
7. **Resume `069 part2`** (92 trang có sẵn) — kiểm chứng đường resume thật
8. Chạy thử 3-5 file nhỏ
9. Chạy nốt 45 file với throttle

---

## 8. Rủi ro còn lại

| Rủi ro | Mức | Giảm thiểu |
|---|---|---|
| Google siết quota giữa chừng | Trung bình | Backoff + trần ngày; dự phòng Gemini API |
| Chưa từng chạy 100+ file thật với agy | Trung bình | Test 120-file dùng worker giả. Bước 7-8 là kiểm chứng thật đầu tiên |
| Figure wall (8/24 file Tứ hóa phải cứu tay) | Chưa rõ | Không biết pipeline mới xử lý ra sao — theo dõi ở bước 8 |
| Thread ToS không có Google trả lời chính thức | Thấp | ToS + docs headless đã đủ rõ; nếu cần chắc chắn tuyệt đối thì hỏi support |
| `014` (Tứ hóa) còn box pixel thay vì `[0,1]` | Thấp | Post-process chia PNG W/H — việc riêng, không chặn batch |

---

## 9. Câu hỏi mở

1. **Tier Antigravity hiện tại là gì?** Free reset tuần, Pro/Ultra reset 5h. Quyết định trần ngày đặt bao nhiêu cho hợp lý. Chưa xác định được từ CLI.
2. **Pipeline mới xử lý figure wall thế nào?** Ở kiến trúc cũ, 8/24 file Tứ hóa kẹt và phải salvage tay. Chưa có dữ liệu cho `safe_pdf_pipeline.py`.
3. **69 file trong `pdf-convert-output/` vs 26 trong `SÁCH CONVERT/`** — hai thư mục output khác nhau, chưa rõ có gộp không.
4. Cron monitor `agy-pdf-convert-monitor` đã biến mất khỏi `hermes cron list` (không chỉ pause). Nếu muốn giám sát lại thì phải tạo mới — nhưng theo kết luận mục 2, monitor read-only không phải vấn đề ToS.
