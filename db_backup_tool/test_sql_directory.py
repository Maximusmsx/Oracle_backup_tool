import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication
import main
import sql_directory


CONFIG = {"user": "new", "password": "x", "conn_str": "target"}


class SqlDirectoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.db = MagicMock()
        self.db.connect.return_value = True, "ok"
        self.cursor = self.db.conn.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = ("NEW", "NEW")
        self.cursor.warning = None
        self.manager = self.enterContext(patch.object(sql_directory, "DatabaseManager", return_value=self.db))

    def write_sql(self, name, text):
        path = self.directory / name
        path.write_text(text, encoding="utf-8-sig")
        return path

    def test_files_run_in_name_order_and_dependencies_are_checked_after_batch(self):
        last = self.write_sql("02_package.sql", "CREATE OR REPLACE PACKAGE P AS C CONSTANT NUMBER := 1; END;\n/")
        first = self.write_sql("01_function.SQL", "CREATE OR REPLACE FUNCTION F RETURN NUMBER AS BEGIN RETURN P.C; END;\n/")
        self.write_sql("README.txt", "ignored")
        (self.directory / "nested").mkdir()
        self.write_sql("nested/ignored.sql", "DROP TABLE T;")
        self.write_sql("03_update.sql", "CREATE TABLE T (TYPE NUMBER); INSERT INTO T VALUES (1);")

        compiled = set()
        def execute(sql, bindings=None):
            if sql.startswith("CREATE OR REPLACE FUNCTION"):
                raise RuntimeError("ORA-24344: success with compilation error")
            if sql.startswith("ALTER FUNCTION"):
                compiled.add("F")
            if sql.startswith("SELECT status"):
                status = "INVALID" if bindings[1] == "F" and "F" not in compiled else "VALID"
                self.cursor.fetchone.return_value = (status,)

        self.cursor.execute.side_effect = execute
        files = sql_directory.list_sql_files(self.directory)
        self.assertEqual(files[:2], [first, last])
        progress = Mock()
        self.assertIn("3 个 SQL 文件", sql_directory.execute_sql_files(CONFIG, files, progress, Mock()))
        commands = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertTrue(commands[1].endswith("END;"))
        self.assertTrue(commands[2].startswith("CREATE OR REPLACE PACKAGE"))
        self.assertEqual(commands[3:5], ["CREATE TABLE T (TYPE NUMBER)", "INSERT INTO T VALUES (1)"])
        self.assertIn('ALTER FUNCTION "F" COMPILE', commands[5:])
        self.db.conn.commit.assert_called_once()
        self.db.close.assert_called_once()
        self.assertEqual(progress.call_args.args, (100,))

    def test_parse_failure_prevents_connection_and_database_error_stops_batch(self):
        first = self.write_sql("01.sql", "INSERT INTO T VALUES (1);")
        broken = self.write_sql("02.sql", "INSERT INTO T VALUES ('unfinished);")
        with self.assertRaisesRegex(ValueError, "02.sql"):
            sql_directory.execute_sql_files(CONFIG, [first, broken], Mock(), Mock())
        self.manager.assert_not_called()

        broken = self.write_sql("02.sql", "UPDATE T SET X = 2; DELETE FROM T;")
        third = self.write_sql("03.sql", "DROP TABLE T;")
        def execute(sql):
            if sql.startswith("UPDATE"):
                raise RuntimeError("ORA-00904")
        self.cursor.execute.side_effect = execute
        with self.assertRaisesRegex(RuntimeError, "02.sql 第 1 条.*ORA-00904"):
            sql_directory.execute_sql_files(CONFIG, [first, broken, third], Mock(), Mock())
        commands = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertEqual(len(commands), 3)
        self.db.conn.commit.assert_not_called()
        self.db.close.assert_called_once()

    def test_execute_for_configs_runs_in_order_and_scales_progress(self):
        configs = [dict(CONFIG, name="当前"), dict(CONFIG, name="其他")]
        files = [self.write_sql("01.sql", "SELECT 1 FROM DUAL;")]
        calls = []

        def fake_execute(config, files_arg, progress, log):
            calls.append((config["name"], files_arg))
            progress(100)

        progress = Mock()
        with patch.object(sql_directory, "execute_sql_files", side_effect=fake_execute):
            message = sql_directory.execute_sql_files_for_configs(configs, files, progress, Mock())
        self.assertEqual(calls, [("当前", files), ("其他", files)])
        self.assertEqual([call.args[0] for call in progress.call_args_list], [50, 100])
        self.assertIn("2 个配置", message)

    def test_execute_sql_dialog_defaults(self):
        app = QApplication.instance() or QApplication([])
        self.write_sql("01.sql", "SELECT 1 FROM DUAL;")
        self.write_sql("02.sql", "SELECT 2 FROM DUAL;")
        self.write_sql("03.sql", "SELECT 3 FROM DUAL;")
        profiles = {
            "当前": dict(CONFIG),
            "其他": {"user": "other", "password": "x", "conn_str": "otherdb"},
        }
        key = main.sql_selection_key(str(self.directory))
        dialog = main.ExecuteSqlDialog(
            profiles, "当前", str(self.directory), {key: ["02.sql"]})
        try:
            self.assertEqual(dialog.path_edit.text(), str(self.directory))
            config_states = {
                dialog.config_tree.topLevelItem(row).text(0):
                    dialog.config_tree.topLevelItem(row).checkState(0)
                for row in range(dialog.config_tree.topLevelItemCount())
            }
            self.assertEqual(config_states, {"当前": Qt.CheckState.Checked, "其他": Qt.CheckState.Unchecked})
            file_states = {
                dialog.file_list.topLevelItem(row).text(0):
                    dialog.file_list.topLevelItem(row).checkState(0)
                for row in range(dialog.file_list.topLevelItemCount())
            }
            self.assertEqual(file_states, {
                "01.sql": Qt.CheckState.Unchecked,
                "02.sql": Qt.CheckState.Checked,
                "03.sql": Qt.CheckState.Unchecked,
            })
            emitted = Mock()
            dialog.execute_requested.connect(emitted)
            dialog.show()
            dialog._confirm()
            self.assertTrue(dialog.isVisible())
            self.assertEqual(dialog.result_data["names"], ["当前"])
            self.assertEqual(dialog.result_data["directory"], os.path.normpath(str(self.directory)))
            self.assertEqual([path.name for path in dialog.result_data["files"]], ["02.sql"])
            emitted.assert_called_once_with(dialog.result_data)
        finally:
            dialog.close()

        unsaved = main.ExecuteSqlDialog(profiles, "当前", str(self.directory), {})
        try:
            self.assertTrue(all(
                unsaved.file_list.topLevelItem(row).checkState(0) == Qt.CheckState.Checked
                for row in range(unsaved.file_list.topLevelItemCount())
            ))
        finally:
            unsaved.close()

    def test_inspect_sql_file_uses_create_header_not_filename(self):
        path = self.write_sql(
            "02_wrong_name.sql",
            "CREATE OR REPLACE PACKAGE BODY real_pkg AS\nBEGIN NULL; END;\n/")
        objects, error = sql_directory.inspect_sql_file(path)
        self.assertEqual(error, "")
        self.assertEqual(objects, [{"owner": None, "type": "PACKAGE BODY", "name": "REAL_PKG"}])

    def test_fetch_object_source_uses_source_for_plsql_and_metadata_for_other_objects(self):
        self.cursor.fetchall.return_value = [("PACKAGE BODY real_pkg AS\n",), ("BEGIN NULL; END;\n",)]
        source = sql_directory.fetch_object_source(CONFIG, "PACKAGE BODY", "REAL_PKG")
        self.assertEqual(source, "CREATE OR REPLACE PACKAGE BODY real_pkg AS\nBEGIN NULL; END;\n")

        self.db.get_ddl.return_value = "CREATE TABLE T (X NUMBER);\n"
        ddl = sql_directory.fetch_object_source(CONFIG, "TABLE", "T")
        self.assertEqual(ddl, "CREATE TABLE T (X NUMBER);\n")
        self.db.get_ddl.assert_called_once_with("TABLE", "T")

    def test_compare_object_fetches_parsed_database_object_and_launches_bc(self):
        app = QApplication.instance() or QApplication([])
        path = self.write_sql(
            "02_wrong_name.sql",
            "CREATE OR REPLACE PACKAGE BODY real_pkg AS\nBEGIN NULL; END;\n/")
        dialog = main.ExecuteSqlDialog({"当前": dict(CONFIG)}, "当前", str(self.directory), {})
        try:
            item = dialog.file_list.topLevelItem(0)
            self.assertIn("REAL_PKG（PACKAGE BODY）", item.text(1))
            self.assertEqual(dialog.file_list.itemWidget(item, 2).text(), "差异对比")
            left = self.directory / "db_left.sql"
            left.write_text("database source", encoding="utf-8")
            with patch.object(main, "fetch_object_source", return_value="database source") as fetch, \
                    patch.object(main, "write_database_source", return_value=left) as write_left, \
                    patch.object(main, "launch_compare") as launch:
                dialog.compare_object(item)
            fetch.assert_called_once_with(CONFIG, "PACKAGE BODY", "REAL_PKG")
            write_left.assert_called_once_with("database source", "PACKAGE BODY", "REAL_PKG")
            launch.assert_called_once_with(left, path)
        finally:
            dialog.close()

    def test_button_uses_selection_dialog_and_starts_selected_configs(self):
        app = QApplication.instance() or QApplication([])
        path = self.write_sql("01.sql", "SELECT 1 FROM DUAL;")
        self.enterContext(patch.object(main, "CONFIG_FILE", str(self.directory / "config.json")))
        window = main.MainWindow()
        other = {"user": "other", "password": "y", "conn_str": "otherdb"}
        window.profiles = {"当前": dict(CONFIG), "其他": dict(other)}
        window.current_profile = "当前"
        window.combo_profile.addItem("当前")
        window.combo_profile.addItem("其他")
        window.combo_profile.setCurrentIndex(0)
        window.u_name.setText(CONFIG["user"])
        window.u_pwd.setText(CONFIG["password"])
        window.conn_str.setText(CONFIG["conn_str"])
        window.last_sql_dir = str(self.directory)

        dialog = Mock()
        dialog.exec.return_value = main.QDialog.DialogCode.Rejected
        with patch.object(main, "ExecuteSqlDialog", return_value=dialog) as factory, \
                patch.object(window, "_start_script_worker") as start:
            window.btn_execute_sql.click()
            start.assert_not_called()
            dialog.execute_requested.connect.assert_called_once()

            profiles, current, start_dir, selections, parent = factory.call_args.args
            window.execute_sql_dialog = dialog
            window.start_sql_execution({
                "names": ["当前", "其他"],
                "directory": str(self.directory),
                "files": [path],
            }, profiles)

        dialog.set_execution_running.assert_called_once_with(True)
        self.assertIs(window.execute_sql_dialog, dialog)
        self.assertEqual(current, "当前")
        self.assertEqual(start_dir, str(self.directory))
        self.assertEqual(profiles["当前"]["user"], CONFIG["user"])
        self.assertIs(parent, window)
        worker, action = start.call_args.args
        configs, files = worker.task_args
        self.assertEqual([config["name"] for config in configs], ["当前", "其他"])
        self.assertEqual(configs[1]["conn_str"], "otherdb")
        self.assertEqual(files, [path])
        self.assertEqual(action, "SQL 执行")

        saved = json.loads((self.directory / "config.json").read_text(encoding="utf-8"))
        key = main.sql_selection_key(str(self.directory))
        self.assertEqual(saved["last_sql_dir"], str(self.directory))
        self.assertEqual(saved["sql_file_selections"][key], ["01.sql"])
        window.close()


if __name__ == "__main__":
    unittest.main()
