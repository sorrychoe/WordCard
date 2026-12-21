"""외부 요청 없이 HWP 입력과 요약·환경 설정을 검증한다."""
from io import BytesIO
import json
from pathlib import Path
import struct
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
import zlib
from wordcard.hwp_reader import paragraph_text, read_hwp, section_text
from wordcard.project import Project, load_project, save_project
from wordcard.summarizer import MAX_INPUT, openai_config, summarize

SUMMARY = '감사하는 삶\n\n작은 일에서 감사를 발견합니다.\n\n이번 주 감사한 일을 나눕시다.'


def record(text, extended=False):
    """자체 작성 문장으로 HWP 문단 텍스트 레코드를 만든다."""
    data = (text + '\r').encode('utf-16le')
    size = 0xfff if extended else len(data)
    return struct.pack('<I', 67 | size << 20) + (struct.pack('<I', len(data)) if extended else b'') + data


def compound_hwp(path, body, flags=0):
    """작은 비압축 HWP 테스트용 실제 OLE 컨테이너를 작성한다."""
    free, end = 0xffffffff, 0xfffffffe
    header = bytearray(512)
    header[:8] = bytes.fromhex('d0cf11e0a1b11ae1')
    struct.pack_into('<HHHHH', header, 24, 0x3e, 3, 0xfffe, 9, 6)
    struct.pack_into('<IIIIIIIII', header, 40, 0, 1, 1, 0, 4096, end, 0, end, 0)
    struct.pack_into('<109I', header, 76, 0, *([free] * 108))
    fat = [free] * 128
    fat[0], fat[1] = 0xfffffffd, end
    for start in (2, 10):
        for i in range(start, start + 7):
            fat[i] = i + 1
        fat[start + 7] = end
    directory = bytearray(512)
    for index, (name, kind, right, child, start, size) in enumerate([
        ('Root Entry', 5, free, 1, end, 0),
        ('FileHeader', 2, 2, free, 2, 4096),
        ('BodyText', 1, free, 3, end, 0),
        ('Section0', 2, free, free, 10, 4096),
    ]):
        offset = index * 128
        name_bytes = (name + '\0').encode('utf-16le')
        directory[offset:offset + len(name_bytes)] = name_bytes
        struct.pack_into('<HBBIII', directory, offset + 64, len(name_bytes), kind, 1, free, right, child)
        struct.pack_into('<IQ', directory, offset + 116, start, size)
    file_header = bytearray(4096)
    file_header[:32] = b'HWP Document File'.ljust(32, b'\0')
    struct.pack_into('<II', file_header, 32, 0x05000000, flags)
    padding = 4096 - len(body) - 4
    body += struct.pack('<I', padding << 20) + b'\0' * padding
    path.write_bytes(header + struct.pack('<128I', *fat) + directory + file_header + body)


def response(text=SUMMARY, status='completed'):
    """OpenAI HTTP JSON 응답을 메모리 스트림으로 만든다."""
    return BytesIO(json.dumps({'status': status, 'output': [
        {'type': 'message', 'status': 'completed', 'content': [{'type': 'output_text', 'text': text}]}
    ]}).encode())


class HwpTests(unittest.TestCase):
    """실제 컨테이너와 모의 스트림으로 추출 경계와 오류를 검증한다."""
    def test_actual_compound_and_protected(self):
        """실제 OLE 파일의 본문을 읽고 보호 플래그가 있으면 거부한다."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '설교.hwp'
            compound_hwp(path, record('제목') + record('직접 작성한 설교문입니다.', True))
            self.assertEqual(read_hwp(path), '제목\n\n직접 작성한 설교문입니다.')
            for flags in (2, 4, 16, 256, 1024, 8192):
                compound_hwp(path, record('본문'), flags)
                with self.assertRaisesRegex(ValueError, '보안 문서'):
                    read_hwp(path)

    def test_controls_surrogates_and_truncation(self):
        """제어 정보·서로게이트를 정확히 처리하고 잘린 레코드를 거부한다."""
        data = '시작'.encode('utf-16le') + struct.pack('<8H', 9, 0, 0, 0, 0, 0, 0, 9) + '끝 😀'.encode('utf-16le')
        self.assertEqual(paragraph_text(data), '시작 끝 😀')
        for data in (b'x', b'\x09\0', b'\0\xd8'):
            with self.assertRaises(ValueError):
                paragraph_text(data)
        for data in (b'123', struct.pack('<I', 67 | (0xfff << 20)), record('본문')[:-1]):
            with self.assertRaises(ValueError):
                section_text(data, None, time.monotonic() + 10)

    def test_compressed_sections_order_and_limits(self):
        """압축 본문 여러 구역과 크기 제한·취소·잘못된 압축을 검증한다."""
        header = b'HWP Document File'.ljust(32, b'\0') + struct.pack('<II', 0x05000000, 1) + bytes(216)
        bodies = {f'BodyText/Section{i}': zlib.compress(record(str(i)))[2:-4] for i in range(11)}
        bodies['FileHeader'] = header
        document = MagicMock()
        document.__enter__.return_value = document
        document.listdir.return_value = [key.split('/') for key in sorted(bodies) if key != 'FileHeader']
        document.get_size.side_effect = lambda entry: len(bodies['/'.join(entry)])
        document.openstream.side_effect = lambda entry: BytesIO(bodies[entry if isinstance(entry, str) else '/'.join(entry)])
        with tempfile.TemporaryDirectory() as directory, patch('wordcard.hwp_reader.olefile.OleFileIO', return_value=document):
            path = Path(directory) / '설교.hwp'
            path.write_bytes(b'container mocked')
            self.assertEqual(read_hwp(path), '\n\n'.join(map(str, range(11))))
            with patch('wordcard.hwp_reader.MAX_BODY', 4), self.assertRaises(ValueError):
                read_hwp(path)
            bodies['BodyText/Section0'] = b'invalid'
            with self.assertRaises(ValueError):
                read_hwp(path)
            cancel = Event()
            cancel.set()
            with self.assertRaisesRegex(ValueError, '취소'):
                read_hwp(path, cancel)

    def test_invalid_file(self):
        """다른 형식·손상 파일·빈 본문을 거부한다."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '설교.hwp'
            path.write_bytes(b'not an hwp')
            with self.assertRaises(ValueError):
                read_hwp(path)
            with self.assertRaisesRegex(ValueError, 'HWPX'):
                read_hwp(path.with_suffix('.hwpx'))
            compound_hwp(path, record(''))
            with self.assertRaisesRegex(ValueError, '본문이 없습니다'):
                read_hwp(path)


class SummaryTests(unittest.TestCase):
    """키 읽기·요약 요청·오류 보존·작업 파일 호환을 검증한다."""
    def test_env_values_and_errors(self):
        """따옴표·주석·환경 우선순위를 읽고 비밀이 오류에 노출되지 않게 한다."""
        with tempfile.TemporaryDirectory() as directory, patch.dict('os.environ', {}, clear=True):
            path = Path(directory) / '.env'
            path.write_text('export OPENAI_API_KEY="test-only" # comment\nOPENAI_MODEL=model-name\n', encoding='utf-8')
            self.assertEqual(openai_config(path), ('test-only', 'model-name'))
            with patch.dict('os.environ', {'OPENAI_MODEL': 'override'}):
                self.assertEqual(openai_config(path)[1], 'override')
            for content in ('', 'OPENAI_API_KEY="private-value', 'OPENAI_API_KEY=a b\nOPENAI_MODEL=m'):
                path.write_text(content)
                with self.assertRaises(ValueError) as error:
                    openai_config(path)
                self.assertNotIn('private-value', str(error.exception))

    def test_request_and_output(self):
        """전문·지시 분리, 출력 한도·저장 비활성화와 유효 응답을 검증한다."""
        with patch('wordcard.summarizer.build_opener') as opener:
            opener.return_value.open.return_value = response()
            self.assertEqual(summarize('설교 전문', 'test-only', 'test-model'), SUMMARY)
            request = opener.return_value.open.call_args.args[0]
            payload = json.loads(request.data)
            self.assertEqual(payload['input'], '설교 전문')
            self.assertFalse(payload['store'])
            self.assertEqual(payload['max_output_tokens'], 4000)
            self.assertNotIn('test-only', request.full_url)
            opener.return_value.open.assert_called_once()

    def test_failures_no_retry(self):
        """오류 응답·거절·타임아웃을 숨기고 유료 요청을 반복하지 않는다."""
        for failure in (URLError('private-value'), HTTPError('url', 401, 'private-value', {}, None), HTTPError('url', 429, 'private-value', {}, None)):
            with patch('wordcard.summarizer.build_opener') as opener:
                opener.return_value.open.side_effect = failure
                with self.assertRaises(ValueError) as error:
                    summarize('전문', 'test-only', 'test-model')
                self.assertNotIn('private-value', str(error.exception))
                opener.return_value.open.assert_called_once()
        for output in (response(''), response('one paragraph'), response(status='incomplete'), BytesIO(b'{bad'), BytesIO(b'{"status":"completed","output":[{"type":"message","status":"completed","content":[{"type":"refusal"}]}]}')):
            with patch('wordcard.summarizer.build_opener') as opener:
                opener.return_value.open.return_value = output
                with self.assertRaises(ValueError):
                    summarize('전문', 'test-only', 'test-model')
                opener.return_value.open.assert_called_once()

    def test_cancel_and_length_before_network(self):
        """빈 글·초과 전문·사전 취소에는 요청하지 않고 늦은 응답도 폐기한다."""
        cancel = Event()
        with patch('wordcard.summarizer.build_opener') as opener:
            for text in ('', '가' * (MAX_INPUT + 1)):
                with self.assertRaises(ValueError):
                    summarize(text, 'test-only', 'test-model')
            cancel.set()
            with self.assertRaisesRegex(ValueError, '취소'):
                summarize('전문', 'test-only', 'test-model', cancel)
            opener.assert_not_called()
            cancel.clear()
            def late_response(*args, **kwargs):
                """요청이 전송된 뒤 취소된 상황을 재현한다."""
                cancel.set()
                return response()
            opener.return_value.open.side_effect = late_response
            with self.assertRaisesRegex(ValueError, '취소'):
                summarize('전문', 'test-only', 'test-model', cancel)

    def test_project_compatibility(self):
        """전문을 포함한 작업과 신규 필드가 없는 이전 작업을 모두 읽는다."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '작업.wordcard'
            project = Project(source=SUMMARY, sermon_filename='설교.hwp', sermon_text='전문', summary_model='test-model')
            save_project(path, project)
            self.assertEqual(load_project(path), project)
            data = json.loads(path.read_text())
            for key in ('sermon_filename', 'sermon_text', 'summary_model'):
                del data[key]
            path.write_text(json.dumps(data))
            self.assertEqual(load_project(path).sermon_text, '')
            data['sermon_text'] = 42
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                load_project(path)
