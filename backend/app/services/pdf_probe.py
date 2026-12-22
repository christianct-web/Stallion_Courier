"""Inspect an untrusted PDF. Run as a script by upload_guard, in its own process.

Reads the PDF on stdin, prints JSON. A crafted PDF can make a parser loop or
allocate without end; a separate process can be killed, a thread cannot.
Usage: python -I pdf_probe.py <max_pages>
"""
import io
import json
import resource
import sys

MEMORY_BYTES = 768 * 1024 * 1024
CPU_SECONDS = 20
MAX_TEXT = 200_000


def main() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    if reader.is_encrypted:
        print(json.dumps({"encrypted": True}))
        return
    pages = len(reader.pages)
    text = ""
    if 0 < pages <= int(sys.argv[1]):
        for page in reader.pages:
            try:
                text += (page.extract_text() or "") + "\n"
            except Exception:
                continue  # one unreadable page does not lose the others' text
            if len(text) > MAX_TEXT:
                break
    print(json.dumps({"encrypted": False, "pages": pages, "text": text[:MAX_TEXT]}))


if __name__ == "__main__":
    main()
