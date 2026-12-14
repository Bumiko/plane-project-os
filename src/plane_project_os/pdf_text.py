"""Isolated PDF text extraction for page_import."""
import sys


def main():
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024**2, 256 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    from .import_file import extract
    from .documents import MAX_TEXT
    from .files import MAX_FILE

    text = extract(sys.stdin.buffer.read(MAX_FILE + 1), ".pdf")
    if len(text) > MAX_TEXT:
        raise ValueError("PDF too large")
    sys.stdout.buffer.write(text.encode("utf-8"))


if __name__ == "__main__":
    main()
