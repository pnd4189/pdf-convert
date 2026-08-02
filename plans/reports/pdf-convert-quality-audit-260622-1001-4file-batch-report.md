# pdf-convert spec-compliance audit — 4-file batch (2026-06-22)

Re-audit theo SKILL.md + pdf-convert.workflow.md (spec ADE Landing.AI). Sửa sai lầm audit trước: `chunk_level.content` KHÔNG chứa `<a id>` (spec dòng 93) — anchor/box nằm ở `grounding`. Việc "no-anchor trong content" là ĐÚNG spec.

## Spec gates (SKILL.md)
- metadata: source/total_pages/total_chunks/grounded_elements/schema_version.
- grounding: map chunk_id → {page, type, box normalized 0-1}.
- chunk content: KHÔNG chứa `<a id>` (anchor ở grounding).
- Bảng: **HTML `<table>` bắt buộc + cell ID** (spec dòng 60-63: "TUYỆT ĐỐI CẤM markdown table").
- Ontology `<:: [mô tả] : figure ::>` cho sơ đồ/tinh đồ/biểu đồ.
- visual_candidates: PDF scanned → flag all pages "uncovered_dark_pixel" (noise, spec dòng 115-122 đã acknowledge).

## Kết quả audit (spec-compliant)

| file | meta | grounding(box) | content-anchor | md-table | html-table | ontology | types | VERDICT |
|---|---|---|---|---|---|---|---|---|
| trung_chau (900) | ✅ | ✅ 897 | ✅ 0 (đúng) | ❌ **151** | 0 | ❌ 0 | chunkText only | **VI PHẠM** |
| hi_ki (333) | ✅ | ✅ 3086 | ✅ 0 | ✅ 0 | ✅ 180 | ✅ 67 | Text/Heading/Table/Figure | **ĐẠT** |
| phi_tinh (82) | ✅ | ✅ 844 | ✅ 0 | ✅ 0 | 0 | ✅ 1 | Text/Heading/Figure | **ĐẠT** |
| quyen_thuong (608) | ✅ | ✅ 608 | ✅ 0 | ❌ **277** | 0 | ❌ 0 | chunkText only | **VI PHẠM** |

## Phân tích
- **hi_ki + phi_tinh: ĐẠT spec đầy đủ.** HTML table + ontology + đúng chunk types. Content đầy đủ.
- **trung_chau + quyen_thuong: VI PHẠM 2 điểm HARD:**
  1. **Markdown table** (cấm spec): trung_chau 151 trang (bảng lá số Tử Vi 12 cung), quyen_thuong 277 trang (bảng ngũ hành/y học). Pro dùng `|---|` thay HTML `<table id=...>` + cell ID.
  2. **Figure ontology thiếu** (onto=0, chỉ chunkText): bảng lá số Tử Vi (trung_chau) là tinh đồ → spec dòng 68 yêu cầu `<::...:figure::>` mô tả nút/ô/quan hệ không gian. Pro không làm.
- Content TEXT: đủ + đúng cho cả 4 file (0 rỗng, page coverage đầy đủ, không OCR artifact). Chỉ STRUCTURE (table format) sai spec ở 2 file.

## Tổn thất rework (nếu muốn spec-compliant)
- trung_chau: ~151 trang có markdown table → re-vision HTML table + cell ID + figure ontology.
- quyen_thuong: ~277 trang → re-vision HTML table.
- Tổng ~428 trang cần re-extract. Pro phải được prompt lại để xuất HTML table (vấn đề: Pro mặc định dùng markdown table, đã retry 10 lần không sửa → cần prompt hướng dẫn rõ hoặc post-process).

## Đề xuất
1. **Accept hiện tại**: content text OK cho 4 file. Dùng được nếu downstream chỉ cần text/đọc.
2. **Rework 2 file vi phạm** (trung_chau + quyen_thuong): re-vision các trang có table (~428 trang) với prompt bắt buộc HTML table + cell ID + figure ontology. Hoặc post-process markdown→HTML table + auto cell ID (không cần Pro, nhưng box coords + figure mô tả thì cần vision).
3. **Lưu ý root cause**: Pro mặc định markdown table, không tuân HTML-table spec dù SKILL.md yêu cầu. Đây là vấn đề prompt/model, wrapper retry 10 lần không fix được → cần thay đổi cách yêu cầu (VD: few-shot example HTML table trong SKILL.md, hoặc post-process converter).

## Unresolved
- Downstream có bắt buộc HTML table + figure ontology không? → quyết định có rework hay không.
- Pro có tuân HTML table nếu được prompt ví dụ cụ thể không? (chưa test).
