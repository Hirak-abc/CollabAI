from urllib.parse import quote

def attachment_header(filename: str) -> str:
    """
    Build a Content-Disposition value for an already sanitised filename.

    HTTP headers cannot carry arbitrary Unicode, so non-ASCII names are sent
    percent-encoded in filename* (RFC 5987), with an ASCII fallback in filename.
    """
    fallback = "".join(c if c.isascii() else "_" for c in filename)
    header = f'attachment; filename="{fallback}"'
    if fallback != filename:
        header += f"; filename*=UTF-8''{quote(filename, safe='')}"
    return header
