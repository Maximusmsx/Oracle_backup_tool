"""Run the selected directory's Oracle SQL and PL/SQL scripts."""
from itertools import islice
from pathlib import Path

from backup_restore import (COMPILE_TYPES, RESTORE_TYPES, check_compilation, created_object,
                            identifier, split_sql, sql_tokens)
from db_logic import DatabaseManager


USER_SOURCE_TYPES = {"FUNCTION", "PROCEDURE", "PACKAGE", "PACKAGE BODY",
                     "TRIGGER", "TYPE", "TYPE BODY"}


def list_sql_files(directory):
    return sorted(
        (path for path in Path(directory).iterdir() if path.suffix.lower() == ".sql" and path.is_file()),
        key=lambda path: (path.name.casefold(), path.name),
    )


def sql_create_objects(text):
    """Find CREATE object headers in a script without relying on its file name."""
    objects = []
    pending = None

    def finish(tokens):
        if not tokens:
            return
        words = [token[0].upper() for token in tokens]
        if words[0] != "CREATE":
            return
        owner, key = created_object(tokens, words)
        if key and not any(obj["type"] == key[0] and obj["name"] == key[1] for obj in objects):
            objects.append({"owner": owner, "type": key[0], "name": key[1]})

    for token in sql_tokens(text):
        if token[0].upper() == "CREATE":
            if pending:
                finish(pending)
            pending = [token]
            continue
        if pending is not None:
            pending.append(token)
            if len(pending) >= 12:
                finish(pending)
                pending = None
    if pending:
        finish(pending)
    return objects


def inspect_sql_file(path):
    """Return (created_objects, parse_error) for display in the SQL file list."""
    try:
        return sql_create_objects(path.read_text(encoding="utf-8-sig")), ""
    except (OSError, ValueError) as error:
        return [], str(error)


def fetch_object_source(config, object_type, object_name):
    """Read current-schema object code; PL/SQL uses its stored source text."""
    if object_type not in RESTORE_TYPES:
        raise ValueError(f"暂不支持对比 {object_type} 类型对象")
    db = DatabaseManager(config["user"], config["password"], config["conn_str"])
    try:
        ok, message = db.connect()
        if not ok:
            raise ValueError(f"数据库连接失败：{message}")
        with db.conn.cursor() as cursor:
            cursor.execute("SELECT USER, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM DUAL")
            user, schema = cursor.fetchone()
            if user != schema or user != identifier(config["user"]):
                raise ValueError("实际连接用户或当前 schema 与目标配置不一致")
            if object_type in USER_SOURCE_TYPES:
                cursor.execute(
                    "SELECT text FROM user_source WHERE name = :1 AND type = :2 ORDER BY line",
                    [object_name, object_type],
                )
                rows = cursor.fetchall()
            else:
                rows = []
        if object_type in USER_SOURCE_TYPES:
            if not rows:
                raise ValueError(f"数据库中不存在 {object_type} {object_name}")
            return "CREATE OR REPLACE " + "".join(str(row[0]) for row in rows)
        ddl = db.get_ddl(object_type, object_name)
        if not ddl.strip() or ddl.startswith("-- Error"):
            raise ValueError(ddl.strip() or f"数据库中不存在 {object_type} {object_name}")
        return ddl
    finally:
        db.close()


def execute_sql_files(config, files, progress, log):
    prepared = []
    for path in files:
        try:
            statements = split_sql(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as error:
            raise ValueError(f"{path.name} 无法读取或解析：{error}") from error
        if not statements:
            raise ValueError(f"{path.name} 没有可执行语句")
        prepared.append((path, statements))

    if not prepared:
        raise ValueError("目录中没有 SQL 文件")
    db = DatabaseManager(config["user"], config["password"], config["conn_str"])
    completed = 0
    try:
        ok, message = db.connect()
        if not ok:
            raise ValueError(f"数据库连接失败：{message}")
        with db.conn.cursor() as cursor:
            cursor.execute("SELECT USER, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM DUAL")
            user, schema = cursor.fetchone()
            if user != schema or user != identifier(config["user"]):
                raise ValueError("实际连接用户或当前 schema 与目标配置不一致")
            log(f"执行目标：{user}@{config['conn_str']}，共 {len(prepared)} 个 SQL 文件")
            created = set()
            for path, statements in prepared:
                log(f"正在执行：{path.name}（{len(statements)} 条）")
                for number, sql in enumerate(statements, 1):
                    tokens = list(islice(sql_tokens(sql), 12))
                    words = [token[0].upper() for token in tokens]
                    command = words[0]
                    owner, key = created_object(tokens, words) if command in ("CREATE", "DROP") else (None, None)
                    check_key = key and key[0] in COMPILE_TYPES and owner in (None, schema)
                    try:
                        cursor.execute(sql)
                        warning = cursor.warning
                        if warning and warning.full_code == "DPY-7000" and not check_key:
                            raise ValueError(str(warning))
                    except Exception as error:
                        if command != "CREATE" or not check_key or not any(
                                code in str(error) for code in ("DPY-7000", "ORA-24344")):
                            raise ValueError(f"{path.name} 第 {number} 条语句执行失败：{error}") from error
                    if check_key:
                        if command == "CREATE":
                            created.add(key)
                        else:
                            created.discard(key)
                            if key[0] in ("PACKAGE", "TYPE"):
                                created.discard((key[0] + " BODY", key[1]))
                completed += 1
                progress(completed * 99 // len(prepared))
            check_compilation(cursor, created, log)
        db.conn.commit()
    except Exception as error:
        raise RuntimeError(
            f"{error}\n已执行完 {completed}/{len(prepared)} 个文件；Oracle DDL 和显式提交的修改可能已生效。"
        ) from error
    finally:
        db.close()
    progress(100)
    return f"执行完成，共 {completed} 个 SQL 文件。"


def execute_sql_files_for_configs(configs, files, progress, log):
    """按配置顺序执行同一批 SQL；任一配置失败后停止。"""
    if not configs:
        raise ValueError("未选择执行配置")
    if not files:
        raise ValueError("未选择 SQL 文件")
    total = len(configs)
    completed = 0
    for index, config in enumerate(configs):
        name = config.get("name") or config.get("user") or f"配置{index + 1}"
        base = index * 100 // total
        span = (index + 1) * 100 // total - base

        def scaled_progress(percent, base=base, span=span):
            progress(base + percent * span // 100)

        log(f"[{index + 1}/{total}] 开始执行配置：{name}")
        try:
            execute_sql_files(config, files, scaled_progress, log)
        except Exception as error:
            raise RuntimeError(
                f"配置 [{name}] 执行失败：{error}\n已完成 {completed}/{total} 个配置。"
            ) from error
        completed += 1
        log(f"[{index + 1}/{total}] 配置 [{name}] 执行完成")
    if total == 1:
        return f"执行完成，共 {len(files)} 个 SQL 文件。"
    return f"执行完成，共 {total} 个配置，每个配置 {len(files)} 个 SQL 文件。"
