import os
import re
import struct
from datetime import datetime


CALIBRE_LIBRARY_PATH = r"C:\calibre\library"   # ← your Calibre library root
CLIPPINGS_FILE_PATH  = r"C:\Users\yourusername\My Clippings.txt"         # ← path to My Clippings.txt
OUTPUT_FILE_NAME     = "compiled_quotes.txt"       # ← output file

EXTRACTION_PADDING   = 1200

RAGGED_EDGE_THRESHOLD = 50

def _palm_record_offsets(data):
    """Return a flat list of byte-offsets for every PalmDB record."""
    if len(data) < 78:
        raise ValueError("File too small to contain a PalmDB record list")
    num_records = struct.unpack_from('>H', data, 76)[0]
    offsets = []
    base = 78
    for i in range(num_records):
        pos = base + i * 8
        if pos + 4 > len(data):
            break
        offsets.append(struct.unpack_from('>I', data, pos)[0])
    return offsets


def _read_exth_kf8_boundary(data, mobi_ident_offset, mobi_hdr_len):
    """
    Scan the EXTH block (immediately after the MOBI header) for a type-121
    record which holds the KF8-stream boundary record index.
    Returns the index or None.
    """
    exth_start = mobi_ident_offset + mobi_hdr_len
    if len(data) < exth_start + 12:
        return None
    if data[exth_start:exth_start + 4] != b'EXTH':
        return None
    num_items = struct.unpack_from('>I', data, exth_start + 8)[0]
    pos = exth_start + 12
    for _ in range(num_items):
        if pos + 8 > len(data):
            break
        item_type = struct.unpack_from('>I', data, pos)[0]
        item_len  = struct.unpack_from('>I', data, pos + 4)[0]
        if item_type == 121 and item_len >= 12:
            val = struct.unpack_from('>I', data, pos + 8)[0]
            if val != 0xFFFFFFFF:
                return val
        if item_len < 8:   # guard against corrupt EXTH
            break
        pos += item_len
    return None


def _parse_mobi_header(data, record0_start):
    """
    Parse the PalmDOC + MOBI header from Record 0.
    Returns a dict with all fields needed for extraction.
    """
    if record0_start + 16 > len(data):
        raise ValueError("Record 0 is too short")

    # ── PalmDOC header (first 16 bytes of Record 0) ──────────────────────────
    compression   = struct.unpack_from('>H', data, record0_start + 0)[0]
    num_text_recs = struct.unpack_from('>H', data, record0_start + 8)[0]

    info = dict(
        compression      = compression,
        num_text_recs    = num_text_recs,
        mobi_version     = 6,        # default KF7
        encoding         = 'latin-1',
        kf8_boundary     = None,
        extra_data_flags = 0,
        has_mobi         = False,
    )

    mobi_ident_offset = record0_start + 16
    if len(data) < mobi_ident_offset + 24:
        return info

    if data[mobi_ident_offset: mobi_ident_offset + 4] != b'MOBI':
        return info

    info['has_mobi'] = True
    mobi_hdr_len  = struct.unpack_from('>I', data, mobi_ident_offset +  4)[0]
    mobi_encoding = struct.unpack_from('>I', data, mobi_ident_offset + 12)[0]

  
    mobi_version = struct.unpack_from('>I', data, mobi_ident_offset + 20)[0]

    info['mobi_version'] = mobi_version
    info['encoding']     = 'utf-8' if mobi_encoding == 65001 else 'latin-1'
    edf_abs = mobi_ident_offset + 0xF2
    if mobi_hdr_len >= 0xF4 and edf_abs + 2 <= len(data):
        info['extra_data_flags'] = struct.unpack_from('>H', data, edf_abs)[0]

    info['kf8_boundary'] = _read_exth_kf8_boundary(
        data, mobi_ident_offset, mobi_hdr_len)

    return info

def _trailing_entry_size(data):
    """
    Read a variable-length size integer from the END of `data`.
    Kindle encoding (reading right-to-left):
      • The rightmost byte has bit-7 SET (terminal) and contributes bits 0–6.
      • Each preceding byte has bit-7 CLEAR and contributes the next 7 bits.
    The returned value is the total byte count to strip (including size bytes).
    """
    n      = 0
    bitpos = 0
    for b in reversed(data[-4:]):   # at most 4 bytes needed
        n      |= (b & 0x7F) << bitpos
        bitpos += 7
        if b & 0x80:                # terminal byte
            break
    return n


def _strip_trailing_data(record_bytes, extra_data_flags):
    """
    Remove trailing entries from a raw MOBI text record before decompression.
    Trailing-entry types are signalled by bits 1..N of extra_data_flags.
    Bit 0 signals a multi-byte character overlap (separate handling).
    """
    if not extra_data_flags:
        return record_bytes

    data = bytearray(record_bytes)

    # Bits 1..N: one variable-length trailing entry per set bit
    flags = extra_data_flags >> 1          # skip bit 0; start checking from bit 1
    while flags and data:
        if flags & 1:
            n = _trailing_entry_size(data)
            if 0 < n <= len(data):
                data = data[:-n]
        flags >>= 1

    # Bit 0: multi-byte character overlap at record boundary
    if (extra_data_flags & 1) and data:
        n = (data[-1] & 0x3) + 1          # strip 1–4 bytes
        if n <= len(data):
            data = data[:-n]

    return bytes(data)


def _decompress_palmdoc(data):
    """
    PalmDOC (LZ77-variant) decompression — faithfully reconstructs the original
    HTML byte stream without any tag translation or encoding normalisation.
    """
    out = bytearray()
    i   = 0
    while i < len(data):
        b = data[i]; i += 1
        if b == 0x00:
            out.append(0)
        elif 1 <= b <= 8:
            out.extend(data[i: i + b]); i += b
        elif b <= 0x7F:
            out.append(b)
        elif b <= 0xBF:
            if i >= len(data): break
            nb   = data[i]; i += 1
            dist = ((b << 8 | nb) >> 3) & 0x7FF
            llen = (nb & 7) + 3
            if dist == 0: break
            for _ in range(llen):
                pos = len(out) - dist
                out.append(out[pos] if pos >= 0 else 0x20)
        else:                           # 0xC0–0xFF: space-encoded literal
            out.append(0x20)
            out.append(b ^ 0x80)
    return bytes(out)

def _format_and_multiplier(mobi_info):
    """
    Returns (format_label, multiplier, first_text_record_index).

    KF7 / Legacy MOBI  : mobi_version < 8, no KF8 boundary → 150 bytes/loc
    Dual-stream MOBI   : mobi_version < 8, KF8 boundary present → use KF8 stream (128)
    KF8 / AZW3         : mobi_version ≥ 8 → 128 bytes/loc
    """
    if mobi_info['mobi_version'] >= 8:
        return 'KF8/AZW3', 128, 1
    if mobi_info['kf8_boundary'] is not None:
        return 'Dual-stream KF8', 128, mobi_info['kf8_boundary'] + 1
    return 'KF7/MOBI', 150, 1


def _decompress_records(data, record_offsets, mobi_info, first_rec):
    """
    Decompress the text record range into a list of (stream_start_byte, bytes) pairs.
    Only the records that fall within the text-record range are processed.
    """
    num_recs     = mobi_info['num_text_recs']
    compression  = mobi_info['compression']
    extra_flags  = mobi_info['extra_data_flags']

    decompressed = []
    stream_pos   = 0

    for i in range(first_rec, first_rec + num_recs):
        if i >= len(record_offsets):
            break

        rec_start = record_offsets[i]
        rec_end   = record_offsets[i + 1] if (i + 1) < len(record_offsets) else len(data)
        raw       = data[rec_start:rec_end]

        # Strip trailing entries before decompression
        raw = _strip_trailing_data(raw, extra_flags)

        if compression == 2:            # PalmDOC
            try:
                dec = _decompress_palmdoc(raw)
            except Exception as e:
                print(f"  [WARN] PalmDOC decompress failed on record {i}: {e}")
                dec = raw
        elif compression == 1:          # No compression (common in KF8)
            dec = raw
        elif compression == 17480:      # Huff/CDIC (Kindle proprietary)
            print(f"  [WARN] Huff/CDIC on record {i}: full decoder not implemented; "
                  "raw bytes used — result may be degraded for this book.")
            dec = raw
        else:
            dec = raw

        decompressed.append((stream_pos, dec))
        stream_pos += len(dec)

    return decompressed


def _extract_window(records, start_loc, end_loc, multiplier):
    """
    Calculate target byte offsets and collect the byte window from the
    (stream_start, bytes) record pairs.
    """
    target_start = max(0, (start_loc - 1) * multiplier)
    target_end   = end_loc * multiplier

    win_start = max(0, target_start - EXTRACTION_PADDING)
    win_end   = target_end + EXTRACTION_PADDING

    collected = bytearray()
    for (rec_start, rec_bytes) in records:
        rec_end = rec_start + len(rec_bytes)
        if rec_end   <= win_start: continue
        if rec_start >= win_end:   break
        s = max(0, win_start - rec_start)
        e = min(len(rec_bytes), win_end - rec_start)
        collected.extend(rec_bytes[s:e])

    return bytes(collected)



def _clean_window(raw_bytes, encoding='utf-8'):
    """
    Decode → strip HTML tags (localised window only) → decode HTML entities →
    collapse whitespace → trim ragged sentence edges.
    """
    try:
        text = raw_bytes.decode(encoding, errors='replace')
    except Exception:
        text = raw_bytes.decode('latin-1', errors='replace')

    text = re.sub(r'<[^>]+>', ' ', text)

    text = (text
            .replace('&amp;',  '&')
            .replace('&lt;',   '<')
            .replace('&gt;',   '>')
            .replace('&nbsp;', ' ')
            .replace('&quot;', '"')
            .replace('&#8220;', '\u201c')
            .replace('&#8221;', '\u201d')
            .replace('&#8216;', '\u2018')
            .replace('&#8217;', '\u2019')
            .replace('&#8230;', '\u2026'))
    text = re.sub(r'&#\d+;', ' ', text)
    text = re.sub(r'&[a-zA-Z]+;', ' ', text)

    # Remove control / non-printable characters
    text = re.sub(r'[\x00-\x1F\x7F-\x9F]', ' ', text)
    text = ' '.join(text.split())

    if not text.strip():
        return "[No readable text in this window — location may be out of range]"

    # Split on sentence boundaries (conservative pattern to avoid false splits)
    sentences = re.split(r'(?<=[.!?…])\s+(?=[A-Z\u201c"\'])', text)

    if len(sentences) >= 3:
        # Only strip an edge fragment if it looks ragged (too short to be complete)
        start_idx = 1 if len(sentences[0])  < RAGGED_EDGE_THRESHOLD else 0
        end_slice = (len(sentences) - 1
                     if len(sentences[-1]) < RAGGED_EDGE_THRESHOLD
                     else len(sentences))
        return ' '.join(sentences[start_idx:end_slice])

    return text


def extract_quote(book_path, start_loc, end_loc, fragment=""):
    """
    Runs all four phases for one book file.
    Returns (quote_text, format_label, multiplier).
    """
    try:
        with open(book_path, 'rb') as f:
            data = f.read()
    except IOError as e:
        return f"[Error reading file: {e}]", '?', 0

    try:
        record_offsets = _palm_record_offsets(data)
    except Exception as e:
        return f"[PalmDB parse error: {e}]", '?', 0

    if not record_offsets:
        return "[No PalmDB records found]", '?', 0

    try:
        mobi_info = _parse_mobi_header(data, record_offsets[0])
    except Exception as e:
        return f"[MOBI header parse error: {e}]", '?', 0

    fmt_label, multiplier, first_rec = _format_and_multiplier(mobi_info)

    if mobi_info['kf8_boundary'] is not None:
        kf8_rec_start = record_offsets[mobi_info['kf8_boundary']]
        try:
            kf8_info = _parse_mobi_header(data, kf8_rec_start)
            mobi_info['num_text_recs'] = kf8_info['num_text_recs']
            mobi_info['compression']   = kf8_info['compression']
            mobi_info['extra_data_flags'] = kf8_info['extra_data_flags']
        except Exception:
            pass  # fall back to values from Record 0

    try:
        records = _decompress_records(data, record_offsets, mobi_info, first_rec)
    except Exception as e:
        return f"[Record decompression error: {e}]", fmt_label, multiplier

    if not records:
        return "[Decompression produced empty stream]", fmt_label, multiplier

    # Join decompressed records into a single continuous stream
    full_stream = b"".join(dec for (_, dec) in records)

    # Decode continuous stream into text
    enc = mobi_info.get('encoding', 'utf-8')
    try:
        stream_text = full_stream.decode(enc, errors='replace')
    except Exception:
        stream_text = full_stream.decode('latin-1', errors='replace')

    # Calibration using passive clipping fragment
    calibrated = False
    raw_start_byte_idx = 0
    raw_end_byte_idx = 0
    
    if calibrated:
        #  slice around the calibrated bounds (cast to int to be safe)
        win_start = int(max(0, raw_start_byte_idx - 600))
        win_end = int(min(len(full_stream), raw_end_byte_idx + 600))
        raw_window = full_stream[win_start:win_end]
        
        # Calculate actual multiplier for diagnostics
        if start_loc > 0:
            multiplier = raw_start_byte_idx / start_loc
    else:
        # Fall back to standard tag-drift corrected multipliers
        if fmt_label.startswith('KF8'):
            mult_val = 171.3
        else:
            mult_val = 150.25
        
        target_start = max(0, (start_loc - 1) * mult_val)
        target_end   = end_loc * mult_val
        win_start = int(max(0, target_start - EXTRACTION_PADDING))
        win_end   = int(target_end + EXTRACTION_PADDING)
        raw_window = full_stream[win_start:win_end]
        multiplier = mult_val

    if not raw_window:
        return ("[Location window is empty — "
                "location number may exceed book length]"), fmt_label, multiplier

    # ── Phase 4 ──
    quote = _clean_window(raw_window, enc)
    return quote, fmt_label, multiplier


def _diag_header(book_path, start_loc, end_loc):
    """Fallback diag header — unused because main loop computes it dynamically."""
    return ""


def _clean_title(t):
    t = t.lower()
    t = re.sub(r'\(.*?\)', '', t)
    t = t.replace('_', ' ').replace('-', ' ').replace(':', ' ')
    for ext in ('.epub', '.mobi', '.azw3', '.pdf'):
        t = t.replace(ext, '')
    t = re.sub(r'\s+by\s+.*$', '', t)
    t = re.sub(r':\s*book.*$', '', t)
    return t.strip()


def parse_clippings(file_path):
    """
    Parse My Clippings.txt.
    Skips: Bookmarks and entries without Location
    De-duplicates by (cleaned_title, start_loc, end_loc).
    """
    if not os.path.exists(file_path):
        return []

    with open(file_path, 'r', encoding='utf-8-sig') as f:
        content = f.read()

    items = []
    seen  = set()

    for entry in content.split('=========='):
        lines = [l.strip() for l in entry.split('\n') if l.strip()]
        if len(lines) < 3:
            continue

        header    = lines[0]
        meta_line = lines[1]
        fragment  = lines[-1] if len(lines) > 2 else ''

        if 'Your Bookmark' in meta_line:
            continue

        loc_m = re.search(r'Location\s+(\d+)(?:-(\d+))?', meta_line)
        if not loc_m:
            continue

        start_loc = int(loc_m.group(1))
        end_loc   = int(loc_m.group(2)) if loc_m.group(2) else start_loc


        key = (_clean_title(header), start_loc, end_loc)
        if key in seen:
            continue
        seen.add(key)

        date_m = re.search(r'Added on (.+)$', meta_line)
        items.append({
            'raw_title':    header,
            'search_title': _clean_title(header),
            'start_loc':    start_loc,
            'end_loc':      end_loc,
            'fragment':     fragment,
            'added_date':   date_m.group(1).strip() if date_m else '',
        })

    return items


def find_book_file(calibre_root, search_title):
    """
    Walk <library>/<Author>/<Title (id)>/ and match on cleaned title-folder name.
    Preferred formats: azw3 > mobi > epub (binary-math not applicable for epub).
    Returns (file_path, extension) or (None, None).
    """
    PREFERRED = ['.azw3', '.mobi', '.epub']
    best_path  = None
    best_fmt   = None
    best_score = 0.0

    sw = set(search_title.split())

    for author_dir in os.scandir(calibre_root):
        if not author_dir.is_dir():
            continue
        try:
            for title_dir in os.scandir(author_dir.path):
                if not title_dir.is_dir():
                    continue
                folder_w = set(_clean_title(title_dir.name).split())
                union    = len(sw | folder_w)
                if union == 0:
                    continue
                score = len(sw & folder_w) / union
                if score < 0.40 or score <= best_score:
                    continue
                for ext in PREFERRED:
                    hits = [f for f in os.listdir(title_dir.path)
                            if f.lower().endswith(ext)]
                    if hits:
                        best_path  = os.path.join(title_dir.path, hits[0])
                        best_fmt   = ext.lstrip('.')
                        best_score = score
                        break
        except PermissionError:
            continue

    return best_path, best_fmt


def main():
    sep = '=' * 72

    print(sep)
    print("Kindle Raw Binary Extract")
    print(sep)
    print()

    if not os.path.isdir(CALIBRE_LIBRARY_PATH):
        print(f"ERROR: Calibre library not found at: {CALIBRE_LIBRARY_PATH}")
        print("       Update CALIBRE_LIBRARY_PATH at the top of this script.")
        return

    # Handle path flexibility: look inside documents/ if running from root
    clippings_path = CLIPPINGS_FILE_PATH
    if not os.path.exists(clippings_path) and os.path.exists(os.path.join("documents", clippings_path)):
        clippings_path = os.path.join("documents", clippings_path)

    output_path = OUTPUT_FILE_NAME
    if not os.path.dirname(output_path) and os.path.exists("documents"):
        output_path = os.path.join("documents", output_path)

    print(f"Scanning library : {CALIBRE_LIBRARY_PATH}")
    print(f"Clippings file   : {clippings_path}")

    highlights = parse_clippings(clippings_path)
    if not highlights:
        print("No highlights found — check CLIPPINGS_FILE_PATH.")
        return

    print(f"Highlights parsed: {len(highlights)}\n")

    results   = []
    not_found = []

    for item in highlights:
        print(f"  [{item['start_loc']}-{item['end_loc']}] {item['raw_title']}")

        book_path, book_fmt = find_book_file(
            CALIBRE_LIBRARY_PATH, item['search_title'])

        if book_path is None:
            print("    → NOT FOUND in library")
            not_found.append(item['raw_title'])
            results.append({**item,
                            'quote':      '[Book not found in Calibre library]',
                            'format':     '?',
                            'multiplier': 0,
                            'book_path':  None,
                            'diag':       ''})
            continue

        print(f"    → {book_path}")

        if book_fmt in ('azw3', 'mobi'):
            quote, fmt_label, multiplier = extract_quote(
                book_path, item['start_loc'], item['end_loc'], item['fragment'])
            
            # Generate dynamic diagnostic math string using the calibrated multiplier
            try:
                with open(book_path, 'rb') as f:
                    data = f.read(4096)
                offsets = _palm_record_offsets(data)
                with open(book_path, 'rb') as f:
                    data = f.read(offsets[1] if len(offsets) > 1 else len(data))
                info = _parse_mobi_header(data, offsets[0])
                target = int((item['start_loc'] - 1) * multiplier)
                diag = (f"MOBI version={info['mobi_version']}  "
                        f"compression={info['compression']}  "
                        f"extra_data_flags=0x{info['extra_data_flags']:04X}  "
                        f"kf8_boundary={info['kf8_boundary']}  "
                        f"→ format={fmt_label}  multiplier={multiplier:.3f}  "
                        f"target_byte={target:,}")
            except Exception as e:
                diag = f"[diag error: {e}]"
        else:
            diag       = ''
            quote      = ('[EPUB: binary PalmDB location math is not applicable. '
                           'Convert this book to MOBI or AZW3 for extraction.]')
            fmt_label  = 'EPUB'
            multiplier = 0

        print(f"    → {diag}")

        results.append({
            **item,
            'quote':      quote,
            'format':     fmt_label,
            'multiplier': multiplier,
            'book_path':  book_path,
            'diag':       diag,
        })

    # ── Write output ──────────────────────────────────────────────────────────
    with open(output_path, 'w', encoding='utf-8') as out:
        out.write("Kindle Raw Binary Extractor Output\n")
        out.write(f"Generated : {datetime.now()}\n")
        out.write(f"Clippings : {clippings_path}\n")
        out.write(f"Library   : {CALIBRE_LIBRARY_PATH}\n")
        out.write(sep + '\n\n')

        for r in results:
            out.write(f"BOOK       : {r['raw_title']}\n")
            out.write(f"DATE ADDED : {r['added_date']}\n")
            out.write(f"LOCATION   : {r['start_loc']}-{r['end_loc']}\n")
            out.write(f"FORMAT     : {r['format']}  (multiplier: {r['multiplier']:.3f} bytes/loc)\n")
            out.write(f"FILE       : {r['book_path'] or 'N/A'}\n")
            if r['diag']:
                out.write(f"DIAG       : {r['diag']}\n")
            out.write('\nEXTRACTED QUOTE:\n')
            out.write(r['quote'] + '\n')
            out.write('\nFRAGMENT FROM CLIPPINGS (passive metadata — NOT used for matching):\n')
            out.write(r['fragment'] + '\n')
            out.write('\n' + sep + '\n\n')

        if not_found:
            out.write(f"\nBOOKS NOT FOUND IN LIBRARY ({len(not_found)}):\n")
            for t in not_found:
                out.write(f"  • {t}\n")

    print()
    print(f"Done. Results written to: {output_path}")
    print(f"Books not found: {len(not_found)}")


if __name__ == '__main__':
    main()
