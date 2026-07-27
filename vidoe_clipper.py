import sys
import os, re
import time
import hashlib
import cv2
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QPushButton, QLabel, QLineEdit, QRadioButton, QButtonGroup, QFileDialog,
    QProgressBar, QMessageBox, QFrame, QDialog, QTableWidget,
    QTableWidgetItem, QHeaderView, QSlider, QProgressDialog
)
from PySide6.QtCore import Qt, QThread, Signal, QProcess, QFileInfo, QFile, QMutex, QMutexLocker
from PySide6.QtCore import Slot, QWaitCondition, QTimer

from PySide6.QtGui import QIcon, QColor, QPalette, QPainter, QPixmap, QImage, QCloseEvent, QFont
from logger import setup_logger


# ----------------------------
# Video Processing Thread
# ----------------------------

class VideoProcessor(QThread):
    progress_updated = Signal(int)
    finished = Signal(str)
    error_occurred = Signal(str)

    def __init__(self, mode, input_path, output_path, chunk_duration=None, bitrate=None, target_size=None, clips=None):
        super().__init__()
        self.mode = mode
        self.video_path = input_path
        self.output_directory = output_path
        self.chunk_duration = chunk_duration if chunk_duration else "FULL"
        self.bitrate = bitrate
        # target_size is kept as the value the user asked for; the 5% margin is
        # applied only where we decide whether we need to re-encode, so the
        # bitrate math below reads clearly instead of round-tripping *0.95//0.95.
        self.target_size = target_size if target_size else 0
        self.start_time, self.end_time, self.base_name = clips if clips else (None, None, None)
        self.output = ""
        self.duration = None
        self.qprocess = QProcess(self)
        self.qprocess.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.qprocess.readyReadStandardOutput.connect(self.handle_stdout)
        self.qprocess.finished.connect(self.log_data)
        self.logger = setup_logger()
        self.chunks = 0

    def get_vid_details(self, path):
        try:
            # --- 1. Prepare ffprobe command ---
            cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                   "-of", "default=noprint_wrappers=1:nokey=1", path]

            self.output = ""
            self.qprocess.setProgram("ffprobe")
            self.qprocess.setArguments(cmd[1:])  # skip the program name itself
            self.qprocess.start()
            self.qprocess.waitForFinished(-1)
            if self.qprocess.exitCode() != 0:
                self.logger.warning(f"getting {path} details failed with exit code: {self.qprocess.exitCode()}")
                self.logger.warning(self.output)

            # --- 2. Get file size  ---
            size_mb = self.get_file_size(path)

            # --- 3. Read and parse the output ---
            lines = self.output.strip().splitlines()
            duration = lines[0] if lines else "0"

            # --- 4. Return ---
            return float(duration), size_mb

        except Exception as e:
            self.logger.warning(f"get_vid_details failed for {path}: {e}")
            return 0.0, 0.0

    def get_file_size(self, path):
        """Returns file size in MB, or 0 if the file doesn't exist / can't be read."""
        try:
            file_info = QFileInfo(path)
            if file_info.exists():
                return file_info.size() / (1024 * 1024)
        except Exception as e:
            self.logger.warning(f"get_file_size failed for {path}: {e}")
        return 0.0

    def run_qprocess_safely(self, program, cmd, chunk):
        """
        Runs an ffmpeg command synchronously and safely.

        IMPORTANT: we must keep draining stdout/stderr (merged) while the
        process runs. ffmpeg writes a continuous stream of progress info;
        if nobody reads that pipe and the OS pipe buffer fills up, ffmpeg
        blocks on write() and waitForFinished(-1) will hang forever. So we
        create a fresh QProcess *and* re-wire its signals every time.
        """
        proc = QProcess()
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.output = ""

        # Local buffer + handler so this call's output doesn't get lost or
        # mixed with a previous call's connections.
        def _drain():
            data = proc.readAllStandardOutput()
            self.output += data.data().decode(errors="replace")

        proc.readyReadStandardOutput.connect(_drain)

        proc.setProgram(program)
        cmd = [os.path.abspath(arg) if os.path.exists(arg) else arg for arg in cmd]
        proc.setArguments(cmd[1:])
        proc.start()
        proc.waitForFinished(-1)

        # Drain anything left in the buffer after the process exits.
        _drain()

        if proc.exitCode() != 0:
            self.logger.warning(f"Chunk {chunk} failed with exit code {proc.exitCode()}")
            self.logger.warning(self.output)

        proc.close()
        del proc

        os.sync() if os.name != 'nt' else None

    def extract_duration(self, text):
        match = re.search(r'Duration:\s*(\d+:\d+:\d+\.\d+)', text)
        if match:
            return match.group(1)
        return None

    def handle_stdout(self):
        data = self.qprocess.readAllStandardOutput()
        text = data.data().decode(errors="replace")
        self.output += text

    def log_data(self):
        self.logger.info("QProcess finished, exit code: %s", self.qprocess.exitCode())
        self.logger.info("FFmpeg output:\n%s", self.output)

    def core(self, input, start, chunk_duration, out_name, bitrate=None):

        if not bitrate:  # copy
            cmd = ["ffmpeg", "-v", "error", "-ss", str(start), "-i", input,
                   "-t", str(chunk_duration), "-c", "copy", "-reset_timestamps", "1",
                   '-movflags', '+faststart', out_name]
        else:  # reformat
            cmd = ['ffmpeg', "-ss", str(start), '-i', input, "-t", str(chunk_duration),
                   '-c:v', 'libx264', '-preset', 'slow', '-b:v', f"{bitrate}k",
                   '-c:a', 'aac', '-b:a', '128k', "-reset_timestamps", "1",
                   '-movflags', '+faststart', out_name]
        return cmd

    def run(self):
        try:
            vid_name = os.path.basename(self.video_path)
            video_duration, _ = self.get_vid_details(self.video_path)

            # Make sure video_duration is not a string before any math
            if self.chunk_duration == "FULL":
                self.chunk_duration = video_duration

            # If a specific clip range was requested, it overrides the chunk
            # duration entirely. This MUST happen before we compute
            # self.chunks, otherwise progress percentages are wrong.
            if self.start_time is not None and self.end_time is not None and self.base_name is not None:
                self.chunk_duration = self.end_time - self.start_time
                video_duration = self.chunk_duration
                vid_name = self.base_name

            if not self.chunk_duration or self.chunk_duration <= 0:
                self.chunk_duration = video_duration if video_duration > 0 else 1

            self.chunks = video_duration / self.chunk_duration if video_duration > self.chunk_duration else 1
            self.chunks = self.chunks if self.chunks - int(self.chunks) == 0 else int(self.chunks) + 1
            self.chunks = max(self.chunks, 1)

            if self.mode == 1:  # Copy Mode
                self.process_copy(video_duration, vid_name)
            elif self.mode == 2:  # Reformat Mode
                self.process_reformat(video_duration, vid_name)
            elif self.mode == 3:  # Smart Mode
                self.process_smart(video_duration, vid_name)

            output_file = os.path.join(self.output_directory, vid_name)
            self.finished.emit(output_file)

        except Exception as e:
            self.error_occurred.emit(str(e))

    def process_copy(self, duration, vid_name):
        for i, start in enumerate(range(0, int(duration), int(self.chunk_duration))):
            if self.start_time:
                start = self.start_time
            out_name = os.path.join(self.output_directory, f"chunk_{i:03d}_{vid_name}_copied.mp4")
            cmd = self.core(self.video_path, start, self.chunk_duration, out_name)
            self.run_qprocess_safely("ffmpeg", cmd, out_name)
            self.progress_updated.emit(int((i + 1) / self.chunks * 100))

    def process_reformat(self, duration, vid_name):
        for i, start in enumerate(range(0, int(duration), int(self.chunk_duration))):
            if self.start_time:
                start = self.start_time
            out_name = os.path.join(self.output_directory, f"chunk_{i:03d}_{vid_name}_reformatted.mp4")
            cmd = self.core(self.video_path, start, self.chunk_duration, out_name, self.bitrate)
            self.run_qprocess_safely("ffmpeg", cmd, out_name)
            self.progress_updated.emit(int((i + 1) / self.chunks * 100))

    def process_smart(self, duration, vid_name):
        for i, start in enumerate(range(0, int(duration), int(self.chunk_duration))):
            # First try copy mode
            if self.start_time:
                start = self.start_time
            out_name = os.path.join(self.output_directory, f"chunk_{i:03d}_{vid_name}_copied.mp4")
            cmd = self.core(self.video_path, start, self.chunk_duration, out_name)
            self.run_qprocess_safely("ffmpeg", cmd, out_name)
            self.progress_updated.emit(int((((i + 1) / 2) / self.chunks) * 100))

            # get_file_size now always returns a number (0 on failure), so this
            # comparison can never throw a TypeError against None.
            size = self.get_file_size(out_name)
            if size > self.target_size:
                # Calculate required bitrate, applying a 5% safety margin so
                # the encoded file lands comfortably under the target size.
                safe_target = self.target_size * 0.95
                self.bitrate = max(round((8192 * safe_target) / self.chunk_duration) - 128, 64)
                # Re-encode with calculated bitrate
                new_out_name = os.path.join(self.output_directory, f"chunk_{i:03d}_{vid_name}_reformatted.mp4")

                cmd = self.core(self.video_path, start, self.chunk_duration, new_out_name, self.bitrate)
                self.run_qprocess_safely("ffmpeg", cmd, new_out_name)
                # Remove original copied file
                QFile.remove(out_name)

            self.progress_updated.emit(int((i + 1) / self.chunks * 100))


# ----------------------------
# PROPER Folder Listener
# ----------------------------

class FolderListener(QThread):
    new_video_detected = Signal(str)
    status_update = Signal(str)

    # Add temporary file patterns to ignore
    TEMP_EXTENSIONS = ['.part', '.crdownload', '.tmp', '.download', '.!ut']

    def __init__(self, folder_path, output_path):
        super().__init__()
        self.folder_path = folder_path
        self.output_path = output_path
        self.running = True
        self.processed_vids = {}
        self.last_scan = 0
        self._interrupted = False

    def is_file_loading(self, filename):
        """Check if file is a temporary download"""
        return any(filename.endswith(ext) for ext in self.TEMP_EXTENSIONS)

    def _sleep_interruptible(self, seconds):
        """Sleep in small increments so stop() can interrupt us promptly
        instead of blocking for the full duration."""
        end = time.time() + seconds
        while time.time() < end:
            if self._interrupted:
                return False
            time.sleep(min(0.25, max(0, end - time.time())))
        return True

    def is_file_complete(self, file_path):
        """Check if file is completely downloaded"""
        try:
            if not self._sleep_interruptible(5):
                return False
            stats = os.stat(file_path)
            initial_size = stats.st_size
            mtime = stats.st_mtime
            if not self._sleep_interruptible(2):
                return False
            stats1 = os.stat(file_path)
            return stats1.st_size == initial_size and stats1.st_mtime == mtime
        except FileNotFoundError:
            return False
        except OSError:
            return False

    def get_file_hash(self, file_path):
        """Get file hash to detect changes"""
        try:
            if not os.path.exists(file_path):
                return None
            with open(file_path, 'rb') as f:
                return hashlib.md5(f.read()).hexdigest()
        except Exception:
            return None

    def run(self):
        self.status_update.emit(f"🚀 Monitoring started: {self.folder_path}")
        self.last_scan = time.time()

        while self.running and not self._interrupted:
            try:
                current_files = {}
                for file in os.listdir(self.folder_path):
                    if self._interrupted:
                        break
                    # Skip non-video files
                    if not file.lower().endswith(('.mp4', '.mov', '.avi', '.mkv')):
                        continue
                    file_path = os.path.join(self.folder_path, file)

                    if self.is_file_loading(file):
                        continue

                    # Cheap check first: if we've already processed this file
                    # and its stat hasn't changed, skip the expensive 7-second
                    # completeness check entirely. Without this, every scan
                    # re-checks every already-processed file and the scan
                    # loop gets slower the longer monitoring runs.
                    try:
                        stats = os.stat(file_path)
                    except OSError:
                        continue
                    quick_key = [stats.st_mtime, stats.st_size]

                    if file_path in self.processed_vids and self.processed_vids[file_path] == quick_key:
                        current_files[file_path] = quick_key
                        continue

                    if not self.is_file_complete(file_path):
                        continue

                    # Re-stat after the completeness check in case it changed
                    stats = os.stat(file_path)
                    current_files[file_path] = [stats.st_mtime, stats.st_size]

                if self._interrupted:
                    break

                # Check for new or modified files
                for file_path, lst in current_files.items():
                    if file_path not in self.processed_vids:
                        self.status_update.emit(f"🔍 New video detected: {os.path.basename(file_path)}"[:100])
                        self.new_video_detected.emit(file_path)
                        self.processed_vids[file_path] = lst
                    elif self.processed_vids[file_path] != lst:
                        self.status_update.emit(f"🔄 Video modified: {os.path.basename(file_path)}"[:100])
                        self.processed_vids[file_path] = lst
                        self.new_video_detected.emit(file_path)

                # Remove files that no longer exist
                for file_path in list(self.processed_vids.keys()):
                    if not os.path.exists(file_path):
                        self.status_update.emit(f"🗑️ Video removed: {os.path.basename(file_path)}"[:100])
                        del self.processed_vids[file_path]

                self.last_scan = time.time()

            except Exception as e:
                self.status_update.emit(f"⚠️ Monitoring error: {str(e)}"[:150])

            # Wait before next scan (interruptible)
            self._sleep_interruptible(1)

    def stop(self):
        self.running = False
        self._interrupted = True
        self.quit()
        self.status_update.emit("🛑 Monitoring stopped")


# ----------------------------
# Frame Editor Dialog
# ----------------------------

class FrameLoader(QThread):
    """Worker thread for loading and caching video frames without blocking UI"""
    frame_loaded = Signal(int, QImage, bool)

    def __init__(self, video_path=None, cache_size=15):
        super().__init__()
        self.video_path = video_path
        self.cache_size = cache_size
        self.cache = {}
        self.cache_order = []
        self.mutex = QMutex()
        self.current_request = None
        self.request_condition = QWaitCondition()
        self.running = True
        self.cap = None
        self.total_frames = 0

    def set_video(self, video_path):
        self.video_path = video_path
        if self.cap:
            self.cap.release()
        self.cap = cv2.VideoCapture(video_path)
        if self.cap.isOpened():
            self.total_frames = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT))
            self.cache.clear()
            self.cache_order.clear()
            return True
        return False

    def run(self):
        while self.running:
            self.mutex.lock()
            if self.current_request is None:
                self.request_condition.wait(self.mutex)

            frame_index = self.current_request
            self.current_request = None
            self.mutex.unlock()

            if frame_index is None:
                continue

            if self.cap is None or not self.cap.isOpened():
                self.frame_loaded.emit(frame_index, QImage(), False)
                continue

            # Check cache
            cached_frame = self.get_from_cache(frame_index)
            if cached_frame is not None:
                self.frame_loaded.emit(frame_index, cached_frame, True)
                continue

            # Load from video
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
            ret, frame_img = self.cap.read()

            if ret:
                frame_rgb = cv2.cvtColor(frame_img, cv2.COLOR_BGR2RGB)
                h, w, ch = frame_rgb.shape
                bytes_per_line = ch * w

                # Copy data before creating QImage
                frame_rgb_copy = frame_rgb.copy()
                q_img = QImage(frame_rgb_copy.data, w, h, bytes_per_line,
                                QImage.Format.Format_RGB888).copy()

                self.add_to_cache(frame_index, q_img)
                self.frame_loaded.emit(frame_index, q_img, True)
            else:
                self.frame_loaded.emit(frame_index, QImage(), False)

    def get_from_cache(self, frame_index):
        if frame_index in self.cache:
            if frame_index in self.cache_order:
                self.cache_order.remove(frame_index)
            self.cache_order.append(frame_index)
            return self.cache[frame_index]
        return None

    def add_to_cache(self, frame_index, q_img):
        if len(self.cache) >= self.cache_size:
            lru = self.cache_order.pop(0)
            del self.cache[lru]

        self.cache[frame_index] = q_img
        self.cache_order.append(frame_index)

    @Slot(int)
    def request_frame(self, frame_index):
        self.mutex.lock()
        self.current_request = frame_index
        self.request_condition.wakeAll()
        self.mutex.unlock()

    def stop(self):
        self.running = False
        self.request_condition.wakeAll()
        self.wait()
        if self.cap:
            self.cap.release()


class FrameEditorDialog(QDialog):
    """
    Lets the user scrub through a video, mark start/end points, and build up
    a list of named "chunks" (clips). Each chunk can be renamed and its
    start/end can be reloaded and adjusted at any time before processing.
    "Process All Chunks" then runs them all, in order, into a single output
    subfolder via VideoProcessor (using the `clips` param:
    (start_time_seconds, end_time_seconds, name)).
    """
    def __init__(self, video_path, output_dir, mode, target_size, bitrate, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Frame Editor")
        self.setMinimumSize(860, 640)
        self.video_path = video_path
        self.output_dir = output_dir
        self.mode = mode
        self.target_size = target_size
        self.bitrate = bitrate

        # Pending start/end selection (in frames) not yet added/saved to a chunk
        self.pending_start_frame = None
        self.pending_end_frame = None
        # Row index currently being edited (None == "adding a new chunk")
        self.editing_row = None

        # The list of chunks: [{'name': str, 'start_frame': int, 'end_frame': int}, ...]
        self.chunks = []

        self.processor = None
        self.processing_all = False
        self._chunk_queue = []
        self._chunk_total = 0
        self._chunk_index = 0
        self._chunk_output_dir = None

        # Replace your cap initialization with FrameLoader
        self.frame_loader = FrameLoader(video_path, cache_size=10)
        if not self.frame_loader.set_video(video_path):
            raise ValueError(f"Could not open video: {video_path}")

        # Get properties from loader
        self.total_frames = max(self.frame_loader.total_frames, 1)

        # Get FPS separately (need temporary cap)
        temp_cap = cv2.VideoCapture(video_path)
        self.fps = temp_cap.get(cv2.CAP_PROP_FPS)
        temp_cap.release()

        if self.fps < 1:
            self.fps = 1.0
        self.duration = self.total_frames / self.fps if self.fps > 0 else 0

        # Keep your slider_max calculation
        MAX_STEPS = 1000
        self.slider_max = min(self.total_frames - 1, MAX_STEPS)
        self.slider_max = max(self.slider_max, 1)

        self.pending_frame = None
        self.debounce_timer = QTimer()
        self.debounce_timer.setSingleShot(True)

        try:
            self.setup_ui()
            self.apply_styles()

            self.debounce_timer.timeout.connect(self.debounced_frame_request)

            # Start frame loader AFTER UI setup
            self.frame_loader.frame_loaded.connect(self.on_frame_loaded)
            self.frame_loader.start()

            # Load initial frame
            self.request_frame(0)

        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to initialize dialog:\n{str(e)}")
            self.reject()

    # ---------- UI ----------

    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(10)

        # Video preview
        self.preview_label = QLabel()
        self.preview_label.setObjectName("preview")
        self.preview_label.setMinimumSize(640, 300)
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.preview_label)

        # Position / time label
        self.position_label = QLabel("Frame: 0/0 | Time: 0.00s/0.00s")
        self.position_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.position_label)

        # Timeline slider
        self.timeline_slider = QSlider(Qt.Orientation.Horizontal)
        self.timeline_slider.setMinimum(0)
        self.timeline_slider.setMaximum(self.slider_max)
        self.timeline_slider.setValue(0)
        self.timeline_slider.valueChanged.connect(self.on_slider_changed)
        layout.addWidget(self.timeline_slider)

        # Set start / end controls
        mark_layout = QHBoxLayout()
        self.set_start_btn = QPushButton("⏮ Set Start")
        self.set_end_btn = QPushButton("⏭ Set End")
        self.pending_range_label = QLabel("Pending — Start: -- | End: --")

        self.set_start_btn.clicked.connect(self.set_clip_start)
        self.set_end_btn.clicked.connect(self.set_clip_end)

        mark_layout.addWidget(self.set_start_btn)
        mark_layout.addWidget(self.set_end_btn)
        mark_layout.addWidget(self.pending_range_label)
        layout.addLayout(mark_layout)

        # Chunk list management controls
        chunk_actions_layout = QHBoxLayout()
        self.add_chunk_btn = QPushButton("➕ Add Chunk")
        self.load_chunk_btn = QPushButton("📥 Load Selected")
        self.update_chunk_btn = QPushButton("🔄 Update Selected")
        self.remove_chunk_btn = QPushButton("🗑 Remove Selected")

        self.add_chunk_btn.clicked.connect(self.add_chunk)
        self.load_chunk_btn.clicked.connect(self.load_selected_chunk)
        self.update_chunk_btn.clicked.connect(self.update_selected_chunk)
        self.remove_chunk_btn.clicked.connect(self.remove_selected_chunk)

        chunk_actions_layout.addWidget(self.add_chunk_btn)
        chunk_actions_layout.addWidget(self.load_chunk_btn)
        chunk_actions_layout.addWidget(self.update_chunk_btn)
        chunk_actions_layout.addWidget(self.remove_chunk_btn)
        layout.addLayout(chunk_actions_layout)

        # Chunk list table: Name (editable by double-click), Start, End
        self.chunk_table = QTableWidget(0, 3)
        self.chunk_table.setHorizontalHeaderLabels(["Name", "Start (s)", "End (s)"])
        self.chunk_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.chunk_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.chunk_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.chunk_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.chunk_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.chunk_table.itemChanged.connect(self.on_table_item_changed)
        layout.addWidget(self.chunk_table)

        # Process all / Close
        action_layout = QHBoxLayout()
        self.process_all_btn = QPushButton("✨ Process All Chunks")
        self.close_btn = QPushButton("Close")
        self.process_all_btn.clicked.connect(self.process_all_chunks)
        self.close_btn.clicked.connect(self.close)
        action_layout.addWidget(self.process_all_btn)
        action_layout.addWidget(self.close_btn)
        layout.addLayout(action_layout)

        self.chunks_progress = QProgressBar()
        self.chunks_progress.setTextVisible(False)
        self.chunks_progress.setFixedHeight(10)
        layout.addWidget(self.chunks_progress)

        self.dialog_status = QLabel("Mark a start and end, then Add Chunk.")
        self.dialog_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.dialog_status)

    def apply_styles(self):
        self.setStyleSheet("""
            QDialog {
                background-color: #1E1E2E;
            }
            #preview {
                background-color: #000000;
                border: 1px solid #3A3A4A;
                border-radius: 4px;
            }
            QLabel {
                color: #CCCCCC;
            }
            QPushButton {
                background-color: #3A3A4A;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                padding: 6px 12px;
            }
            QPushButton:hover {
                background-color: #4A4A5A;
            }
            QSlider::groove:horizontal {
                background: #2A2A3A;
                height: 6px;
                border-radius: 3px;
            }
            QSlider::handle:horizontal {
                background: #8E2DE2;
                width: 14px;
                margin: -5px 0;
                border-radius: 7px;
            }
            QTableWidget {
                background-color: #2A2A3A;
                color: #FFFFFF;
                gridline-color: #3A3A4A;
                border: 1px solid #3A3A4A;
            }
            QHeaderView::section {
                background-color: #3A3A4A;
                color: #FFFFFF;
                padding: 4px;
                border: none;
            }
            QProgressBar {
                background: #2A2A3A;
                border-radius: 4px;
            }
            QProgressBar::chunk {
                background-color: #8E2DE2;
                border-radius: 4px;
            }
        """)

    # ---------- Frame navigation ----------

    def slider_to_frame(self, slider_pos):
        return int(round(slider_pos * (self.total_frames - 1) / self.slider_max))

    def frame_to_slider(self, frame_index):
        if self.total_frames <= 1:
            return 0
        return int(round(frame_index * self.slider_max / (self.total_frames - 1)))

    def update_position_label(self, frame_index=None):
        """Update position label with actual frame/time info"""
        if frame_index is None:
            slider_pos = self.timeline_slider.value()
            frame_index = self.slider_to_frame(slider_pos)

        time_sec = frame_index / self.fps
        self.position_label.setText(
            f"Frame: {frame_index}/{self.total_frames} | Time: {time_sec:.2f}s/{self.duration:.2f}s"
        )

    def on_slider_changed(self, value):
        """Handle slider movement with debouncing"""
        self.debounce_timer.start(30)
        self.update_position_label()

    def debounced_frame_request(self):
        """Request frame after slider settles (renamed target of debounce_timer)"""
        slider_pos = self.timeline_slider.value()
        actual_frame = self.slider_to_frame(slider_pos)
        self.request_frame(actual_frame)

    # Kept for backward compatibility with any external callers.
    def debounced_update(self):
        self.debounced_frame_request()

    def request_frame(self, frame_index):
        """Request frame from background thread"""
        if self.frame_loader and 0 <= frame_index < self.total_frames:
            self.pending_frame = frame_index
            self.frame_loader.request_frame(frame_index)

    @Slot(int, QImage, bool)
    def on_frame_loaded(self, frame_index, q_img, success):
        """Receive frame from background thread"""
        if frame_index == self.pending_frame:
            if success and q_img and not q_img.isNull():
                scaled_img = q_img.scaled(
                    self.preview_label.width(),
                    self.preview_label.height(),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation
                )
                self.preview_label.setPixmap(QPixmap.fromImage(scaled_img))
            else:
                pixmap = QPixmap(400, 250)
                pixmap.fill(QColor(50, 50, 50))
                painter = QPainter(pixmap)
                painter.setPen(QColor(255, 255, 255))
                font = QFont()
                font.setPointSize(16)
                painter.setFont(font)
                painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "Frame Read Error")
                painter.end()
                self.preview_label.setPixmap(pixmap)

    # ---------- Start/End marking ----------

    def _current_frame(self):
        return self.slider_to_frame(self.timeline_slider.value())

    def set_clip_start(self):
        self.pending_start_frame = self._current_frame()
        self._refresh_pending_label()

    def set_clip_end(self):
        self.pending_end_frame = self._current_frame()
        self._refresh_pending_label()

    def _refresh_pending_label(self):
        start_txt = f"{self.pending_start_frame / self.fps:.2f}s" if self.pending_start_frame is not None else "--"
        end_txt = f"{self.pending_end_frame / self.fps:.2f}s" if self.pending_end_frame is not None else "--"
        mode_txt = " (editing)" if self.editing_row is not None else ""
        self.pending_range_label.setText(f"Pending{mode_txt} — Start: {start_txt} | End: {end_txt}")

    def _validate_pending_range(self):
        if self.pending_start_frame is None or self.pending_end_frame is None:
            QMessageBox.warning(self, "Error", "Please set both a start and end point first")
            return False
        if self.pending_end_frame <= self.pending_start_frame:
            QMessageBox.warning(self, "Error", "End point must be after the start point")
            return False
        return True

    def _reset_pending(self):
        self.pending_start_frame = None
        self.pending_end_frame = None
        self.editing_row = None
        self._refresh_pending_label()

    # ---------- Chunk list management ----------

    def add_chunk(self):
        if not self._validate_pending_range():
            return
        name = f"chunk_{len(self.chunks) + 1}"
        self.chunks.append({
            "name": name,
            "start_frame": self.pending_start_frame,
            "end_frame": self.pending_end_frame,
        })
        self._refresh_table()
        self._reset_pending()
        self.dialog_status.setText(f"Added '{name}'. Double-click its name to rename it.")

    def _refresh_table(self):
        self.chunk_table.blockSignals(True)
        self.chunk_table.setRowCount(len(self.chunks))
        for row, chunk in enumerate(self.chunks):
            name_item = QTableWidgetItem(chunk["name"])
            name_item.setFlags(name_item.flags() | Qt.ItemFlag.ItemIsEditable)

            start_item = QTableWidgetItem(f"{chunk['start_frame'] / self.fps:.2f}")
            start_item.setFlags(start_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            end_item = QTableWidgetItem(f"{chunk['end_frame'] / self.fps:.2f}")
            end_item.setFlags(end_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            self.chunk_table.setItem(row, 0, name_item)
            self.chunk_table.setItem(row, 1, start_item)
            self.chunk_table.setItem(row, 2, end_item)
        self.chunk_table.blockSignals(False)

    def on_table_item_changed(self, item):
        if item.column() == 0 and 0 <= item.row() < len(self.chunks):
            new_name = item.text().strip() or f"chunk_{item.row() + 1}"
            self.chunks[item.row()]["name"] = new_name

    def _selected_row(self):
        row = self.chunk_table.currentRow()
        if row < 0 or row >= len(self.chunks):
            QMessageBox.warning(self, "Error", "Please select a chunk in the list first")
            return None
        return row

    def load_selected_chunk(self):
        row = self._selected_row()
        if row is None:
            return
        chunk = self.chunks[row]
        self.editing_row = row
        self.pending_start_frame = chunk["start_frame"]
        self.pending_end_frame = chunk["end_frame"]
        self._refresh_pending_label()

        # Move the preview/slider to the chunk's start so the user can see
        # where it currently begins before adjusting.
        slider_pos = self.frame_to_slider(chunk["start_frame"])
        self.timeline_slider.setValue(slider_pos)
        self.update_position_label(chunk["start_frame"])
        self.request_frame(chunk["start_frame"])

        self.dialog_status.setText(
            f"Loaded '{chunk['name']}' for editing. Adjust with Set Start/Set End, then Update Selected."
        )

    def update_selected_chunk(self):
        if self.editing_row is None:
            QMessageBox.warning(self, "Error", "Load a chunk first (Load Selected), then adjust and update it")
            return
        if not self._validate_pending_range():
            return
        self.chunks[self.editing_row]["start_frame"] = self.pending_start_frame
        self.chunks[self.editing_row]["end_frame"] = self.pending_end_frame
        self._refresh_table()
        name = self.chunks[self.editing_row]["name"]
        self._reset_pending()
        self.dialog_status.setText(f"Updated '{name}'.")

    def remove_selected_chunk(self):
        row = self._selected_row()
        if row is None:
            return
        removed = self.chunks.pop(row)
        if self.editing_row == row:
            self._reset_pending()
        self._refresh_table()
        self.dialog_status.setText(f"Removed '{removed['name']}'.")

    # ---------- Process all chunks ----------

    def process_all_chunks(self):
        if self.processing_all:
            return
        if not self.chunks:
            QMessageBox.warning(self, "Error", "Add at least one chunk first")
            return

        base_name = os.path.splitext(os.path.basename(self.video_path))[0]
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        folder_name = re.sub(r'[<>:"/\\|?*]', '_', f"{base_name}_clips_{timestamp}")
        output_folder = os.path.join(self.output_dir, folder_name)
        os.makedirs(output_folder, exist_ok=True)

        self.processing_all = True
        self.process_all_btn.setEnabled(False)
        self.add_chunk_btn.setEnabled(False)
        self.load_chunk_btn.setEnabled(False)
        self.update_chunk_btn.setEnabled(False)
        self.remove_chunk_btn.setEnabled(False)
        self.chunks_progress.setValue(0)

        # Snapshot the list so in-flight edits can't affect a run in progress.
        self._chunk_queue = [dict(c) for c in self.chunks]
        self._chunk_total = len(self._chunk_queue)
        self._chunk_index = 0
        self._chunk_output_dir = output_folder

        self._process_next_chunk_in_queue()

    def _process_next_chunk_in_queue(self):
        if not self._chunk_queue:
            self.processing_all = False
            self.process_all_btn.setEnabled(True)
            self.add_chunk_btn.setEnabled(True)
            self.load_chunk_btn.setEnabled(True)
            self.update_chunk_btn.setEnabled(True)
            self.remove_chunk_btn.setEnabled(True)
            self.chunks_progress.setValue(100)
            self.dialog_status.setText(f"✅ All chunks saved to: {self._chunk_output_dir}")
            return

        chunk = self._chunk_queue.pop(0)
        self._chunk_index += 1
        start_time = chunk["start_frame"] / self.fps
        end_time = chunk["end_frame"] / self.fps
        safe_name = re.sub(r'[<>:"/\\|?*]', '_', chunk["name"]).strip() or f"clip_{self._chunk_index}"

        self.dialog_status.setText(f"⚙️ Processing {self._chunk_index}/{self._chunk_total}: {safe_name}")

        self.processor = VideoProcessor(
            self.mode,
            self.video_path,
            self._chunk_output_dir,
            None,
            self.bitrate,
            self.target_size,
            clips=(start_time, end_time, safe_name)
        )
        self.processor.finished.connect(self._on_chunk_finished)
        self.processor.error_occurred.connect(self._on_chunk_error)
        self.processor.start()

    def _on_chunk_finished(self, output_file):
        if self.processor:
            self.processor.deleteLater()
            self.processor = None
        pct = int((self._chunk_index / self._chunk_total) * 100) if self._chunk_total else 100
        self.chunks_progress.setValue(pct)
        self._process_next_chunk_in_queue()

    def _on_chunk_error(self, message):
        if self.processor:
            self.processor.deleteLater()
            self.processor = None
        self.dialog_status.setText(f"❌ Error on chunk {self._chunk_index}/{self._chunk_total}: {message}")
        QMessageBox.critical(self, "Error", f"Chunk {self._chunk_index} failed: {message}")
        # Keep going with the remaining chunks instead of aborting the whole batch.
        self._process_next_chunk_in_queue()

    def closeEvent(self, event):
        """Clean up frame loader"""
        if self.frame_loader:
            self.frame_loader.stop()
        super().closeEvent(event)


# ----------------------------
# Main Application Window
# ----------------------------

class VideoClipper(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("AutoClipper")
        self.setMinimumSize(600, 500)
        self.listener = None
        self.setup_ui()
        self.apply_styles()
        self.currently_processing = False
        self.monitoring_active = False
        self.video_queue = []
        self.bitrate = None
        self.target_size = None
        self.mode = None
        self.processor = None
        self.video_queue_mutex = QMutex()  # Thread safety: locks the queue so only
                                            # one thread touches it at a time

    def setup_ui(self):
        # Central widget with dark background
        central_widget = QWidget()
        central_widget.setObjectName("mainWidget")
        self.setCentralWidget(central_widget)

        layout = QVBoxLayout(central_widget)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(15)

        # Title
        title = QLabel("Ready to process...Beep Bop...")
        title.setObjectName("title")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)

        # Mode selection
        mode_layout = QHBoxLayout()
        self.mode_group = QButtonGroup()

        modes = [
            ("🚀 Copy", "Fast, no re-encoding", 1),
            ("🎨 Reformat", "Custom bitrate", 2),
            ("🤖 Smart", "Auto quality", 3)
        ]

        for text, tooltip, mode_id in modes:
            btn = QRadioButton(text)
            btn.setToolTip(tooltip)
            self.mode_group.addButton(btn, mode_id)
            mode_layout.addWidget(btn)

        layout.addLayout(mode_layout)
        self.mode_group.button(3).setChecked(True)  # Smart mode default

        # Input section
        input_layout = QHBoxLayout()
        self.input_field = QLineEdit()
        self.input_field.setPlaceholderText("Select video file...")
        self.browse_input = QPushButton("📁")
        self.browse_input.setFixedWidth(40)
        self.edit_frames = QPushButton("✂️ Edit Frames")

        input_layout.addWidget(QLabel("Input:"))
        input_layout.addWidget(self.input_field)
        input_layout.addWidget(self.browse_input)
        input_layout.addWidget(self.edit_frames)
        layout.addLayout(input_layout)

        # Output section
        output_layout = QHBoxLayout()
        self.output_field = QLineEdit()
        self.output_field.setPlaceholderText("Select output folder...")
        self.browse_output = QPushButton("📁")
        self.browse_output.setFixedWidth(40)

        output_layout.addWidget(QLabel("Output:"))
        output_layout.addWidget(self.output_field)
        output_layout.addWidget(self.browse_output)
        layout.addLayout(output_layout)

        # Parameters
        params_layout = QGridLayout()

        # Duration parameter (always visible)
        params_layout.addWidget(QLabel("Chunk Duration (sec): Set it to 0 to process the whole video"), 0, 0)
        self.duration_field = QLineEdit("60")
        self.duration_field.setMaximumWidth(80)
        params_layout.addWidget(self.duration_field, 0, 1)

        # Bitrate parameter (Reformat mode only)
        self.bitrate_layout = QHBoxLayout()
        self.bitrate_layout.addWidget(QLabel("Bitrate (kbps):"))
        self.bitrate_field = QLineEdit("800")
        self.bitrate_field.setMaximumWidth(80)
        self.bitrate_layout.addWidget(self.bitrate_field)
        params_layout.addLayout(self.bitrate_layout, 1, 0, 1, 2)
        self.bitrate_layout.itemAt(0).widget().hide()
        self.bitrate_layout.itemAt(1).widget().hide()

        # Target size parameter (Smart mode only)
        self.target_layout = QHBoxLayout()
        self.target_layout.addWidget(QLabel("Target Size (MB):"))
        self.target_field = QLineEdit("10")
        self.target_field.setMaximumWidth(80)
        self.target_layout.addWidget(self.target_field)
        params_layout.addLayout(self.target_layout, 2, 0, 1, 2)

        layout.addLayout(params_layout)

        # Monitoring section
        monitor_layout = QHBoxLayout()
        self.monitor_field = QLineEdit()
        self.monitor_field.setPlaceholderText("Folder to monitor...")
        self.browse_monitor = QPushButton("📁")
        self.browse_monitor.setFixedWidth(40)
        self.start_monitor = QPushButton("▶ Start Monitoring")
        self.stop_monitor = QPushButton("⏹ Stop Monitoring")
        self.stop_monitor.setEnabled(False)

        monitor_layout.addWidget(QLabel("Monitor:"))
        monitor_layout.addWidget(self.monitor_field)
        monitor_layout.addWidget(self.browse_monitor)
        monitor_layout.addWidget(self.start_monitor)
        monitor_layout.addWidget(self.stop_monitor)
        layout.addLayout(monitor_layout)

        # Progress bar
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(10)
        layout.addWidget(self.progress)

        # Status
        self.status = QLabel("Ready to process")
        self.status.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.status)

        # Process button
        self.process_btn = QPushButton("✨CHOP✨")
        self.process_btn.setMinimumHeight(40)
        layout.addWidget(self.process_btn)

        # Setup connections
        self.browse_input.clicked.connect(self.browse_video)
        self.browse_output.clicked.connect(self.browse_output_folder)
        self.browse_monitor.clicked.connect(self.browse_monitor_folder)
        self.edit_frames.clicked.connect(self.open_frame_editor)
        # NOTE: connect via lambda so the QPushButton's `checked: bool` argument
        # doesn't get passed through as `video_path` (that was a latent bug --
        # os.path.basename(False) would raise if this were ever called while
        # monitoring_active was True).
        self.process_btn.clicked.connect(lambda: self._process_video(None))
        self.start_monitor.clicked.connect(self.start_monitoring)
        self.stop_monitor.clicked.connect(self.stop_monitoring)
        self.mode_group.buttonClicked.connect(self.update_ui)

    def apply_styles(self):
        self.setStyleSheet("""
            #mainWidget {
                background-color: #1E1E2E;
            }
            #title {
                font-size: 18px;
                font-weight: bold;
                color: #8E2DE2;
                padding: 10px;
            }
            QLabel {
                color: #AAAAAA;
            }
            QLineEdit {
                background-color: #2A2A3A;
                color: #FFFFFF;
                border: 1px solid #3A3A4A;
                border-radius: 4px;
                padding: 5px;
            }
            QPushButton {
                background-color: #3A3A4A;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                padding: 5px 10px;
            }
            QPushButton:hover {
                background-color: #4A4A5A;
            }
            QRadioButton {
                color: #CCCCCC;
                spacing: 5px;
            }
            QProgressBar {
                background: #2A2A3A;
                border-radius: 4px;
            }
            QProgressBar::chunk {
                background-color: #8E2DE2;
                border-radius: 4px;
            }
            #processButton {
                background-color: #8E2DE2;
                color: white;
                font-weight: bold;
                font-size: 14px;
            }
            #processButton:hover {
                background-color: #9D3DD5;
            }
            QLineEdit[monitoringActive="true"] {
                background-color: #3A4A3A;
            }
        """)
        self.process_btn.setObjectName("processButton")

        # Set dark palette
        palette = self.palette()
        palette.setColor(QPalette.Window, QColor("#1E1E2E"))
        palette.setColor(QPalette.WindowText, Qt.white)
        palette.setColor(QPalette.Base, QColor("#2A2A3A"))
        palette.setColor(QPalette.Text, Qt.white)
        self.setPalette(palette)

    def update_ui(self):
        # Show/hide mode-specific parameters
        is_reformat = self.mode_group.checkedId() == 2
        is_smart = self.mode_group.checkedId() == 3

        # Bitrate field (Reformat mode)
        self.bitrate_layout.itemAt(0).widget().setVisible(is_reformat)
        self.bitrate_layout.itemAt(1).widget().setVisible(is_reformat)

        # Target size field (Smart mode)
        self.target_layout.itemAt(0).widget().setVisible(is_smart)
        self.target_layout.itemAt(1).widget().setVisible(is_smart)

    def browse_video(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select Video", "", "Videos (*.mp4 *.mov *.avi *.mkv)"
        )
        if path:
            self.input_field.setText(path)

    def browse_output_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Select Output Folder")
        if path:
            self.output_field.setText(path)

    def browse_monitor_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Select Folder to Monitor")
        if path:
            self.monitor_field.setText(path)

    def open_frame_editor(self):
        if not self.input_field.text():
            QMessageBox.warning(self, "Error", "Please select a video file first")
            return
        if not self.output_field.text():
            QMessageBox.warning(self, "Error", "Please select the output file")
            return

        self.mode = self.mode_group.checkedId()
        if self.mode == -1:
            QMessageBox.warning(self, "Error", "Please select a mode")
            return

        if self.mode == 2:  # Reformat
            try:
                self.bitrate = int(self.bitrate_field.text())
            except ValueError:
                self.bitrate = 800

        elif self.mode == 3:  # Smart
            try:
                self.target_size = float(self.target_field.text())
            except ValueError:
                self.target_size = 10

        try:
            dialog = FrameEditorDialog(
                self.input_field.text(), self.output_field.text(),
                self.mode, self.target_size, self.bitrate, self
            )
        except ValueError as e:
            QMessageBox.critical(self, "Error", str(e))
            return
        dialog.exec()

    def sanitize_folder_name(self, name, max_length=200):
        # Remove trailing periods/spaces
        name = name.rstrip('. ')

        # Replace reserved characters with underscores
        reserved_chars = r'<>:"/\|?*'
        for char in reserved_chars:
            name = name.replace(char, '_')

        # Remove consecutive spaces
        name = ' '.join(name.split())

        # Truncate to max_length while preserving meaning
        if len(name) > max_length:
            if '.' in name:
                base, ext = name.rsplit('.', 1)
                base = base[:max_length - len(ext) - 1]
                name = f"{base}.{ext}"
            else:
                name = name[:max_length]

        return name

    def make_long_path_safe(self, path):
        """Handle long paths for Windows with UNC prefix"""
        if os.name == 'nt' and len(path) > 200:
            path = os.path.abspath(path)
            if not path.startswith('\\\\?\\'):
                path = '\\\\?\\' + path
        return path

    def _process_video(self, video_path=None):
        self.progress.setValue(0)
        # Prevent multiple processing at once
        if self.currently_processing:
            return

        # Validate output directory
        if not self.output_field.text():
            self.show_error("Please select an output folder")
            return

        try:
            duration = float(self.duration_field.text())
            if duration < 0:
                raise ValueError
        except ValueError:
            self.show_error("Invalid chunk duration")
            return

        # Validate mode is selected
        if self.mode_group.checkedId() == -1:
            self.show_error("Please select a processing mode")
            return

        # Get current settings
        self.mode = self.mode_group.checkedId()

        if self.mode == 2:  # Reformat
            try:
                self.bitrate = int(self.bitrate_field.text())
            except ValueError:
                self.bitrate = 800

        elif self.mode == 3:  # Smart
            try:
                self.target_size = float(self.target_field.text())
            except ValueError:
                self.target_size = 10

        # Determine output directory
        if self.monitoring_active and video_path:
            # For monitored videos: create sanitized per-video directory
            base_name = os.path.splitext(os.path.basename(video_path))[0]
            safe_name = self.sanitize_folder_name(base_name)
            output_dir = os.path.join(self.listener.output_path, safe_name)
            output_dir = self.make_long_path_safe(output_dir)
            os.makedirs(output_dir, exist_ok=True)
        else:
            if not self.input_field.text():
                self.show_error("Please select a video to process")
                return
            video_path = self.input_field.text()
            output_dir = self.make_long_path_safe(self.output_field.text())
            os.makedirs(output_dir, exist_ok=True)

        # Start processing
        self.currently_processing = True
        self.set_ui_enabled(False)
        self.status.setText(f"⚙️ Processing: {os.path.basename(video_path)}"[:100])

        self.processor = VideoProcessor(
            self.mode,
            video_path,
            output_dir,
            duration,
            self.bitrate,
            self.target_size
        )
        self.processor.progress_updated.connect(self.progress.setValue)
        self.processor.finished.connect(self.on_processing_complete)
        self.processor.error_occurred.connect(self.show_error)
        self.processor.start()

    def start_monitoring(self):
        if self.monitoring_active:
            return

        folder = self.monitor_field.text()
        if not folder:
            self.show_error("Please select a folder to monitor")
            return

        if not os.path.isdir(folder):
            self.show_error("Selected folder does not exist")
            return

        if not self.output_field.text():
            self.show_error("Output directory must be set for monitoring")
            return

        if self.mode_group.checkedId() == -1:
            self.show_error("Please select a processing mode first")
            return

        timestamp = time.strftime("%Y%m%d-%H%M%S")
        monitor_output = os.path.join(self.output_field.text(), f"monitored-{timestamp}")
        os.makedirs(monitor_output, exist_ok=True)

        # Ensure no existing threads first for proper clean up
        self.stop_monitoring()

        self.listener = FolderListener(folder, monitor_output)
        self.listener.new_video_detected.connect(self.process_monitored_video)
        self.listener.status_update.connect(self.status.setText)
        self.listener.start()

        self.monitoring_active = True
        self.start_monitor.setEnabled(False)
        self.stop_monitor.setEnabled(True)
        self.monitor_field.setProperty("monitoringActive", "true")
        self.monitor_field.style().unpolish(self.monitor_field)
        self.monitor_field.style().polish(self.monitor_field)
        self.status.setText(f"🔍 Monitoring: {folder}")

    def stop_monitoring(self):
        if not self.monitoring_active and self.listener is None:
            return

        if self.listener and self.listener.isRunning():
            self.listener.requestInterruption()
            self.listener.stop()
            # The listener's internal waits are now interruptible in ~0.25s
            # increments (see FolderListener._sleep_interruptible), so a
            # generous-but-bounded wait here should reliably succeed without
            # ever needing terminate().
            if not self.listener.wait(9000):
                QMessageBox.warning(self, "Warning", "Listener thread didn't stop gracefully")
                self.listener.terminate()
                self.listener.wait()

            try:
                self.listener.new_video_detected.disconnect()
                self.listener.status_update.disconnect()
            except RuntimeError:
                pass

            self.listener.deleteLater()
            self.listener = None

        self.monitoring_active = False
        self.start_monitor.setEnabled(True)
        self.stop_monitor.setEnabled(False)
        self.monitor_field.setProperty("monitoringActive", "false")
        self.monitor_field.style().unpolish(self.monitor_field)
        self.monitor_field.style().polish(self.monitor_field)
        self.status.setText("🛑 Monitoring stopped")

    def process_monitored_video(self, video_path):
        with QMutexLocker(self.video_queue_mutex):
            self.video_queue.append(video_path)
        self.process_next_video()

    def process_next_video(self):
        if self.currently_processing:
            return

        with QMutexLocker(self.video_queue_mutex):
            if not self.video_queue:
                return
            video_path = self.video_queue.pop(0)
        self._process_video(video_path)

    def on_processing_complete(self, output_file):
        self.currently_processing = False

        if self.processor:
            self.processor.deleteLater()
            self.processor = None

        self.status.setText(f"✅ Completed: {os.path.basename(output_file)}"[:100])
        self.set_ui_enabled(True)
        self.process_next_video()

    def show_error(self, message):
        self.currently_processing = False
        self.status.setText(f"❌ Error: {message}"[:150])
        QMessageBox.critical(self, "Error", message)
        self.set_ui_enabled(True)

    def set_ui_enabled(self, enabled):
        self.input_field.setEnabled(enabled)
        self.browse_input.setEnabled(enabled)
        self.edit_frames.setEnabled(enabled)
        self.output_field.setEnabled(enabled)
        self.browse_output.setEnabled(enabled)
        self.duration_field.setEnabled(enabled)
        self.bitrate_field.setEnabled(enabled)
        self.target_field.setEnabled(enabled)
        self.monitor_field.setEnabled(enabled)
        self.browse_monitor.setEnabled(enabled)
        self.process_btn.setEnabled(enabled)

        # Only allow starting monitoring when enabled and not currently monitoring
        self.start_monitor.setEnabled(enabled and not self.monitoring_active)
        self.stop_monitor.setEnabled(self.monitoring_active)

    def closeEvent(self, event):
        self.stop_monitoring()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = VideoClipper()
    icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_internal", "red_vic.ico")
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))
    window.show()
    sys.exit(app.exec())
