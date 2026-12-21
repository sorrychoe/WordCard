"""PySide6가 설치된 빌드 환경에서 네이티브 화면 흐름을 확인합니다."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


@unittest.skipUnless(importlib.util.find_spec('PySide6'), 'PySide6가 설치되지 않았습니다')
class GuiTests(unittest.TestCase):
    """사용 가능한 Qt 환경에서 입력부터 편집·작업 저장까지의 흐름을 검증한다."""
    def test_create_edit_save_and_load(self):
        """네이티브 화면에서 생성·수정·저장·비율 변경을 실제로 수행한다."""
        from PySide6.QtWidgets import QApplication
        from wordcard.ui.main_window import MainWindow
        from wordcard.project import load_project
        application = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch('wordcard.settings.data_dir', return_value=base), patch('wordcard.ui.main_window.data_dir', return_value=base):
                window = MainWindow()
                window.show()
                application.processEvents()
                window.source.setPlainText('화면 검증 제목\n날짜와 설교자\n\n첫 번째 본문입니다.\n\n마무리 문장입니다.')
                window.generate()
                self.assertEqual(len(window.images), 3)
                original = window.images[0].tobytes()
                window.select(1)
                window.card_text.setPlainText('수정한 본문입니다.')
                self.assertTrue(window.flush_edit())
                self.assertEqual(window.project.cards[1].text, '수정한 본문입니다.')
                self.assertEqual(window.images[0].tobytes(), original)
                window.project_path = base / 'gui.wordcard'
                self.assertTrue(window.save())
                self.assertEqual(load_project(window.project_path).cards[1].text, '수정한 본문입니다.')
                window.ratio.setCurrentText('1:1')
                self.assertTrue(all(image.size == (1080, 1080) for image in window.images))
                window.dirty = False
                window.close()
                application.processEvents()

    def test_hwp_summary_and_png_flow(self):
        """HWP 선택부터 모의 요약·카드 생성·오프라인 PNG 저장까지 연결을 검증한다."""
        import time
        from PIL import Image
        from PySide6.QtWidgets import QApplication
        from wordcard.ui.main_window import MainWindow
        from wordcard.ui.summary_dialog import SummaryDialog
        from wordcard.project import load_project
        from test_sermon import compound_hwp, record, response, SUMMARY
        application = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            hwp = base / '설교.hwp'
            compound_hwp(hwp, record('감사하는 삶') + record('자체 작성한 설교 전문입니다.'))
            with patch('wordcard.settings.data_dir', return_value=base), patch('wordcard.ui.main_window.data_dir', return_value=base):
                window = MainWindow()
                application.processEvents()
                dialog = SummaryDialog(window)
                def finish():
                    """실제 작업자 신호를 처리하며 정해진 시간 안에 종료됐는지 확인한다."""
                    deadline = time.monotonic() + 5
                    while dialog.worker.isRunning() and time.monotonic() < deadline:
                        application.processEvents()
                        time.sleep(.001)
                    dialog.worker.wait(1000)
                    application.processEvents()
                    self.assertFalse(dialog.worker.isRunning())
                with patch('wordcard.ui.summary_dialog.QFileDialog.getOpenFileName', return_value=(str(hwp), '')):
                    dialog.choose_file()
                    finish()
                self.assertIn('자체 작성한 설교 전문', dialog.sermon.toPlainText())
                self.assertEqual(dialog.filename, '설교.hwp')
                with patch('wordcard.ui.summary_dialog.openai_config', return_value=('test-only', 'test-model')), patch('wordcard.ui.summary_dialog.ask', return_value=True), patch('wordcard.summarizer.build_opener') as opener:
                    opener.return_value.open.return_value = response()
                    dialog.start_summary()
                    self.assertFalse(dialog.submit.isEnabled())
                    finish()
                self.assertEqual(dialog.summary, SUMMARY)
                self.assertEqual(dialog.result(), 1)
                window.apply_summary(dialog.summary, dialog.sermon.toPlainText(), dialog.filename, dialog.model)
                self.assertEqual(len(window.images), 3)
                self.assertEqual(window.source.toPlainText(), SUMMARY)
                self.assertFalse(window.settings.ig_id)
                with patch('wordcard.ui.main_window.QFileDialog.getExistingDirectory', return_value=str(base)), patch('wordcard.ui.main_window.QMessageBox'):
                    window.export()
                pngs = sorted(base.glob('*/*.png'))
                self.assertEqual(len(pngs), 3)
                with Image.open(pngs[0]) as saved:
                    self.assertEqual(saved.tobytes(), window.images[0].tobytes())
                window.project_path = base / 'summary.wordcard'
                self.assertTrue(window.save())
                self.assertEqual(load_project(window.project_path).summary_model, 'test-model')
                self.assertNotIn('test-only', window.project_path.read_text())
                old_project, old_images = window.project, window.images
                with self.assertRaises(ValueError):
                    window.apply_summary('가' * 10000, 'new', 'new.hwp', 'test-model')
                self.assertIs(window.project, old_project)
                self.assertIs(window.images, old_images)
                dialog.deleteLater()
                window.dirty = False
                window.close()
                application.processEvents()

    def test_summary_dialog_cancel_and_failure(self):
        """요약 실패와 취소 후 늦은 응답이 현재 작업을 덮어쓰지 않는지 검증한다."""
        from threading import Event
        from PySide6.QtWidgets import QApplication
        from wordcard.ui.main_window import MainWindow
        from wordcard.ui.summary_dialog import SummaryDialog
        application = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch('wordcard.settings.data_dir', return_value=base), patch('wordcard.ui.main_window.data_dir', return_value=base):
                window = MainWindow()
                application.processEvents()
                window.source.setPlainText('기존 제목\n\n기존 본문\n\n마무리')
                window.generate()
                old_project, old_images = window.project, window.images
                dialog = SummaryDialog(window)
                dialog.sermon.setPlainText('새 설교 전문')
                with patch('wordcard.ui.summary_dialog.openai_config', return_value=('test-only', 'test-model')), patch('wordcard.ui.summary_dialog.ask', return_value=True), patch('wordcard.ui.summary_dialog.summarize', side_effect=ValueError('요약 실패')):
                    dialog.start_summary()
                    dialog.worker.wait(3000)
                    application.processEvents()
                self.assertIsNone(dialog.summary)
                self.assertIn('요약 실패', dialog.status.text())
                self.assertTrue(dialog.submit.isEnabled())
                release = Event()
                def delayed(progress):
                    """취소 이후에도 성공 값을 보내는 작업자를 재현한다."""
                    release.wait(3)
                    return '새 제목\n\n새 본문\n\n새 마무리'
                dialog.run_task(delayed, dialog.summarized)
                dialog.reject()
                release.set()
                dialog.worker.wait(3000)
                application.processEvents()
                self.assertTrue(dialog.cancel.is_set())
                self.assertIsNone(dialog.summary)
                self.assertEqual(dialog.result(), 0)
                self.assertIs(window.project, old_project)
                self.assertIs(window.images, old_images)
                dialog.run_task(delayed, dialog.summarized)
                dialog.worker.wait(3000)
                dialog.reject()  # 완료 신호가 UI에 도착하기 직전의 취소도 결과를 폐기한다.
                application.processEvents()
                self.assertIsNone(dialog.summary)
                self.assertEqual(dialog.result(), 0)
                dialog.deleteLater()
                window.dirty = False
                window.close()
                application.processEvents()


if __name__ == '__main__':
    unittest.main()
