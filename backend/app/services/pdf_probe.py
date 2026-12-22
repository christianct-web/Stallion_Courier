"""Inspect an untrusted PDF. Run as a script by upload_guard, in its own process.

Reads the PDF on stdin, prints JSON. A crafted PDF can make a parser loop or
allocate without end; a separate process can be killed, a thread cannot.
Usage: python -I pdf_probe.py <max_pages> <max_chars>
"""
import io
import json
import resource
import sys

MEMORY_BYTES = 768 * 1024 * 1024
CPU_SECONDS = 20


def main() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    if reader.is_encrypted:
        print(json.dumps({"encrypted": True}))
        return
    pages = len(reader.pages)
    max_pages, max_chars = int(sys.argv[1]), int(sys.argv[2])
    parts, size = [], 0
    if 0 < pages <= max_pages:
        try:
            for page in reader.pages:
                parts.append(page.extract_text() or "")
                size += len(parts[-1])
                if size > max_chars:
                    break
        except MemoryError:
            raise
        except Exception:
            parts = None
    too_long = size > max_chars
    text = None if parts is None or too_long else "\n".join(parts)
    print(json.dumps({"encrypted": False, "pages": pages, "text": text, "too_long": too_long}))


if __name__ == "__main__":
    main()
