---
description: Dispatch one PDF to the fail-closed sequential supervisor. Never process pages inline.
---

# /pdf-convert — supervised dispatcher only

$ARGUMENTS

This workflow is non-authoritative and must be installed only behind a verified
agy pre-dispatch hook. It must never render, inspect page images, write Markdown,
call a model, run QA/merge, or continue a conversation inside this slash turn.

The hook must validate one existing PDF, create a source-bound one-use token in
the private XDG runtime root, and execute:

```bash
python3 <skill-path>/scripts/pdf_convert_dispatch.py \
  --token "<one-use-token>" "/absolute/path/document.pdf"
```

The dispatcher consumes the token and invokes the same capped launcher as:

```bash
bash run-folder.sh --file "/absolute/path/document.pdf"
```

The launcher owns the queue and resource lifecycle. A slash turn must never
hold a document-wide prompt or conversation: each page slice gets a fresh agy
process, isolated HOME, bounded output/state quota, and a verified empty cgroup
before the next slice or file is allowed to start.

If the verified hook/token is absent, stop before preprocessing and tell the
operator to use the external command. Do not offer inline vision as a fallback.
Folder conversion is always external:

```bash
bash run-folder.sh --folder "/absolute/path/folder"
```
