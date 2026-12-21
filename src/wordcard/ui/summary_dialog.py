"""HWP 전문 확인과 비용 안내 후 요약을 실행하는 화면."""
from pathlib import Path
from threading import Event
from PySide6.QtWidgets import QDialog, QFileDialog, QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout
from ..hwp_reader import read_hwp
from ..summarizer import MAX_INPUT, openai_config, summarize
from .common import Worker, ask, button, error


class SummaryDialog(QDialog):
    """부모 작업을 변경하지 않고 전문 추출과 요약 결과를 준비한다."""
    def __init__(self, parent):
        """저장된 전문을 복원하고 파일 선택·요약·취소 버튼을 만든다."""
        super().__init__(parent)
        self.setWindowTitle("설교문 불러오기·요약")
        self.resize(760, 650)
        self.worker = None
        self.cancel = Event()
        self.summary = None
        self.model = ''
        self.filename = parent.project.sermon_filename
        layout = QVBoxLayout(self)
        self.file_label = QLabel(self.filename or "HWP 파일을 선택하거나 설교문 전문을 붙여넣어 주세요.")
        self.file_label.setWordWrap(True)
        layout.addWidget(self.file_label)
        self.choose = button("HWP 불러오기", self.choose_file, layout)
        layout.addWidget(QLabel("추출 전문 — 누락·순서를 확인하고 필요하면 수정하세요."))
        self.sermon = QPlainTextEdit(parent.project.sermon_text)
        self.sermon.setAccessibleName("요약할 설교문 전문")
        layout.addWidget(self.sermon, 1)
        notice = QLabel("요약 시 아래 전문이 OpenAI로 전송되며 API 비용이 발생합니다.\n전문은 로컬 작업·복구 파일에도 저장됩니다. 카드의 의미와 성경 인용은 직접 검토해 주세요.")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        row = QHBoxLayout()
        self.close_button = button("닫기", self.reject, row)
        self.submit = button("설교 요약하기", self.start_summary, row)
        layout.addLayout(row)
        self.sermon.textChanged.connect(self.update_count)
        self.update_count()

    def update_count(self):
        """요약 입력 길이와 실행 가능 여부를 표시한다."""
        length = len(self.sermon.toPlainText())
        self.status.setText(f"{length:,} / {MAX_INPUT:,}자 · 긴 글은 분량을 줄여 주세요.")
        self.submit.setEnabled(bool(self.sermon.toPlainText().strip()) and length <= MAX_INPUT)

    def run_task(self, task, callback):
        """기존 작업자를 재사용하고 실행 동안 중복 요청과 입력 변경을 막는다."""
        self.cancel.clear()
        self.worker = Worker(task, self)
        self.worker.succeeded.connect(callback)
        self.worker.failed.connect(self.status.setText)
        self.worker.finished.connect(self.finished_task)
        self.choose.setEnabled(False)
        self.submit.setEnabled(False)
        self.sermon.setReadOnly(True)
        self.close_button.setText("취소")
        self.worker.start()

    def choose_file(self):
        """선택 파일을 백그라운드에서 읽으며 실패하면 이전 전문을 유지한다."""
        if self.worker and self.worker.isRunning():
            return
        filename = QFileDialog.getOpenFileName(self, "설교문 HWP 선택", "", "한글 문서 (*.hwp)")[0]
        if not filename:
            return
        self.pending_filename = Path(filename).name
        self.status.setText("설교문을 읽고 있습니다…")
        self.run_task(lambda progress: read_hwp(Path(filename), self.cancel), self.loaded)

    def loaded(self, text):
        """취소되지 않은 전문만 화면에 반영한다."""
        if self.cancel.is_set():
            return
        self.filename = self.pending_filename
        self.file_label.setText(self.filename)
        self.sermon.setPlainText(text)
        self.submit.setEnabled(False)
        self.status.setText("전문을 읽었습니다. 표·글상자의 순서와 누락을 확인한 뒤 요약해 주세요.")

    def start_summary(self):
        """설정과 입력을 확인하고 비용·전송 동의 후 한 번만 요약한다."""
        if self.worker and self.worker.isRunning():
            return
        text = self.sermon.toPlainText()
        if not text.strip() or len(text) > MAX_INPUT:
            self.update_count()
            return
        try:
            key, model = openai_config()
        except ValueError as exc:
            error(self, exc)
            return
        if not ask(self, f"전문 {len(text):,}자를 OpenAI에 전송합니다. API 비용이 발생합니다.\n기존 카드가 있으면 요약 성공 후 교체됩니다. 진행할까요?"):
            return
        self.model = model
        self.status.setText("설교를 요약하고 있습니다… (응답 대기 최대 60초)")
        self.run_task(lambda progress: summarize(text, key, model, self.cancel), self.summarized)

    def summarized(self, text):
        """취소되지 않은 요약을 보관하고 스레드 종료 후 적용하도록 준비한다."""
        if not self.cancel.is_set():
            self.summary = text

    def finished_task(self):
        """작업 종료 후 입력을 복원하거나 완료·취소된 대화상자를 닫는다."""
        self.worker.task = None  # 요청에만 필요한 키를 작업자 클로저에 남기지 않는다.
        if self.cancel.is_set():
            super().reject()
        elif self.summary is not None:
            super().accept()
        else:
            self.choose.setEnabled(True)
            self.sermon.setReadOnly(False)
            text = self.sermon.toPlainText()
            self.submit.setEnabled(bool(text.strip()) and len(text) <= MAX_INPUT)
            self.close_button.setText("닫기")

    def reject(self):
        """실행 중이면 결과를 폐기하고 스레드가 종료된 뒤 창을 닫는다."""
        self.cancel.set()
        self.summary = None
        if self.worker and self.worker.isRunning():
            self.status.setText("취소 요청 중입니다. 진행 중인 응답을 기다립니다. 이미 처리된 요약에는 비용이 발생할 수 있습니다.")
            return
        super().reject()

    def closeEvent(self, event):
        """실행 중 창이 파괴되지 않도록 취소 후 완료를 기다린다."""
        if self.worker and self.worker.isRunning():
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)
