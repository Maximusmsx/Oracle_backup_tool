import sys
import json
import os
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QFileDialog, QTreeWidget,
    QTreeWidgetItem, QProgressBar, QMessageBox, QTextEdit, QComboBox,
    QTabWidget, QTableWidget, QTableWidgetItem, QHeaderView, QCheckBox, QGroupBox, QInputDialog,
    QDialog, QDialogButtonBox, QListWidget, QListWidgetItem
)
from PyQt6.QtGui import QIcon, QDesktopServices
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QUrl, QSaveFile, QIODevice
from db_logic import DatabaseManager, export_ddl_task, OBJECT_CATEGORIES, validate_table_exports, own_object_name, merge_package_selections
from git_backup import protect_secret, reveal_secret, validate_git_config, upload_backup
from backup_compare import generate_comparison
from backup_restore import scan_backup, restore_backup
from sql_directory import (execute_sql_files_for_configs, list_sql_files, inspect_sql_file,
                           fetch_object_source)
from diff_compare import install_bundled_bc, launch_compare, write_database_source
from path_replacement_qt import PathReplacementDialog
from path_replacements import replace_text

PLACEHOLDER_DATA = "__placeholder__"


def get_config_path():
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "config.json")


CONFIG_FILE = get_config_path()


class BackupWorker(QThread):
    progress = pyqtSignal(int)
    log = pyqtSignal(str)
    finished = pyqtSignal(bool, str)
    report_ready = pyqtSignal(str)

    def __init__(self, db_config, export_dir, selected_objects, name_filter="", table_exports=None,
                 daily_subdir=False, git_config=None):
        super().__init__()
        self.db_config = db_config
        self.export_dir = export_dir
        self.selected_objects = selected_objects
        self.name_filter = name_filter
        self.table_exports = table_exports or []
        self.daily_subdir = daily_subdir
        self.git_config = git_config

    def run(self):
        try:
            msg = export_ddl_task(
                self.db_config, self.export_dir, self.selected_objects,
                self.progress.emit, self.log.emit,
                should_stop=self.isInterruptionRequested,
                name_filter=self.name_filter,
                table_exports=self.table_exports,
                daily_subdir=self.daily_subdir,
                git_config=self.git_config,
                on_git_uploaded=self._make_comparison,
            )
            self.finished.emit(True, msg)
        except Exception as e:
            self.finished.emit(False, str(e))

    def _make_comparison(self):
        self.log.emit("生成修改说明...")
        try:
            path = generate_comparison(self.export_dir, self.daily_subdir,
                                       self.git_config, self.log.emit)
            self.report_ready.emit(path)
        except Exception as e:
            self.log.emit(f"修改说明生成失败：{e}")


class AllProfilesWorker(QThread):
    progress = pyqtSignal(int)
    log = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, profiles):
        super().__init__()
        self.profiles = profiles   # dict {name: profile_dict}，仅包含勾选的配置

    def run(self):
        names = list(self.profiles.keys())
        total = len(names)
        done = 0
        for idx, name in enumerate(names):
            if self.isInterruptionRequested():
                self.finished.emit(True, f"已中止，已完成 {done}/{total} 个配置")
                return
            # 总进度按配置数分摊：每个配置占 100/total 的份额
            base = idx * 100 // total
            span = (idx + 1) * 100 // total - base

            def share_progress(percent, base=base, span=span):
                self.progress.emit(min(99, base + percent * span // 100))

            p = self.profiles[name]
            export_dir = p.get("export_dir", "").strip()
            if not export_dir:
                self.log.emit(f"[{idx+1}/{total}] 跳过 [{name}]：未配置备份目录")
                continue
            self.log.emit(f"[{idx+1}/{total}] 开始导出配置：{name}")
            db_cfg = {
                "user": p.get("user", ""),
                "password": p.get("password", ""),
                "conn_str": p.get("conn_str", ""),
            }
            raw_sel = p.get("selected_objects", {})
            selected = {k: (None if v == "__ALL__" else v) for k, v in raw_sel.items()} if raw_sel else {}
            try:
                msg = export_ddl_task(
                    db_cfg, export_dir, selected,
                    share_progress, self.log.emit,
                    should_stop=self.isInterruptionRequested,
                    name_filter=p.get("filter_text", "").strip(),
                    table_exports=p.get("table_exports", []),
                    daily_subdir=p.get("daily_subdir", False),
                    git_config=p.get("git", {}),
                    on_git_uploaded=lambda: self._make_comparison(name, p),
                )
                self.log.emit(f"  [{name}] {msg}")
                done += 1
            except Exception as e:
                self.log.emit(f"  [{name}] 导出失败：{e}")
                continue
            if not (p.get("git") or {}).get("enabled") and not self.isInterruptionRequested():
                self._make_comparison(name, p)
        self.progress.emit(100)
        self.finished.emit(done == total, f"所有配置处理完毕，成功 {done}/{total} 个；失败或跳过 {total-done} 个，详情见日志")

    def _make_comparison(self, name, profile):
        """导出成功后自动生成修改说明（等价于点击“生成修改说明”按钮），失败不中断后续配置。"""
        daily = profile.get("daily_subdir", False)
        git_options = profile.get("git", {}) or {}
        if not daily and not git_options.get("enabled"):
            self.log.emit(f"  [{name}] 未启用按日建目录或 Git 上传，跳过修改说明")
            return
        self.log.emit(f"  [{name}] 生成修改说明...")
        try:
            options = git_options if git_options.get("enabled") else {}
            generate_comparison(profile.get("export_dir", "").strip(), daily, options, self.log.emit)
        except Exception as e:
            self.log.emit(f"  [{name}] 修改说明生成失败：{e}")


class GitUploadWorker(QThread):
    log = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, export_dir, options):
        super().__init__()
        self.export_dir = export_dir
        self.options = options

    def run(self):
        try:
            message = upload_backup(self.export_dir, self.options, self.log.emit,
                                    should_stop=self.isInterruptionRequested)
            self.finished.emit(True, message)
        except Exception as error:
            self.finished.emit(False, str(error))


class CompareWorker(QThread):
    log = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, export_dir, daily_subdir, git_options):
        super().__init__()
        self.export_dir = export_dir
        self.daily_subdir = daily_subdir
        self.git_options = git_options

    def run(self):
        try:
            path = generate_comparison(self.export_dir, self.daily_subdir, self.git_options, self.log.emit)
            self.finished.emit(True, path)
        except Exception as error:
            self.finished.emit(False, str(error))


class DatabaseScriptWorker(QThread):
    progress = pyqtSignal(int)
    log = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    def __init__(self, task, *task_args):
        super().__init__()
        self.task, self.task_args = task, task_args

    def run(self):
        try:
            message = self.task(*self.task_args, self.progress.emit, self.log.emit)
            self.finished.emit(True, message)
        except Exception as error:
            self.finished.emit(False, str(error))


class RestoreWorker(DatabaseScriptWorker):
    def __init__(self, config, directory, selected_types):
        super().__init__(restore_backup, config, directory, selected_types)


class RestoreDialog(QDialog):
    def __init__(self, directory, available, parent=None):
        super().__init__(parent)
        self.setWindowTitle("选择恢复对象类型")
        self.resize(480, 480)
        layout = QVBoxLayout(self)
        label = QLabel(f"备份目录：{directory}\n勾选需要恢复的类型（PACKAGE 包含声明和包体）：")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.types = QTreeWidget()
        self.types.setHeaderLabels(["对象类型", "SQL 文件数"])
        self.types.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.types.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for kind, files in available.items():
            item = QTreeWidgetItem(self.types, [kind, str(len(files))])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Unchecked)
        layout.addWidget(self.types)
        note = QLabel("恢复对象定义；不导入 DATA 表数据。可替换对象覆盖现有定义；表、索引、序列等只创建，存在时会报错，不自动删除。其他特殊对象类型暂不支持。")
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("开始恢复")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected_types(self):
        return [self.types.topLevelItem(i).text(0) for i in range(self.types.topLevelItemCount())
                if self.types.topLevelItem(i).checkState(0) == Qt.CheckState.Checked]


def sql_selection_key(directory):
    return os.path.normcase(os.path.normpath(str(directory)))


def sql_object_caption(obj):
    name = f"{obj['owner']}.{obj['name']}" if obj.get("owner") else obj["name"]
    return f"{name}（{obj['type']}）"


def sql_objects_summary(objects, error):
    if error:
        return "解析失败"
    if not objects:
        return "未识别对象"
    captions = [sql_object_caption(obj) for obj in objects]
    return "；".join(captions[:3]) + (f" 等 {len(captions)} 个对象" if len(captions) > 3 else "")


class ExecuteSqlDialog(QDialog):
    """执行 SQL 前选择目标配置、脚本目录和目录内文件。"""

    execute_requested = pyqtSignal(dict)

    def __init__(self, profiles, current_name, directory, selections, parent=None):
        super().__init__(parent)
        self.profiles = profiles
        self.selections = selections or {}
        self.result_data = None
        self._loaded_directory = ""
        self.setWindowTitle("执行 SQL")
        self.resize(780, 500)

        layout = QVBoxLayout(self)
        columns = QHBoxLayout()
        layout.addLayout(columns, 1)

        config_box = QGroupBox("配置选择")
        config_box.setMaximumWidth(230)
        config_layout = QVBoxLayout(config_box)
        self.config_tree = QTreeWidget()
        self.config_tree.setHeaderHidden(True)
        self.config_tree.setRootIsDecorated(False)
        for name in profiles:
            item = QTreeWidgetItem(self.config_tree)
            item.setText(0, name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Checked if name == current_name else Qt.CheckState.Unchecked)
        config_layout.addWidget(self.config_tree)
        columns.addWidget(config_box)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        path_row = QHBoxLayout()
        path_row.addWidget(QLabel("路径选择"))
        self.path_edit = QLineEdit(directory or "")
        self.path_edit.setPlaceholderText("选择存放 SQL 文件的目录")
        self.path_edit.editingFinished.connect(self._load_files)
        path_row.addWidget(self.path_edit, 1)
        browse = QPushButton("选择")
        browse.clicked.connect(self._browse)
        path_row.addWidget(browse)
        right_layout.addLayout(path_row)

        file_head = QHBoxLayout()
        file_head.addWidget(QLabel("文件选择"))
        file_head.addStretch()
        btn_all = QPushButton("全选")
        btn_invert = QPushButton("反选")
        btn_all.clicked.connect(lambda: self._set_all_files(Qt.CheckState.Checked))
        btn_invert.clicked.connect(self._invert_files)
        file_head.addWidget(btn_all)
        file_head.addWidget(btn_invert)
        right_layout.addLayout(file_head)

        self.file_list = QTreeWidget()
        self.file_list.setColumnCount(3)
        self.file_list.setHeaderLabels(["文件选择", "对象名", "操作"])
        self.file_list.setRootIsDecorated(False)
        self.file_list.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.file_list.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.file_list.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        right_layout.addWidget(self.file_list, 1)
        self.file_status = QLabel("")
        self.file_status.setStyleSheet("color: #A16207;")
        right_layout.addWidget(self.file_status)
        columns.addWidget(right, 1)

        note = QLabel("将按文件名顺序在每个勾选配置的数据库中执行勾选文件；发生错误会停止。Oracle DDL 和脚本显式提交的修改无法回滚。")
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.confirm_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.confirm_button.setText("确认执行")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("关闭")
        buttons.accepted.connect(self._confirm)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._load_files()

    def set_execution_running(self, running):
        self.confirm_button.setEnabled(not running)
        self.confirm_button.setText("执行中..." if running else "确认执行")

    def effective_directory(self):
        return replace_text(self.path_edit.text().strip())

    def _browse(self):
        current = self.effective_directory()
        chosen = QFileDialog.getExistingDirectory(
            self, "选择存放 SQL 文件的目录", current if os.path.isdir(current) else "")
        if chosen:
            self.path_edit.setText(os.path.normpath(chosen))
            self._load_files()

    def _load_files(self):
        self.file_list.clear()
        directory = self.effective_directory()
        self._loaded_directory = directory
        if not directory:
            self.file_status.setText("请选择 SQL 文件目录")
            return
        if not os.path.isdir(directory):
            self.file_status.setText("目录不存在")
            return
        try:
            files = list_sql_files(directory)
        except OSError as error:
            self.file_status.setText(f"目录读取失败：{error}")
            return
        saved = self.selections.get(sql_selection_key(directory))
        object_role = Qt.ItemDataRole.UserRole + 1
        for path in files:
            objects, error = inspect_sql_file(path)
            summary = sql_objects_summary(objects, error)
            item = QTreeWidgetItem(self.file_list, [path.name, summary, ""])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Checked if saved is None or path.name in saved
                               else Qt.CheckState.Unchecked)
            item.setData(0, Qt.ItemDataRole.UserRole, path)
            item.setData(0, object_role, {"objects": objects, "error": error})
            item.setToolTip(1, error or "；".join(sql_object_caption(obj) for obj in objects) or "未在 SQL 内容中识别到 CREATE 对象")
            compare_button = QPushButton("差异对比")
            compare_button.setFixedWidth(78)
            compare_button.setEnabled(bool(objects) and not error)
            compare_button.setToolTip("左侧：数据库当前对象代码；右侧：该 SQL 文件代码")
            compare_button.clicked.connect(lambda checked=False, row_item=item: self.compare_object(row_item))
            self.file_list.setItemWidget(item, 2, compare_button)
        self.file_status.setText("" if files else "该目录下没有 SQL 文件")

    def _set_all_files(self, state):
        for row in range(self.file_list.topLevelItemCount()):
            self.file_list.topLevelItem(row).setCheckState(0, state)

    def _invert_files(self):
        for row in range(self.file_list.topLevelItemCount()):
            item = self.file_list.topLevelItem(row)
            item.setCheckState(0, Qt.CheckState.Unchecked
                               if item.checkState(0) == Qt.CheckState.Checked else Qt.CheckState.Checked)

    def selected_config_names(self):
        return [self.config_tree.topLevelItem(row).text(0)
                for row in range(self.config_tree.topLevelItemCount())
                if self.config_tree.topLevelItem(row).checkState(0) == Qt.CheckState.Checked]

    def selected_files(self):
        return [self.file_list.topLevelItem(row).data(0, Qt.ItemDataRole.UserRole)
                for row in range(self.file_list.topLevelItemCount())
                if self.file_list.topLevelItem(row).checkState(0) == Qt.CheckState.Checked]

    def compare_object(self, item):
        inspection = item.data(0, Qt.ItemDataRole.UserRole + 1) or {}
        if inspection.get("error"):
            QMessageBox.warning(self, "无法对比", f"SQL 文件解析失败：{inspection['error']}")
            return
        objects = inspection.get("objects", [])
        if not objects:
            QMessageBox.warning(self, "无法对比", "未在 SQL 内容中识别到可对比的数据库对象。")
            return
        if len(objects) > 1:
            captions = [sql_object_caption(obj) for obj in objects]
            caption, ok = QInputDialog.getItem(
                self, "选择对比对象", "该 SQL 文件包含多个对象，请选择要对比的对象：", captions, 0, False)
            if not ok:
                return
            obj = objects[captions.index(caption)]
        else:
            obj = objects[0]

        names = self.selected_config_names()
        if not names:
            QMessageBox.warning(self, "未选择配置", "请至少勾选一个配置；勾选多个时以第一个配置为准。")
            return
        profile = self.profiles.get(names[0], {})
        if not profile.get("user", "").strip() or not profile.get("password") \
                or not profile.get("conn_str", "").strip():
            QMessageBox.warning(self, "配置不完整", f"配置 [{names[0]}] 的数据库连接信息不完整。")
            return
        config = {
            "user": profile["user"].strip(),
            "password": profile["password"],
            "conn_str": profile["conn_str"].strip(),
        }
        path = item.data(0, Qt.ItemDataRole.UserRole)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            source = fetch_object_source(config, obj["type"], obj["name"])
            left = write_database_source(source, obj["type"], obj["name"])
            launch_compare(left, path)
        except Exception as error:
            QMessageBox.warning(self, "无法对比", str(error))
        finally:
            QApplication.restoreOverrideCursor()

    def _confirm(self):
        configured_directory = self.path_edit.text().strip()
        directory = self.effective_directory()
        if sql_selection_key(directory) != sql_selection_key(self._loaded_directory):
            self._load_files()
            directory = self.effective_directory()
        names = self.selected_config_names()
        if not names:
            QMessageBox.warning(self, "未选择配置", "请至少勾选一个配置。")
            return
        if not directory or not os.path.isdir(directory):
            QMessageBox.warning(self, "目录无效", "请选择有效的 SQL 文件目录。")
            return
        if self.file_list.topLevelItemCount() == 0:
            QMessageBox.warning(self, "没有 SQL 文件", "该目录下没有 SQL 文件。")
            return
        files = self.selected_files()
        if not files:
            QMessageBox.warning(self, "未选择文件", "请至少勾选一个 SQL 文件。")
            return
        invalid = []
        for name in names:
            profile = self.profiles.get(name, {})
            if not profile.get("user", "").strip() or not profile.get("password") \
                    or not profile.get("conn_str", "").strip():
                invalid.append(name)
        if invalid:
            QMessageBox.warning(self, "配置不完整", "以下配置的数据库连接信息不完整：\n" + "、".join(invalid))
            return
        self.result_data = {
            "names": names,
            "directory": os.path.normpath(configured_directory),
            "files": files,
        }
        self.execute_requested.emit(self.result_data)


class ProfileSelectionTree(QTreeWidget):
    def __init__(self, profiles):
        super().__init__()
        self.setHeaderLabels(["配置", "备份目录", "Git 上传"])
        header = self.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.setRootIsDecorated(False)
        for name, profile in profiles.items():
            git_on = bool((profile.get("git") or {}).get("enabled"))
            item = QTreeWidgetItem(self, [name, profile.get("export_dir", ""),
                                          "是" if git_on else ""])
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Checked)

    def check_names(self, names):
        names = set(names)
        for i in range(self.topLevelItemCount()):
            item = self.topLevelItem(i)
            item.setCheckState(0, Qt.CheckState.Checked
                               if item.text(0) in names else Qt.CheckState.Unchecked)

    def selected_names(self):
        return [self.topLevelItem(i).text(0) for i in range(self.topLevelItemCount())
                if self.topLevelItem(i).checkState(0) == Qt.CheckState.Checked]


class AllExportDialog(QDialog):
    """导出所有配置前的选择弹框：每次默认全选。"""

    def __init__(self, profiles, parent=None, *, export_groups=None, save_groups=None):
        super().__init__(parent)
        self.profiles = profiles
        self.export_groups = {} if export_groups is None else export_groups
        self.save_groups = save_groups
        self.group_bar = None
        self.group_buttons = []
        self.setWindowTitle("导出所有配置")
        self.resize(560, 480)
        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        heading.addWidget(QLabel("选择需要备份的配置（默认全选）："), 1)
        layout.addLayout(heading)
        self.tree = ProfileSelectionTree(profiles)

        if self.save_groups is not None:
            self.manage_group = QPushButton("管理分组")
            for button, action in ((QPushButton("+ 添加分组"), self._add_group),
                                   (self.manage_group, self._manage_groups)):
                button.setAutoDefault(False)
                button.clicked.connect(action)
                heading.addWidget(button)
            self.group_bar = QWidget()
            self.group_bar.setFixedHeight(0)
            layout.addWidget(self.group_bar)

        layout.addWidget(self.tree)

        select_row = QHBoxLayout()
        btn_all = QPushButton("全选")
        btn_invert = QPushButton("反选")
        btn_all.clicked.connect(lambda: self._set_all(Qt.CheckState.Checked))
        btn_invert.clicked.connect(self._invert_selection)
        select_row.addWidget(btn_all)
        select_row.addWidget(btn_invert)
        select_row.addStretch()
        layout.addLayout(select_row)

        layout.addWidget(QLabel("github更新说明（留空使用默认说明）："))
        self.message_edit = QTextEdit()
        self.message_edit.setMaximumHeight(80)
        layout.addWidget(self.message_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("开始备份")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if self.group_bar is not None:
            self._refresh_group_buttons()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.group_bar is not None and event.oldSize().width() != event.size().width():
            self._layout_group_buttons()

    def _layout_group_buttons(self):
        margins = self.layout().contentsMargins()
        available = max(1, self.width() - margins.left() - margins.right())
        gap = self.layout().spacing()
        x = y = row_height = 0
        for button in self.group_buttons:
            name = button.toolTip()
            metrics = button.fontMetrics()
            width = min(available, max(30, metrics.horizontalAdvance(name) + 16))
            label = metrics.elidedText(name, Qt.TextElideMode.ElideRight, max(0, width - 16))
            button.setText(label.replace("&", "&&"))
            height = button.sizeHint().height()
            if x and x + width > available:
                x = 0
                y += row_height + gap
                row_height = 0
            button.setGeometry(x, y, width, height)
            x += width + gap
            row_height = max(row_height, height)
        height = y + row_height
        growth = height - self.group_bar.height()
        self.group_bar.setFixedHeight(height)
        if growth:
            self.resize(self.width(), self.height() + growth)

    def _refresh_group_buttons(self):
        for button in self.group_buttons:
            button.hide()
            button.deleteLater()
        self.group_buttons.clear()
        for name, members in self.export_groups.items():
            button = QPushButton(self.group_bar)
            button.setToolTip(name)
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked, names=members: self.tree.check_names(names))
            self.group_buttons.append(button)
        self._layout_group_buttons()
        for button in self.group_buttons:
            button.show()
        self.group_bar.setVisible(bool(self.group_buttons))
        self.manage_group.setEnabled(bool(self.group_buttons))

    def _save_groups(self, dialog, groups):
        if not self.save_groups(groups):
            QMessageBox.warning(dialog, "保存失败", "无法保存分组，请查看主窗口日志后重试")
            return
        self.export_groups = groups
        self._refresh_group_buttons()
        dialog.accept()

    def _manage_groups(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("管理分组")
        layout = QVBoxLayout(dialog)
        names = QListWidget()
        names.addItems(self.export_groups)
        layout.addWidget(names)

        actions = QHBoxLayout()
        up = QPushButton("上移")
        down = QPushButton("下移")
        remove = QPushButton("删除")
        for button in (up, down, remove):
            button.setAutoDefault(False)
            actions.addWidget(button)
        layout.addLayout(actions)

        def update_actions(row):
            up.setEnabled(row > 0)
            down.setEnabled(0 <= row < names.count() - 1)
            remove.setEnabled(row >= 0)

        def move(offset):
            row = names.currentRow()
            item = names.takeItem(row)
            names.insertItem(row + offset, item)
            names.setCurrentItem(item)

        def delete():
            row = names.currentRow()
            names.takeItem(row)
            names.setCurrentRow(min(row, names.count() - 1))

        up.clicked.connect(lambda: move(-1))
        down.clicked.connect(lambda: move(1))
        remove.clicked.connect(delete)
        names.currentRowChanged.connect(update_actions)
        names.setCurrentRow(0)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        layout.addWidget(buttons)

        def save():
            order = [names.item(i).text() for i in range(names.count())]
            self._save_groups(dialog, {name: self.export_groups[name] for name in order})

        buttons.accepted.connect(save)
        buttons.rejected.connect(dialog.reject)
        dialog.exec()
        dialog.deleteLater()

    def _add_group(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("添加分组")
        dialog.resize(540, 380)
        layout = QVBoxLayout(dialog)
        name_row = QHBoxLayout()
        name_label = QLabel("分组名")
        name_edit = QLineEdit()
        name_label.setBuddy(name_edit)
        name_row.addWidget(name_label)
        name_row.addWidget(name_edit)
        layout.addLayout(name_row)
        tree = ProfileSelectionTree(self.profiles)
        tree.check_names(self.selected_names())
        layout.addWidget(tree)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        layout.addWidget(buttons)

        def save():
            name = name_edit.text().strip()
            members = tree.selected_names()
            if not name:
                QMessageBox.warning(dialog, "提示", "请输入分组名")
            elif name in self.export_groups:
                QMessageBox.warning(dialog, "提示", "分组名已存在，请使用其他名称")
            elif not members:
                QMessageBox.warning(dialog, "提示", "请至少勾选一个配置")
            else:
                self._save_groups(dialog, {**self.export_groups, name: members})

        buttons.accepted.connect(save)
        buttons.rejected.connect(dialog.reject)
        name_edit.setFocus()
        dialog.exec()
        dialog.deleteLater()

    def _set_all(self, state):
        for i in range(self.tree.topLevelItemCount()):
            self.tree.topLevelItem(i).setCheckState(0, state)

    def selected_names(self):
        return self.tree.selected_names()

    def _invert_selection(self):
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            item.setCheckState(0, Qt.CheckState.Unchecked
                               if item.checkState(0) == Qt.CheckState.Checked else Qt.CheckState.Checked)

    def commit_message(self):
        return self.message_edit.toPlainText().strip()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("数据库 DDL 备份工具")
        self.setWindowIcon(QIcon(os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "backup.ico")))
        self.resize(820, 880)
        self.profiles = {}       # {name: {user, password, conn_str, export_dir, selected_objects}}
        self.export_groups = {}  # {分组名: [配置名]}
        self.last_sql_dir = ""
        self.sql_file_selections = {}  # {规范化目录: [勾选文件名]}
        self.current_profile = ""
        self.db_manager = None
        self._connection_identity = None
        self._loaded_table_identity = None
        self._loading_profile = False
        self.init_ui()
        self.load_config()

    # ── UI 初始化 ────────────────────────────────────
    def init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setSpacing(6)

        # 0. 配置管理行
        h0 = QHBoxLayout()
        h0.addWidget(QLabel("配置下拉框"))
        self.combo_profile = QComboBox()
        self.combo_profile.setEditable(True)
        self.combo_profile.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo_profile.lineEdit().setPlaceholderText("输入或选择配置名")
        self.combo_profile.activated.connect(self.on_profile_activated)
        h0.addWidget(self.combo_profile, 1)
        self.btn_save_profile = QPushButton("保存当前配置")
        self.btn_save_profile.setFixedWidth(110)
        self.btn_save_profile.setStyleSheet(
            "background-color: #4CAF50; color: white; font-weight: bold;"
        )
        self.btn_save_profile.clicked.connect(self.save_current_profile)
        h0.addWidget(self.btn_save_profile)
        self.btn_delete_profile = QPushButton("删除当前配置")
        self.btn_delete_profile.setFixedWidth(110)
        self.btn_delete_profile.setStyleSheet(
            "background-color: #f44336; color: white; font-weight: bold;"
        )
        self.btn_delete_profile.clicked.connect(self.delete_current_profile)
        h0.addWidget(self.btn_delete_profile)
        self.btn_path_replacement = QPushButton("路径替换")
        self.btn_path_replacement.setFixedWidth(90)
        self.btn_path_replacement.setToolTip("设置本机注册表路径替换；运行时使用替换后的路径，不写回配置文件")
        self.btn_path_replacement.clicked.connect(self.edit_path_replacements)
        h0.addWidget(self.btn_path_replacement)
        layout.addLayout(h0)

        # 1. 数据库连接
        layout.addWidget(QLabel("1. 数据库连接配置"))
        h1 = QHBoxLayout()
        self.u_name = QLineEdit()
        self.u_name.setPlaceholderText("用户名")
        self.u_pwd = QLineEdit()
        self.u_pwd.setPlaceholderText("密码")
        self.u_pwd.setEchoMode(QLineEdit.EchoMode.Password)
        h1.addWidget(self.u_name)
        h1.addWidget(self.u_pwd)
        layout.addLayout(h1)

        self.conn_str = QLineEdit()
        self.conn_str.setPlaceholderText(
            "完整连接串，例如: localhost:1521/orcl.mshome.net  或  192.168.1.100:1521/orcl"
        )
        layout.addWidget(self.conn_str)

        h_conn = QHBoxLayout()
        self.btn_connect = QPushButton("连接数据库")
        self.btn_connect.setFixedWidth(120)
        self.btn_connect.clicked.connect(self.connect_database)
        self.lbl_status = QLabel("● 未连接")
        self.lbl_status.setStyleSheet("color: gray; font-weight: bold;")
        h_conn.addWidget(self.btn_connect)
        h_conn.addWidget(self.lbl_status)
        h_conn.addStretch()
        layout.addLayout(h_conn)

        # 2. 备份目录
        layout.addWidget(QLabel("2. 备份目录选择"))
        h2 = QHBoxLayout()
        self.dir_path = QLineEdit()
        self.dir_path.setPlaceholderText("选择备份目标目录")
        self.btn_browse = QPushButton("浏览...")
        self.btn_browse.setFixedWidth(70)
        self.btn_browse.clicked.connect(self.browse_directory)
        h2.addWidget(self.dir_path)
        h2.addWidget(self.btn_browse)
        layout.addLayout(h2)
        self.daily_subdir = QCheckBox("按日建目录（仅本地备份，yyyy-mm-dd）")
        layout.addWidget(self.daily_subdir)

        self.git_group = QCheckBox("备份完成后上传 Git（HTTP／HTTPS，无需安装 Git）")
        self.git_group.setToolTip("始终使用备份根目录的 SQL；与按日建目录无关。两项同时启用时保留两份相同的 SQL。")
        self.git_group.setChecked(False)
        layout.addWidget(self.git_group)
        self.git_panel = QGroupBox()
        self.git_panel.setEnabled(False)
        self.git_group.toggled.connect(self.git_panel.setEnabled)
        git_layout = QVBoxLayout(self.git_panel)
        self.git_url = QLineEdit()
        self.git_url.setPlaceholderText("仓库地址，例如 https://git.example.com/team/backup.git")
        git_layout.addWidget(self.git_url)
        git_path_row = QHBoxLayout()
        git_path_row.addWidget(QLabel("分支"))
        self.git_branch = QLineEdit("main")
        self.git_branch.setMaximumWidth(140)
        git_path_row.addWidget(self.git_branch)
        git_path_row.addWidget(QLabel("仓库子目录"))
        self.git_folder = QLineEdit("backup")
        self.git_folder.setPlaceholderText("各配置使用不同目录，例如 backups/学校A")
        git_path_row.addWidget(self.git_folder)
        git_layout.addLayout(git_path_row)
        git_auth_row = QHBoxLayout()
        git_auth_row.addWidget(QLabel("用户名"))
        self.git_username = QLineEdit()
        self.git_username.setPlaceholderText("GitHub 填账号名，不是登录邮箱")
        git_auth_row.addWidget(self.git_username)
        git_auth_row.addWidget(QLabel("密码／Token"))
        self.git_password = QLineEdit()
        self.git_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.git_password.setPlaceholderText("GitHub 使用 Token；保存时绑定当前 Windows 用户加密")
        git_auth_row.addWidget(self.git_password)
        self.btn_git_upload = QPushButton("上传现有备份")
        self.btn_git_upload.clicked.connect(self.start_git_upload)
        git_auth_row.addWidget(self.btn_git_upload)
        git_layout.addLayout(git_auth_row)
        layout.addWidget(self.git_panel)

        section_row = QHBoxLayout()
        section_row.setSpacing(6)
        section_row.addWidget(QLabel("3. 导出对象选择"))
        self.chk_only_checked = QCheckBox("仅显示已勾选对象")
        self.chk_only_checked.setToolTip(
            "只显示已勾选的对象，方便在对象较多时定位；DDL 与表数据两页同时生效。\n"
            "只影响显示，不改变导出内容；勾选类型行仍表示选中该类型全部对象。"
        )
        self.chk_only_checked.toggled.connect(self.apply_checked_only)
        section_row.addWidget(self.chk_only_checked)
        section_row.addStretch()
        layout.addLayout(section_row)
        self.tabs = QTabWidget()

        ddl_tab = QWidget()
        ddl_layout = QVBoxLayout(ddl_tab)
        ddl_layout.setContentsMargins(0, 0, 0, 0)
        h3 = QHBoxLayout()
        h3.addWidget(QLabel("数据库对象勾选（展开类型后按需加载；不勾选默认导出全部）"))
        h3.addStretch()
        self.lbl_checked_count = QLabel("已勾选 0 个")
        self.lbl_checked_count.setToolTip(
            "统计已展开并加载的对象；整类勾选但尚未展开的类型不计入具体个数。"
        )
        h3.addWidget(self.lbl_checked_count)
        h3.addWidget(QLabel("名称筛选"))
        self.filter_input = QLineEdit()
        self.filter_input.setFixedWidth(150)
        self.filter_input.setPlaceholderText("输入关键词")
        self.filter_input.returnPressed.connect(self.apply_filter)
        h3.addWidget(self.filter_input)
        self.btn_filter = QPushButton("筛选")
        self.btn_filter.setFixedWidth(50)
        self.btn_filter.clicked.connect(self.apply_filter)
        h3.addWidget(self.btn_filter)
        ddl_layout.addLayout(h3)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabel("数据库对象")
        self.tree.itemChanged.connect(self.on_item_changed)
        self.tree.itemExpanded.connect(self.on_item_expanded)
        ddl_layout.addWidget(self.tree)
        self.tabs.addTab(ddl_tab, "DDL")

        data_tab = QWidget()
        data_layout = QVBoxLayout(data_tab)
        data_layout.setContentsMargins(0, 0, 0, 0)
        data_top = QHBoxLayout()
        data_top.addWidget(QLabel("如需导出，请勾选表名。导出条件为空表示全部导出"))
        data_top.addStretch()
        data_top.addWidget(QLabel("名称筛选"))
        self.data_filter_input = QLineEdit()
        self.data_filter_input.setFixedWidth(150)
        self.data_filter_input.setPlaceholderText("输入关键词")
        self.data_filter_input.returnPressed.connect(self.apply_data_filter)
        data_top.addWidget(self.data_filter_input)
        self.btn_data_filter = QPushButton("筛选")
        self.btn_data_filter.setFixedWidth(50)
        self.btn_data_filter.clicked.connect(self.apply_data_filter)
        data_top.addWidget(self.btn_data_filter)
        data_layout.addLayout(data_top)

        self.table_data_grid = QTableWidget(0, 2)
        self.table_data_grid.setHorizontalHeaderLabels(["表名", "导出条件-空表示全部导出"])
        self.table_data_grid.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table_data_grid.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table_data_grid.verticalHeader().setVisible(False)
        self.table_data_grid.setAlternatingRowColors(True)
        self.table_data_grid.itemChanged.connect(self.on_table_data_changed)
        data_layout.addWidget(self.table_data_grid)
        self.tabs.addTab(data_tab, "表数据")
        table_status_row = QHBoxLayout()
        self.lbl_table_count = QLabel("表清单尚未加载")
        table_status_row.addWidget(self.lbl_table_count)
        table_status_row.addStretch()
        self.btn_refresh_tables = QPushButton("刷新表清单")
        self.btn_refresh_tables.clicked.connect(self._load_table_data_from_db)
        table_status_row.addWidget(self.btn_refresh_tables)
        data_layout.addLayout(table_status_row)

        layout.addWidget(self.tabs)
        # 按钮行
        btn_row = QHBoxLayout()
        self.btn_restore = QPushButton("恢复备份")
        self.btn_restore.clicked.connect(self.start_restore)
        btn_row.addWidget(self.btn_restore)
        self.btn_execute_sql = QPushButton("执行SQL")
        self.btn_execute_sql.clicked.connect(self.start_execute_sql)
        btn_row.addWidget(self.btn_execute_sql)
        btn_row.addStretch()
        self.btn_compare = QPushButton("生成修改说明")
        self.btn_compare.setStyleSheet(
            "QPushButton { background-color: #0F766E; color: white; font-size: 13px; "
            "font-weight: bold; min-height: 30px; min-width: 120px; padding: 0 10px; "
            "border: 1px solid #0B5E58; border-radius: 4px; } "
            "QPushButton:hover { background-color: #115E59; } "
            "QPushButton:pressed { background-color: #134E4A; } "
            "QPushButton:focus { border: 2px solid #083F3B; } "
            "QPushButton:disabled { background-color: #E2E8F0; color: #64748B; "
            "border-color: #CBD5E1; }"
        )
        self.btn_compare.setToolTip("按日：最新日期对比前一日期；仅 Git：当前备份对比远端上一个版本。")
        self.btn_compare.clicked.connect(self.start_comparison)
        btn_row.addWidget(self.btn_compare)
        self.btn_export = QPushButton("导出当前配置")
        self.btn_export.setStyleSheet(
            "background-color: #4CAF50; color: white; font-weight: bold; "
            "min-height: 30px; min-width: 120px;"
        )
        self.btn_export.clicked.connect(self.on_export_btn_clicked)
        btn_row.addWidget(self.btn_export)
        self.btn_all_export = QPushButton("导出所有配置")
        self.btn_all_export.setStyleSheet(
            "background-color: #2196F3; color: white; font-weight: bold; "
            "min-height: 30px; min-width: 120px;"
        )
        self.btn_all_export.clicked.connect(self.on_all_export_btn_clicked)
        btn_row.addWidget(self.btn_all_export)
        layout.addLayout(btn_row)

        # 进度 + 日志
        self.progress_bar = QProgressBar()
        layout.addWidget(self.progress_bar)
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setMaximumHeight(110)
        layout.addWidget(self.log_output)
        self.tabs.currentChanged.connect(self.on_tab_changed)

    # ── 树构建 ──────────────────────────────────────
    def _build_tree(self, saved_selections=None):
        self.tree.blockSignals(True)
        self.tree.clear()
        saved_selections = saved_selections or {}
        for display_name, oracle_type in OBJECT_CATEGORIES:
            item = QTreeWidgetItem(self.tree)
            item.setText(0, display_name)
            item.setData(0, Qt.ItemDataRole.UserRole, oracle_type)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            saved = saved_selections.get(oracle_type)
            if saved == "__ALL__":
                item.setCheckState(0, Qt.CheckState.Checked)
            elif isinstance(saved, list) and saved:
                item.setCheckState(0, Qt.CheckState.PartiallyChecked)
            else:
                item.setCheckState(0, Qt.CheckState.Unchecked)
            ph = QTreeWidgetItem(item)
            ph.setText(0, "点击展开加载对象...")
            ph.setData(0, Qt.ItemDataRole.UserRole, PLACEHOLDER_DATA)
            ph.setFlags(Qt.ItemFlag.ItemIsEnabled)
        self.tree.blockSignals(False)

    # ── 配置管理 ────────────────────────────────────
    def _migrate_old_config(self, raw):
        """将旧格式（单配置）迁移到 profiles 格式。"""
        name = raw.get("user", "") or "默认"
        profile = {
            "user": raw.get("user", ""),
            "password": raw.get("password", ""),
            "conn_str": raw.get("conn_str", ""),
            "export_dir": raw.get("export_dir", ""),
            "daily_subdir": raw.get("daily_subdir", False),
            "selected_objects": raw.get("selected_objects", {}),
            "table_exports": raw.get("table_exports", []),
        }
        return {"profiles": {name: profile}, "last_profile": name}

    def load_config(self):
        raw = {}
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except Exception:
                raw = {}

        if "profiles" not in raw:
            raw = self._migrate_old_config(raw) if raw else {"profiles": {}, "last_profile": ""}

        self.profiles = raw.get("profiles", {})
        self.export_groups = raw.get("export_groups") or {}
        self.last_sql_dir = raw.get("last_sql_dir", "")
        self.sql_file_selections = raw.get("sql_file_selections") or {}
        last = raw.get("last_profile", "")

        self._populate_combo()

        if last and last in self.profiles:
            self._load_profile(last)
        elif self.profiles:
            self._load_profile(next(iter(self.profiles)))
        else:
            self._build_tree()
            self._build_table_data_grid()

    def _populate_combo(self):
        self.combo_profile.blockSignals(True)
        self.combo_profile.clear()
        for name in self.profiles:
            self.combo_profile.addItem(name)
        self.combo_profile.blockSignals(False)

    def _load_profile(self, name):
        if name not in self.profiles:
            return
        self._loading_profile = True
        self._connection_identity = None
        self._loaded_table_identity = None
        if self.db_manager:
            self.db_manager.close()
            self.db_manager = None
        self.lbl_status.setText("● 未连接")
        self.lbl_status.setStyleSheet("color: gray; font-weight: bold;")
        p = self.profiles[name]
        if "PACKAGE BODY" in p.get("selected_objects", {}):
            p["selected_objects"] = merge_package_selections(p["selected_objects"])
        for kind, names in p.get("selected_objects", {}).items():
            if isinstance(names, list):
                p["selected_objects"][kind] = [own_object_name(p.get("user", ""), item, kind)
                                               for item in names
                                               if own_object_name(p.get("user", ""), item, kind)]
        self.current_profile = name
        self.u_name.setText(p.get("user", ""))
        self.u_pwd.setText(p.get("password", ""))
        self.conn_str.setText(p.get("conn_str", ""))
        self.dir_path.setText(p.get("export_dir", ""))
        self.daily_subdir.setChecked(p.get("daily_subdir", False))
        git = p.get("git", {})
        self.git_group.setChecked(git.get("enabled", False))
        self.git_url.setText(git.get("url", ""))
        self.git_branch.setText(git.get("branch", "main"))
        self.git_folder.setText(git.get("folder", name.replace("/", "_").replace("\\", "_").replace(":", "_")))
        self.git_username.setText(git.get("username", ""))
        try:
            self.git_password.setText(reveal_secret(git.get("password_protected", "")))
        except Exception as error:
            self.git_password.clear()
            self.log_output.append(str(error))
        self._build_tree(saved_selections=p.get("selected_objects", {}))
        self.data_filter_input.clear()
        self._build_table_data_grid(saved_exports=p.get("table_exports", []))
        self.filter_input.setText(p.get("filter_text", ""))
        self.apply_filter()
        idx = self.combo_profile.findText(name)
        if idx >= 0:
            self.combo_profile.setCurrentIndex(idx)
        else:
            self.combo_profile.setEditText(name)
        self._loading_profile = False
        if self.tabs.currentIndex() == 1:
            self.apply_data_filter()

    def _build_table_data_grid(self, table_names=None, saved_exports=None):
        if table_names is None:
            self._loaded_table_identity = None
        saved_exports = saved_exports or []
        saved_map = {
            own_object_name(self.u_name.text(), (item.get("table") or "").strip().upper()): item.get("where", "")
            for item in saved_exports
            if own_object_name(self.u_name.text(), (item.get("table") or "").strip().upper())
        }
        names = [n.upper() for n in (table_names or [])]
        if table_names is None:
            for saved_name in saved_map:
                if saved_name not in names:
                    names.append(saved_name)
        names = sorted(set(names))

        self.table_data_grid.blockSignals(True)
        self.table_data_grid.setRowCount(0)
        for row, table_name in enumerate(names):
            self.table_data_grid.insertRow(row)
            table_item = QTableWidgetItem(table_name)
            table_item.setFlags(
                (table_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                & ~Qt.ItemFlag.ItemIsEditable
            )
            table_item.setCheckState(
                Qt.CheckState.Checked if table_name in saved_map else Qt.CheckState.Unchecked
            )
            where_item = QTableWidgetItem(saved_map.get(table_name, ""))
            self.table_data_grid.setItem(row, 0, table_item)
            self.table_data_grid.setItem(row, 1, where_item)
        self.table_data_grid.blockSignals(False)
        self._filter_loaded_tables()

    def _load_table_data_from_db(self):
        return self._ensure_table_data_loaded(force=True)

    def _ensure_table_data_loaded(self, force=False):
        if self._loading_profile:
            return False
        identity = (self.u_name.text(), self.u_pwd.text(), self.conn_str.text())
        if not all(identity):
            self.lbl_table_count.setText("请填写连接配置后加载表清单")
            return False
        if self._connection_identity != identity or not self.db_manager or not self.db_manager.is_connected():
            ok, message = self._try_connect()
            if not ok:
                self.lbl_table_count.setText("表清单加载失败：连接失败")
                self.log_output.append(f"表清单加载失败：{message}")
                return False
        if not force and self._loaded_table_identity == identity:
            return True
        saved = self._collect_table_exports(validate_where=False)
        try:
            names = self.db_manager.get_objects_by_type("TABLE")
            self._loaded_table_identity = identity
            self._build_table_data_grid(names, saved)
            return True
        except Exception as error:
            self._loaded_table_identity = None
            self.lbl_table_count.setText("表清单加载失败，请重试刷新")
            self.log_output.append(f"表清单加载失败：{error}")
            return False

    def on_tab_changed(self, index):
        if index == 1:
            self.apply_data_filter()

    def _collect_table_exports(self, validate_where=False):
        result = []
        for row in range(self.table_data_grid.rowCount()):
            table_item = self.table_data_grid.item(row, 0)
            where_item = self.table_data_grid.item(row, 1)
            if not table_item or table_item.checkState() != Qt.CheckState.Checked:
                continue
            table_name = table_item.text().strip().upper()
            where_clause = where_item.text().strip() if where_item else ""
            result.append({"table": table_name, "where": where_clause})
        if validate_where and result:
            db_cfg = {
                "user": self.u_name.text(),
                "password": self.u_pwd.text(),
                "conn_str": self.conn_str.text(),
            }
            result = validate_table_exports(db_cfg, result)
            self._apply_normalized_table_exports(result)
        return result

    def _apply_normalized_table_exports(self, table_exports):
        where_map = {item["table"]: item.get("where", "") for item in table_exports}
        self.table_data_grid.blockSignals(True)
        for row in range(self.table_data_grid.rowCount()):
            table_item = self.table_data_grid.item(row, 0)
            where_item = self.table_data_grid.item(row, 1)
            if table_item and table_item.text().strip().upper() in where_map:
                if where_item is None:
                    where_item = QTableWidgetItem("")
                    self.table_data_grid.setItem(row, 1, where_item)
                where_item.setText(where_map[table_item.text().strip().upper()])
        self.table_data_grid.blockSignals(False)

    def apply_data_filter(self):
        if not self._ensure_table_data_loaded():
            return
        self._filter_loaded_tables()

    def _filter_loaded_tables(self):
        text = self.data_filter_input.text().strip().lower()
        only_checked = self.chk_only_checked.isChecked()
        visible = 0
        for row in range(self.table_data_grid.rowCount()):
            table_item = self.table_data_grid.item(row, 0)
            name = table_item.text().lower() if table_item else ""
            checked = bool(table_item) and table_item.checkState() == Qt.CheckState.Checked
            mismatch = bool(text) and text not in name
            # 与名称筛选同为"与"关系：隐藏的行不参与导出（_collect_table_exports 本就不看隐藏状态）
            self.table_data_grid.setRowHidden(row, mismatch or (only_checked and not checked))
            visible += not self.table_data_grid.isRowHidden(row)
        if self._loaded_table_identity is None:
            self.lbl_table_count.setText("表清单尚未加载；打开表数据页或点击刷新自动加载")
        else:
            message = f"共 {self.table_data_grid.rowCount()} 张表，显示 {visible} 张"
            if not visible and only_checked:
                self.lbl_table_count.setText(message + "（无勾选表）")
            elif not visible and text:
                self.lbl_table_count.setText(message + "（无匹配表名）")
            else:
                self.lbl_table_count.setText(message)

    def on_table_data_changed(self, item):
        if item.column() == 0:
            self._filter_loaded_tables()

    def on_profile_activated(self, index):
        if self._loading_profile:
            return
        name = self.combo_profile.itemText(index)
        if name and name in self.profiles:
            self._load_profile(name)

    def save_current_profile(self):
        name = self.combo_profile.currentText().strip()
        if not name:
            QMessageBox.warning(self, "提示", "请输入配置名")
            return
        try:
            table_exports = self._collect_table_exports(validate_where=True)
            git_config = self._collect_git_config()
        except Exception as e:
            QMessageBox.critical(self, "配置错误", str(e))
            return
        is_new = name not in self.profiles
        self.profiles[name] = {
            "user": self.u_name.text(),
            "password": self.u_pwd.text(),
            "conn_str": self.conn_str.text(),
            "export_dir": self.dir_path.text(),
            "daily_subdir": self.daily_subdir.isChecked(),
            "git": git_config,
            "selected_objects": self._collect_selections(),
            "table_exports": table_exports,
            "filter_text": self.filter_input.text(),
        }
        self.current_profile = name
        if is_new:
            self.combo_profile.blockSignals(True)
            self.combo_profile.addItem(name)
            self.combo_profile.setCurrentIndex(self.combo_profile.count() - 1)
            self.combo_profile.blockSignals(False)
        self._write_config()
        self.log_output.append(f"配置 [{name}] 已保存")

    def _write_config(self, *, export_groups=None):
        data = {"profiles": self.profiles, "last_profile": self.current_profile,
                "export_groups": self.export_groups if export_groups is None else export_groups,
                "last_sql_dir": self.last_sql_dir,
                "sql_file_selections": self.sql_file_selections}
        try:
            content = json.dumps(data, ensure_ascii=False, indent=4).encode("utf-8")
            config_file = QSaveFile(CONFIG_FILE)
            if not config_file.open(QIODevice.OpenModeFlag.WriteOnly):
                raise OSError(config_file.errorString())
            if config_file.write(content) != len(content) or not config_file.commit():
                raise OSError(config_file.errorString())
        except Exception as e:
            self.log_output.append(f"保存配置失败: {e}")
            return False
        return True

    def _save_export_groups(self, export_groups):
        if not self._write_config(export_groups=export_groups):
            return False
        self.export_groups = export_groups
        return True

    def _collect_selections(self):
        # 已保存的选择作为兜底（处理未展开类型的占位符情况）
        existing = {}
        if self.current_profile and self.current_profile in self.profiles:
            existing = self.profiles[self.current_profile].get("selected_objects", {})

        result = {}
        root = self.tree.invisibleRootItem()
        for i in range(root.childCount()):
            cat = root.child(i)
            oracle_type = cat.data(0, Qt.ItemDataRole.UserRole)
            if not oracle_type:
                continue
            state = cat.checkState(0)
            if state == Qt.CheckState.Unchecked:
                continue
            if state == Qt.CheckState.Checked:
                result[oracle_type] = "__ALL__"
            elif state == Qt.CheckState.PartiallyChecked:
                real_children = [
                    cat.child(j) for j in range(cat.childCount())
                    if cat.child(j).data(0, Qt.ItemDataRole.UserRole) != PLACEHOLDER_DATA
                ]
                if real_children:
                    # 子节点已加载：从当前勾选状态收集
                    names = [c.text(0) for c in real_children
                             if c.checkState(0) == Qt.CheckState.Checked]
                    if names:
                        result[oracle_type] = names
                else:
                    # 子节点未加载（占位符）：沿用上次保存的具体选择
                    if oracle_type in existing:
                        result[oracle_type] = existing[oracle_type]
        return result

    # ── 筛选 ────────────────────────────────────────
    def apply_filter(self):
        text = self.filter_input.text().strip().lower()
        only_checked = self.chk_only_checked.isChecked()
        checked_count = 0
        whole_types = 0
        root = self.tree.invisibleRootItem()
        for i in range(root.childCount()):
            type_item = root.child(i)
            type_item.setHidden(False)          # 类型行永不隐藏
            loaded = 0
            for j in range(type_item.childCount()):
                child = type_item.child(j)
                if child.data(0, Qt.ItemDataRole.UserRole) == PLACEHOLDER_DATA:
                    child.setHidden(False)
                    continue
                loaded += 1
                is_checked = child.checkState(0) == Qt.CheckState.Checked
                if is_checked:
                    checked_count += 1
                # 未勾选对象被隐藏后，仍可通过类型行重新勾选整类
                mismatch = bool(text) and text not in child.text(0).lower()
                child.setHidden(mismatch or (only_checked and not is_checked))
            if not loaded and type_item.checkState(0) == Qt.CheckState.Checked:
                whole_types += 1
        self._update_checked_count(checked_count, whole_types)

    def apply_checked_only(self):
        """Checkbox covers both tabs; never trigger a database load from the DDL tab."""
        self.apply_filter()
        if self.table_data_grid.rowCount():
            self._filter_loaded_tables()

    def _update_checked_count(self, checked_count, whole_types):
        text = "已勾选 %d 个" % checked_count
        if whole_types:
            text += "（另有 %d 类整类勾选）" % whole_types
        self.lbl_checked_count.setText(text)

    # ── 数据库连接 ───────────────────────────────────
    def _try_connect(self):
        if not self.u_name.text() or not self.u_pwd.text() or not self.conn_str.text():
            return False, "连接配置不完整"
        self._connection_identity = None
        self._loaded_table_identity = None
        if self.db_manager:
            self.db_manager.close()
        self.db_manager = DatabaseManager(
            self.u_name.text(), self.u_pwd.text(), self.conn_str.text()
        )
        ok, msg = self.db_manager.connect()
        if ok:
            self._connection_identity = (self.u_name.text(), self.u_pwd.text(), self.conn_str.text())
            mode = "Thick" if self.db_manager.use_thick else "Thin"
            self.lbl_status.setText(
                f"● 已连接 ({mode}): {self.u_name.text()}@{self.conn_str.text()}"
            )
            self.lbl_status.setStyleSheet("color: green; font-weight: bold;")
        else:
            self.db_manager = None
            self.lbl_status.setText("● 连接失败")
            self.lbl_status.setStyleSheet("color: red; font-weight: bold;")
        return ok, msg

    def connect_database(self):
        if not self.u_name.text() or not self.u_pwd.text() or not self.conn_str.text():
            QMessageBox.critical(self, "错误", "请填写完整的数据库连接配置")
            return
        self.lbl_status.setText("● 连接中...")
        self.lbl_status.setStyleSheet("color: orange; font-weight: bold;")
        QApplication.processEvents()
        ok, err_msg = self._try_connect()
        if ok:
            self.log_output.append(f"数据库连接成功：{err_msg}")
            saved = self._collect_selections()
            self._build_tree(saved_selections=saved)
            self._load_table_data_from_db()
        else:
            self.db_manager = None
            QMessageBox.critical(self, "连接失败", err_msg)

    # ── 树事件 ──────────────────────────────────────
    def on_item_expanded(self, item):
        if item.childCount() != 1:
            return
        first = item.child(0)
        if first.data(0, Qt.ItemDataRole.UserRole) != PLACEHOLDER_DATA:
            return
        oracle_type = item.data(0, Qt.ItemDataRole.UserRole)
        if not oracle_type:
            return

        if not self.db_manager or not self.db_manager.is_connected():
            if not self.u_name.text() or not self.u_pwd.text() or not self.conn_str.text():
                QMessageBox.warning(self, "提示",
                    "请先填写数据库连接配置，然后点击 [连接数据库] 按钮")
                self.tree.collapseItem(item)
                return
            self.lbl_status.setText("● 连接中...")
            self.lbl_status.setStyleSheet("color: orange; font-weight: bold;")
            QApplication.processEvents()
            ok, err_msg = self._try_connect()
            if not ok:
                QMessageBox.critical(self, "连接失败", err_msg)
                self.tree.collapseItem(item)
                return
            self.log_output.append(f"数据库连接成功：{err_msg}")
            self._load_table_data_from_db()

        first.setText(0, "加载中...")
        QApplication.processEvents()
        names = self.db_manager.get_objects_by_type(oracle_type)

        self.tree.blockSignals(True)
        item.removeChild(first)

        saved_sel = self.profiles.get(self.current_profile, {}).get("selected_objects", {})
        saved_for_type = saved_sel.get(oracle_type, [])
        parent_checked = item.checkState(0) == Qt.CheckState.Checked

        for name in names:
            child = QTreeWidgetItem(item)
            child.setText(0, name)
            child.setFlags(child.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            if parent_checked or saved_for_type == "__ALL__":
                child.setCheckState(0, Qt.CheckState.Checked)
            elif isinstance(saved_for_type, list) and name in saved_for_type:
                child.setCheckState(0, Qt.CheckState.Checked)
            else:
                child.setCheckState(0, Qt.CheckState.Unchecked)

        if not names:
            self.log_output.append(f"{item.text(0)}: 当前用户下没有此类型的对象")
        self.tree.blockSignals(False)

        # 展开后立即应用当前筛选词
        self.apply_filter()

    def on_item_changed(self, item, column):
        self.tree.blockSignals(True)
        try:
            state = item.checkState(0)
            oracle_type = item.data(0, Qt.ItemDataRole.UserRole)
            if oracle_type and oracle_type != PLACEHOLDER_DATA:
                filter_active = bool(self.filter_input.text().strip())
                for i in range(item.childCount()):
                    child = item.child(i)
                    if child.data(0, Qt.ItemDataRole.UserRole) != PLACEHOLDER_DATA:
                        # 取消勾选时必须传播到所有子节点（含隐藏），避免隐藏项残留勾选状态
                        # 勾选时若筛选激活，则只传播到可见子节点
                        if (state == Qt.CheckState.Unchecked
                                or not filter_active
                                or not child.isHidden()):
                            child.setCheckState(0, state)
            else:
                parent = item.parent()
                if parent:
                    real = [
                        parent.child(i) for i in range(parent.childCount())
                        if parent.child(i).data(0, Qt.ItemDataRole.UserRole) != PLACEHOLDER_DATA
                    ]
                    if real:
                        checked = sum(
                            1 for c in real if c.checkState(0) == Qt.CheckState.Checked
                        )
                        if checked == len(real):
                            parent.setCheckState(0, Qt.CheckState.Checked)
                        elif checked == 0:
                            parent.setCheckState(0, Qt.CheckState.Unchecked)
                        else:
                            parent.setCheckState(0, Qt.CheckState.PartiallyChecked)
        finally:
            self.tree.blockSignals(False)

        # 勾选变化会改变"仅显示已勾选对象"的可见范围和已勾选计数
        self.apply_filter()

        # 勾选变化时自动同步到当前配置（selected_objects）
        if self.current_profile:
            self.profiles.setdefault(self.current_profile, {})["selected_objects"] = (
                self._collect_selections()
            )
            self._write_config()

    # ── 浏览目录 / 导出 ─────────────────────────────
    def _collect_git_config(self):
        options = {
            "enabled": self.git_group.isChecked(),
            "url": self.git_url.text().strip(),
            "branch": self.git_branch.text().strip(),
            "folder": self.git_folder.text().strip(),
            "username": self.git_username.text().strip(),
            "password_protected": protect_secret(self.git_password.text()),
        }
        validate_git_config(options)
        return options

    def start_git_upload(self):
        if self._restore_running():
            return
        if getattr(self, "compare_worker", None) and self.compare_worker.isRunning():
            QMessageBox.warning(self, "对比进行中", "请等待对比结束后再上传。")
            return
        try:
            options = self._collect_git_config()
            if not options["enabled"] or not self.dir_path.text().strip():
                raise ValueError("请启用 Git 上传并填写备份目录")
        except Exception as error:
            QMessageBox.critical(self, "Git 配置错误", str(error))
            return
        if not self._prompt_git_message(options):
            return
        self.btn_git_upload.setEnabled(False)
        self.btn_export.setEnabled(False)
        self.btn_all_export.setEnabled(False)
        self.git_worker = GitUploadWorker(replace_text(self.dir_path.text().strip()), options)
        self.git_worker.log.connect(self.log_output.append)
        self.git_worker.finished.connect(self.on_git_upload_finished)
        self.git_worker.start()

    def _prompt_git_message(self, options):
        if not options.get("enabled"):
            return True
        message, accepted = QInputDialog.getMultiLineText(
            self, "本次 Git 更新说明", "请输入此次更新说明（留空使用默认说明）：", ""
        )
        if accepted:
            options["commit_message"] = message.strip()
        return accepted

    def on_git_upload_finished(self, success, message):
        self.btn_git_upload.setEnabled(True)
        self.btn_export.setEnabled(True)
        self.btn_all_export.setEnabled(True)
        self.log_output.append(message)
        if success:
            QMessageBox.information(self, "Git 上传完成", message)
        else:
            QMessageBox.critical(self, "Git 上传失败", message)

    def edit_path_replacements(self):
        dialog = PathReplacementDialog(self)
        if dialog.exec():
            self.log_output.append("路径替换设置已保存到本机注册表")

    def browse_directory(self):
        current = replace_text(self.dir_path.text().strip())
        d = QFileDialog.getExistingDirectory(self, "选择备份目录", current)
        if d:
            self.dir_path.setText(d)

    def _restore_running(self):
        if getattr(self, "restore_worker", None) and self.restore_worker.isRunning():
            QMessageBox.warning(self, "任务进行中", "请等待当前数据库脚本任务结束。")
            return True
        return False

    def start_restore(self):
        config = self._script_config("恢复")
        if not config:
            return
        directory = QFileDialog.getExistingDirectory(self, "选择要恢复的备份日期目录（yyyy-mm-dd）",
                                                     replace_text(self.dir_path.text().strip()))
        if not directory:
            return
        try:
            available = scan_backup(directory)
            if not available:
                raise ValueError("该目录没有可恢复的对象 SQL，请选择包含 PACKAGE、FUNCTION 等类型子目录的日期目录。")
        except Exception as error:
            QMessageBox.warning(self, "无法恢复", str(error))
            return
        dialog = RestoreDialog(directory, available, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected = dialog.selected_types()
        if not selected:
            QMessageBox.warning(self, "未选择类型", "请至少勾选一种对象类型。")
            return
        count = sum(len(available[kind]) for kind in selected)
        reply = QMessageBox.warning(self, "确认恢复到当前数据库",
            f"目标：{config['user']}@{config['conn_str']}\n备份：{directory}\n"
            f"对象类型：{', '.join(selected)}\nSQL 文件数：{count}\n\n"
            "将执行备份 DDL，覆盖可替换对象的定义；显式源 schema 限定名映射到目标用户。\n"
            "Oracle DDL 自动提交，不能回滚。发生错误将停止，已执行的修改保留。\n确定开始恢复？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.Yes:
            self._start_script_worker(RestoreWorker(config, directory, selected), "恢复")

    def _script_busy(self, action):
        if any(getattr(self, name, None) and getattr(self, name).isRunning()
               for name in ("worker", "all_worker", "git_worker", "compare_worker", "restore_worker")):
            QMessageBox.warning(self, "任务进行中", f"请等待当前任务结束后再{action}。")
            return True
        return False

    def _script_config(self, action):
        if self._script_busy(action):
            return
        config = {"user": self.u_name.text().strip(), "password": self.u_pwd.text(),
                  "conn_str": self.conn_str.text().strip()}
        if not all(config.values()):
            QMessageBox.warning(self, "连接配置不完整", f"请先填写要{action}的目标数据库连接配置。")
            return
        return config

    def _sql_profiles(self):
        """SQL 执行可选配置；当前界面配置即使是未保存的新配置也加入候选。"""
        profiles = {name: dict(profile) for name, profile in self.profiles.items()}
        current = self.combo_profile.currentText().strip() or self.current_profile
        if current:
            profile = dict(profiles.get(current, {}))
            profile.update({
                "user": self.u_name.text().strip(),
                "password": self.u_pwd.text(),
                "conn_str": self.conn_str.text().strip(),
            })
            profiles[current] = profile
        elif profiles:
            current = next(iter(profiles))
        return profiles, current

    def start_execute_sql(self):
        if self._script_busy("执行 SQL"):
            return
        profiles, current = self._sql_profiles()
        if not profiles:
            QMessageBox.warning(self, "没有配置", "请先填写或保存一个数据库连接配置。")
            return
        start_dir = self.last_sql_dir or self.dir_path.text().strip()
        sql_selections = dict(self.sql_file_selections)
        for directory, selected_files in self.sql_file_selections.items():
            sql_selections.setdefault(sql_selection_key(replace_text(directory)), selected_files)
        dialog = ExecuteSqlDialog(profiles, current, start_dir, sql_selections, self)
        dialog.execute_requested.connect(lambda result: self.start_sql_execution(result, profiles))
        self.execute_sql_dialog = dialog
        try:
            dialog.exec()
        finally:
            if getattr(self, "execute_sql_dialog", None) is dialog:
                self.execute_sql_dialog = None

    def start_sql_execution(self, result, profiles):
        """Start the SQL worker while keeping its selection dialog open."""
        if self._script_busy("执行 SQL"):
            return
        directory = result["directory"]
        files = result["files"]
        self.last_sql_dir = directory
        self.sql_file_selections[sql_selection_key(directory)] = [path.name for path in files]
        self._write_config()

        configs = []
        for name in result["names"]:
            profile = profiles[name]
            configs.append({
                "name": name,
                "user": profile["user"].strip(),
                "password": profile["password"],
                "conn_str": profile["conn_str"].strip(),
            })
        dialog = getattr(self, "execute_sql_dialog", None)
        if dialog:
            dialog.set_execution_running(True)
        self._start_script_worker(
            DatabaseScriptWorker(execute_sql_files_for_configs, configs, files), "SQL 执行")

    def _start_script_worker(self, worker, action):
        self._script_action = action
        self._restore_disabled_widgets = [self.combo_profile, self.btn_save_profile, self.btn_delete_profile,
            self.u_name, self.u_pwd, self.conn_str, self.btn_connect, self.btn_restore, self.btn_execute_sql,
            self.btn_export, self.btn_all_export, self.btn_compare, self.btn_git_upload,
            self.tree, self.tabs]
        for widget in self._restore_disabled_widgets:
            widget.setEnabled(False)
        self.progress_bar.setValue(0)
        self.log_output.clear()
        self.restore_worker = worker
        self.restore_worker.progress.connect(self.progress_bar.setValue)
        self.restore_worker.log.connect(self.log_output.append)
        self.restore_worker.finished.connect(self.on_restore_finished)
        self.restore_worker.start()

    def on_restore_finished(self, success, message):
        for widget in self._restore_disabled_widgets:
            widget.setEnabled(True)
        dialog = getattr(self, "execute_sql_dialog", None)
        if dialog:
            dialog.set_execution_running(False)
        self._loaded_table_identity = None
        self._build_tree(saved_selections=self._collect_selections())
        self.log_output.append(message)
        parent = dialog if dialog and self._script_action == "SQL 执行" else self
        if success:
            QMessageBox.information(parent, f"{self._script_action}完成", message)
        else:
            QMessageBox.critical(parent, f"{self._script_action}未完成", message)

    def start_comparison(self):
        if self._restore_running():
            return
        if any(getattr(self, name, None) and getattr(self, name).isRunning()
               for name in ("worker", "all_worker", "git_worker", "compare_worker")):
            QMessageBox.warning(self, "任务进行中", "请等待当前任务结束后再生成修改说明。")
            return
        daily = self.daily_subdir.isChecked()
        if not daily and not self.git_group.isChecked():
            QMessageBox.warning(self, "无法对比", "无法对比：请勾选“按日建目录”或“备份完成后上传 Git”。")
            return
        if not self.dir_path.text().strip():
            QMessageBox.warning(self, "无法对比", "请先选择备份目录。")
            return
        try:
            options = {} if daily else self._collect_git_config()
        except Exception as error:
            QMessageBox.critical(self, "Git 对比配置错误", str(error))
            return
        self.btn_compare.setEnabled(False)
        self.btn_export.setEnabled(False)
        self.btn_all_export.setEnabled(False)
        self.btn_git_upload.setEnabled(False)
        self.compare_worker = CompareWorker(replace_text(self.dir_path.text().strip()), daily, options)
        self.compare_worker.log.connect(self.log_output.append)
        self.compare_worker.finished.connect(self.on_comparison_finished)
        self.compare_worker.start()

    def on_comparison_finished(self, success, message):
        self.btn_compare.setEnabled(True)
        self.btn_export.setEnabled(True)
        self.btn_all_export.setEnabled(True)
        self.btn_git_upload.setEnabled(True)
        if success:
            self._open_comparison_report(message)
        else:
            self.log_output.append(message)
            QMessageBox.warning(self, "无法对比", message)

    def _open_comparison_report(self, path):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(path))):
            QMessageBox.warning(self, "无法打开修改说明", f"修改说明已保存，但无法使用系统默认应用打开，请手动打开：\n{path}")

    def _collect_export_targets(self):
        """收集导出目标，尊重筛选隐藏状态：被隐藏的对象不导出。"""
        existing = {}
        if self.current_profile and self.current_profile in self.profiles:
            existing = self.profiles[self.current_profile].get("selected_objects", {})

        selected = {}
        root = self.tree.invisibleRootItem()
        for i in range(root.childCount()):
            cat = root.child(i)
            oracle_type = cat.data(0, Qt.ItemDataRole.UserRole)
            state = cat.checkState(0)
            if state == Qt.CheckState.Unchecked:
                continue

            real_children = [
                cat.child(j) for j in range(cat.childCount())
                if cat.child(j).data(0, Qt.ItemDataRole.UserRole) != PLACEHOLDER_DATA
            ]
            has_hidden = any(c.isHidden() for c in real_children)

            if not real_children:
                # 子节点未展开（占位符）
                if state == Qt.CheckState.Checked:
                    selected[oracle_type] = None        # 全量，worker 侧应用筛选
                else:
                    # PartiallyChecked + 未展开 → 用已保存的具体名称
                    saved = existing.get(oracle_type)
                    if saved == "__ALL__":
                        selected[oracle_type] = None
                    elif isinstance(saved, list) and saved:
                        selected[oracle_type] = saved
            elif state == Qt.CheckState.Checked and not has_hidden:
                selected[oracle_type] = None            # 已展开且无隐藏 → 全量
            else:
                # PartiallyChecked 或 Checked 但有隐藏项 → 仅可见勾选项
                names = [
                    c.text(0) for c in real_children
                    if c.checkState(0) == Qt.CheckState.Checked and not c.isHidden()
                ]
                if names:
                    selected[oracle_type] = names

        return selected

    def on_export_btn_clicked(self):
        if hasattr(self, "worker") and self.worker.isRunning():
            self._stop_export()
        else:
            self.start_export()

    def _stop_export(self):
        self.worker.requestInterruption()
        self.btn_export.setEnabled(False)
        self.log_output.append("正在停止，请稍候...")

    def start_export(self):
        if self._restore_running():
            return
        if getattr(self, "compare_worker", None) and self.compare_worker.isRunning():
            QMessageBox.warning(self, "对比进行中", "请等待对比结束后再导出。")
            return
        if not self.u_name.text() or not self.u_pwd.text() or not self.conn_str.text():
            QMessageBox.critical(self, "错误", "数据库连接配置不能为空")
            return
        if not self.dir_path.text():
            QMessageBox.critical(self, "错误", "备份目录不能为空")
            return

        if not self._ensure_table_data_loaded():
            return

        selected = self._collect_export_targets()
        try:
            table_exports = self._collect_table_exports(validate_where=True)
            git_config = self._collect_git_config()
        except Exception as e:
            QMessageBox.critical(self, "导出配置错误", str(e))
            return
        if not self._prompt_git_message(git_config):
            return
        self.btn_export.setText("停止导出")
        self.btn_export.setStyleSheet(
            "background-color: #f44336; color: white; font-weight: bold; "
            "min-height: 30px; min-width: 120px;"
        )
        self.btn_export.setEnabled(True)
        self.btn_all_export.setEnabled(False)
        self.btn_git_upload.setEnabled(False)
        self.progress_bar.setValue(0)
        self.log_output.clear()

        db_cfg = {
            "user": self.u_name.text(),
            "password": self.u_pwd.text(),
            "conn_str": self.conn_str.text(),
        }
        self.worker = BackupWorker(
            db_cfg, replace_text(self.dir_path.text()), selected,
            name_filter=self.filter_input.text().strip(),
            table_exports=table_exports,
            daily_subdir=self.daily_subdir.isChecked(),
            git_config=git_config,
        )
        self.worker.progress.connect(self.progress_bar.setValue)
        self.worker.log.connect(self.log_output.append)
        self.worker.finished.connect(self.on_export_finished)
        self.worker.report_ready.connect(self._open_comparison_report)
        self.worker.start()

    def on_export_finished(self, success, msg):
        self.btn_git_upload.setEnabled(True)
        self.btn_export.setEnabled(True)
        self.btn_export.setText("导出当前配置")
        self.btn_export.setStyleSheet(
            "background-color: #4CAF50; color: white; font-weight: bold; "
            "min-height: 30px; min-width: 120px;"
        )
        self.btn_all_export.setEnabled(True)
        if success:
            QMessageBox.information(self, "完成", msg)
        else:
            QMessageBox.critical(self, "导出失败", msg)

    # ── 导出所有配置 ─────────────────────────────────
    def on_all_export_btn_clicked(self):
        if hasattr(self, "all_worker") and self.all_worker.isRunning():
            self._stop_all_export()
        else:
            self.start_all_export()

    def _stop_all_export(self):
        self.all_worker.requestInterruption()
        self.btn_all_export.setEnabled(False)
        self.log_output.append("正在停止，请稍候...")

    def start_all_export(self):
        if self._restore_running():
            return
        if getattr(self, "compare_worker", None) and self.compare_worker.isRunning():
            QMessageBox.warning(self, "对比进行中", "请等待对比结束后再导出。")
            return
        if not self.profiles:
            QMessageBox.warning(self, "提示", "没有任何已保存的配置")
            return
        dialog = AllExportDialog(self.profiles, self, export_groups=self.export_groups,
                                 save_groups=self._save_export_groups)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected_names = dialog.selected_names()
        if not selected_names:
            QMessageBox.warning(self, "提示", "请至少勾选一个配置")
            return
        profiles = {name: dict(self.profiles[name], git=dict(self.profiles[name].get("git", {})))
                    for name in selected_names}
        commit_message = dialog.commit_message()
        for profile in profiles.values():
            profile["export_dir"] = replace_text(profile.get("export_dir", ""))
            profile["git"]["commit_message"] = commit_message
        self.btn_all_export.setText("停止")
        self.btn_all_export.setStyleSheet(
            "background-color: #f44336; color: white; font-weight: bold; "
            "min-height: 30px; min-width: 120px;"
        )
        self.btn_all_export.setEnabled(True)
        self.btn_export.setEnabled(False)
        self.btn_git_upload.setEnabled(False)
        self.progress_bar.setValue(0)
        self.log_output.clear()
        missing = [n for n, p in profiles.items() if not p.get("export_dir", "").strip()]
        if missing:
            self.log_output.append(f"注意：以下配置未设置备份目录，将跳过：{', '.join(missing)}")
        self.all_worker = AllProfilesWorker(profiles)
        self.all_worker.progress.connect(self.progress_bar.setValue)
        self.all_worker.log.connect(self.log_output.append)
        self.all_worker.finished.connect(self.on_all_export_finished)
        self.all_worker.start()

    def on_all_export_finished(self, success, msg):
        self.btn_git_upload.setEnabled(True)
        self.btn_all_export.setEnabled(True)
        self.btn_all_export.setText("导出所有配置")
        self.btn_all_export.setStyleSheet(
            "background-color: #2196F3; color: white; font-weight: bold; "
            "min-height: 30px; min-width: 120px;"
        )
        self.btn_export.setEnabled(True)
        if success:
            QMessageBox.information(self, "完成", msg)
        else:
            QMessageBox.warning(self, "部分配置未完成", msg)

    # ── 删除配置 ─────────────────────────────────────
    def delete_current_profile(self):
        name = self.combo_profile.currentText().strip()
        if not name or name not in self.profiles:
            return
        del self.profiles[name]
        for members in self.export_groups.values():
            if name in members:
                members.remove(name)
        idx = self.combo_profile.findText(name)
        if idx >= 0:
            self.combo_profile.blockSignals(True)
            self.combo_profile.removeItem(idx)
            self.combo_profile.blockSignals(False)
        if self.current_profile == name:
            self.current_profile = ""
        self._write_config()
        self.log_output.append(f"配置 [{name}] 已删除")
        if self.profiles:
            self._load_profile(next(iter(self.profiles)))
        else:
            self.combo_profile.setEditText("")
            self._build_tree()
            self._build_table_data_grid()

    def closeEvent(self, event):
        if any(getattr(self, name, None) and getattr(self, name).isRunning()
               for name in ("worker", "all_worker", "git_worker", "compare_worker", "restore_worker")):
            QMessageBox.warning(self, "任务进行中", "请等待当前任务结束后再关闭程序。")
            event.ignore()
            return
        if self.db_manager:
            self.db_manager.close()
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    try:
        install_bundled_bc()
    except OSError as error:
        QMessageBox.critical(None, "无法初始化 BeyondCompare", f"请将程序放在可写目录：{error}")
        sys.exit(2)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())

