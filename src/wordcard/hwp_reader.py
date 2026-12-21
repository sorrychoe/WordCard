"""보호되지 않은 HWP 5.x의 본문을 로컬에서 읽는다."""
from io import BytesIO
from pathlib import Path
import re
import struct
import time
import zlib
import olefile

MAX_FILE = 20 * 1024 * 1024
MAX_BODY = 32 * 1024 * 1024
MAX_TEXT = 100000
INVALID = "HWP 본문을 읽지 못했습니다. 지원되는 HWP 5.x 파일인지 확인하거나 글을 직접 붙여넣어 주세요."


def check_read(cancel, deadline):
    """취소와 처리 시간 제한을 확인한다."""
    if cancel is not None and cancel.is_set():
        raise ValueError("설교문 읽기를 취소했습니다.")
    if time.monotonic() > deadline:
        raise ValueError("설교문 읽기가 10초를 넘었습니다. 파일을 나누거나 글을 직접 붙여넣어 주세요.")


def paragraph_text(data):
    """UTF-16 문단의 인라인 제어 정보를 건너뛰고 일반 문자를 보존한다."""
    if len(data) % 2:
        raise ValueError(INVALID)
    output = bytearray()
    offset = 0
    while offset < len(data):
        code = struct.unpack_from('<H', data, offset)[0]
        width = 16 if 1 <= code <= 9 or 11 <= code <= 12 or 14 <= code <= 23 else 2
        if offset + width > len(data):
            raise ValueError(INVALID)
        if code >= 32:
            output.extend(data[offset:offset + 2])
        elif code in (10, 13):
            output.extend(b'\n\0')
        elif code in (9, 30, 31):
            output.extend(b' \0')
        elif code == 24:
            output.extend(b'-\0')
        offset += width
    return output.decode('utf-16le').strip()


def section_text(data, cancel, deadline):
    """본문 레코드 경계를 검증하고 중첩 문단도 저장 순서대로 읽는다."""
    paragraphs = []
    offset = 0
    while offset < len(data):
        check_read(cancel, deadline)
        if len(data) - offset < 4:
            raise ValueError(INVALID)
        header = struct.unpack_from('<I', data, offset)[0]
        tag, size = header & 0x3ff, header >> 20
        offset += 4
        if size == 0xfff:
            if len(data) - offset < 4:
                raise ValueError(INVALID)
            size = struct.unpack_from('<I', data, offset)[0]
            offset += 4
        if size > len(data) - offset:
            raise ValueError(INVALID)
        if tag == 67:
            text = paragraph_text(data[offset:offset + size])
            if text:
                paragraphs.append(text)
        offset += size
    return '\n\n'.join(paragraphs)


def read_hwp(path: Path, cancel=None) -> str:
    """크기 제한 안에서 HWP 전문을 추출하며 보호 문서와 손상 데이터를 거부한다."""
    path = Path(path)
    deadline = time.monotonic() + 10
    if path.suffix.lower() != '.hwp':
        raise ValueError(".hwp 파일을 선택해 주세요. HWPX·PDF는 아직 지원하지 않습니다.")
    try:
        with path.open('rb') as source:
            raw = source.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE:
            raise ValueError("HWP 파일은 20MiB까지 읽을 수 있습니다. 파일을 나눠 주세요.")
        check_read(cancel, deadline)
        with olefile.OleFileIO(BytesIO(raw), raise_defects=olefile.DEFECT_INCORRECT) as document:
            header = document.openstream('FileHeader').read(256)
            if len(header) != 256 or header[:32] != b'HWP Document File'.ljust(32, b'\0') or header[35] != 5:
                raise ValueError(INVALID)
            flags = struct.unpack_from('<I', header, 36)[0]
            if flags & ((1 << 1) | (1 << 2) | (1 << 4) | (1 << 8) | (1 << 10) | (1 << 13)):
                raise ValueError("암호·배포용·보안 문서는 지원하지 않습니다. 읽을 수 있는 일반 HWP 파일을 선택해 주세요.")
            sections = [entry for entry in document.listdir() if len(entry) == 2 and entry[0] == 'BodyText' and re.fullmatch(r'Section\d+', entry[1])]
            sections.sort(key=lambda entry: int(entry[1][7:]))
            if not sections or [int(entry[1][7:]) for entry in sections] != list(range(len(sections))):
                raise ValueError(INVALID)
            parts = []
            remaining = MAX_BODY
            for entry in sections:
                check_read(cancel, deadline)
                if document.get_size(entry) > MAX_FILE:
                    raise ValueError(INVALID)
                body = document.openstream(entry).read()
                if flags & 1:
                    decoder = zlib.decompressobj(-15)
                    body = decoder.decompress(body, remaining + 1)
                    if len(body) > remaining or not decoder.eof or decoder.unused_data:
                        raise ValueError("HWP 본문이 너무 크거나 압축 형식이 잘못되었습니다. 파일을 나눠 주세요.")
                remaining -= len(body)
                if remaining < 0:
                    raise ValueError("HWP 본문은 압축 해제 후 32MiB까지 지원합니다. 파일을 나눠 주세요.")
                parts.append(section_text(body, cancel, deadline))
                if sum(map(len, parts)) + 2 * (len(parts) - 1) > MAX_TEXT:
                    raise ValueError("설교문은 10만 자까지 읽을 수 있습니다. 파일을 나눠 주세요.")
            result = '\n\n'.join(filter(None, parts))
            if not result.strip():
                raise ValueError("읽을 수 있는 본문이 없습니다. 이미지 문서는 지원하지 않습니다. 글을 직접 붙여넣어 주세요.")
            return result
    except (OSError, UnicodeError, struct.error, zlib.error):
        raise ValueError(INVALID) from None
