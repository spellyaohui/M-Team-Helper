"""
数据库自动迁移工具

在应用启动时自动检查数据库结构，如果发现缺失的列则自动添加。
适用于外部部署环境，避免手动执行迁移脚本。
"""

from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError
from database import engine, Base
from utils.logger import scheduler_logger as logger


def get_table_columns(table_name: str) -> set:
    """获取数据库表的所有列名"""
    inspector = inspect(engine)
    try:
        columns = inspector.get_columns(table_name)
        return {col['name'] for col in columns}
    except Exception as e:
        logger.warning(f"获取表 {table_name} 列信息失败: {e}")
        return set()


def get_model_columns(model_class) -> dict:
    """获取模型类定义的所有列及其属性

    返回格式: {列名: 列对象}
    """
    columns = {}
    for column in model_class.__table__.columns:
        columns[column.name] = column
    return columns


def column_to_sql_type(column) -> str:
    """将SQLAlchemy列类型转换为SQL类型字符串"""
    from sqlalchemy import String, Integer, Float, Boolean, DateTime, Text, JSON

    col_type = column.type

    # 处理各种类型
    if isinstance(col_type, String):
        length = col_type.length if col_type.length else 255
        return f"VARCHAR({length})"
    elif isinstance(col_type, Integer):
        return "INTEGER"
    elif isinstance(col_type, Float):
        return "REAL"
    elif isinstance(col_type, Boolean):
        return "BOOLEAN"
    elif isinstance(col_type, DateTime):
        return "DATETIME"
    elif isinstance(col_type, Text):
        return "TEXT"
    elif isinstance(col_type, JSON):
        return "JSON"
    else:
        # 默认返回类型的字符串表示
        return str(col_type)


def get_column_definition(column) -> str:
    """生成列的完整SQL定义"""
    sql_type = column_to_sql_type(column)

    # 构建列定义
    parts = [sql_type]

    # 添加约束
    if not column.nullable:
        parts.append("NOT NULL")

    # 添加默认值
    if column.default is not None:
        default_value = column.default.arg
        if isinstance(default_value, bool):
            parts.append(f"DEFAULT {1 if default_value else 0}")
        elif isinstance(default_value, (int, float)):
            parts.append(f"DEFAULT {default_value}")
        elif isinstance(default_value, str):
            parts.append(f"DEFAULT '{default_value}'")
        elif callable(default_value):
            # 对于函数默认值（如 beijing_now），跳过
            pass

    return " ".join(parts)


def add_missing_column(table_name: str, column_name: str, column):
    """添加缺失的列"""
    try:
        column_def = get_column_definition(column)
        sql = f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_def}"

        logger.info(f"执行SQL: {sql}")

        with engine.connect() as conn:
            conn.execute(text(sql))
            conn.commit()

        logger.info(f"[OK] 成功添加列: {table_name}.{column_name}")
        return True

    except SQLAlchemyError as e:
        logger.error(f"[ERROR] 添加列失败 {table_name}.{column_name}: {e}")
        return False


def backfill_filter_rule_sort_order():
    """为已有规则补全 sort_order（仅对 NULL 生效）"""
    logger.info("检查并填充 filter_rules.sort_order ...")

    with engine.connect() as conn:
        result = conn.execute(text("PRAGMA table_info(filter_rules)"))
        columns = [row[1] for row in result.fetchall()]
        if "sort_order" not in columns:
            logger.info("filter_rules.sort_order 不存在，跳过填充")
            return

        rows = conn.execute(text("SELECT id, sort_order FROM filter_rules ORDER BY id ASC")).fetchall()
        if not rows:
            return

        max_order = -1
        for row in rows:
            order_val = row[1]
            if order_val is not None and order_val > max_order:
                max_order = order_val

        updated = 0
        for row in rows:
            rule_id = row[0]
            order_val = row[1]
            if order_val is None:
                max_order += 1
                conn.execute(
                    text("UPDATE filter_rules SET sort_order = :order WHERE id = :id AND sort_order IS NULL"),
                    {"order": max_order, "id": rule_id}
                )
                updated += 1

        if updated > 0:
            conn.commit()
            logger.info(f"已填充 {updated} 条规则的 sort_order")
        else:
            logger.info("规则 sort_order 已完整，无需填充")


def ensure_download_history_unique_index():
    """去重后为 download_history(account_id, torrent_id) 建立唯一索引。

    已有重复：每个组合只保留 id 最大的一条（最新），再创建索引。
    该逻辑属于 auto_migrate 单一路径，不要再写到 database.run_migrations。
    """
    logger.info("检查 download_history 唯一索引 ...")
    with engine.connect() as conn:
        tables = conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='download_history'"
        )).fetchall()
        if not tables:
            logger.info("download_history 不存在，跳过唯一索引")
            return

        indexes = conn.execute(text("PRAGMA index_list(download_history)")).fetchall()
        names = [row[1] for row in indexes]
        if "uq_history_account_torrent" in names:
            logger.info("唯一索引已存在，跳过")
            return

        deleted = conn.execute(text(
            """
            DELETE FROM download_history
            WHERE id NOT IN (
                SELECT MAX(id) FROM download_history
                GROUP BY account_id, torrent_id
            )
            """
        ))
        removed = deleted.rowcount if deleted.rowcount and deleted.rowcount > 0 else 0
        if removed:
            logger.info(f"已删除 {removed} 条重复下载历史（保留最新）")

        conn.execute(text(
            "CREATE UNIQUE INDEX uq_history_account_torrent "
            "ON download_history (account_id, torrent_id)"
        ))
        conn.commit()
        logger.info("已创建 uq_history_account_torrent 唯一索引")


def ensure_single_admin_index():
    """空库注册只允许一名管理员：对 is_admin=1 建部分唯一索引。

    已有多名管理员时跳过，避免破坏性迁库。
    """
    logger.info("检查 users 单管理员唯一索引 ...")
    with engine.connect() as conn:
        tables = conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
        )).fetchall()
        if not tables:
            logger.info("users 表不存在，跳过单管理员索引")
            return

        indexes = conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='uq_users_single_admin'"
        )).fetchall()
        if indexes:
            logger.info("单管理员唯一索引已存在，跳过")
            return

        admin_count = conn.execute(text(
            "SELECT COUNT(*) FROM users WHERE is_admin = 1"
        )).scalar()
        if admin_count and admin_count > 1:
            logger.warning("已存在多名管理员，跳过单管理员唯一索引")
            return

        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_single_admin "
            "ON users(is_admin) WHERE is_admin = 1"
        ))
        conn.commit()
        logger.info("已创建 uq_users_single_admin 唯一索引")


def check_and_migrate_table(model_class, table_name: str = None) -> dict:
    """检查并迁移单个表

    Returns:
        dict: 迁移结果统计
    """
    if table_name is None:
        table_name = model_class.__tablename__

    logger.info(f"检查表: {table_name}")

    # 获取数据库现有列
    db_columns = get_table_columns(table_name)

    if not db_columns:
        logger.warning(f"表 {table_name} 不存在或无法访问，将通过 Base.metadata.create_all() 创建")
        try:
            model_class.__table__.create(engine, checkfirst=True)
            logger.info(f"[OK] 创建表: {table_name}")
            return {"created": 1, "added": 0, "skipped": 0, "failed": 0}
        except Exception as e:
            logger.error(f"[ERROR] 创建表失败 {table_name}: {e}")
            return {"created": 0, "added": 0, "skipped": 0, "failed": 1}

    # 获取模型定义的列
    model_columns = get_model_columns(model_class)

    # 找出缺失的列
    missing_columns = set(model_columns.keys()) - db_columns

    stats = {"created": 0, "added": 0, "skipped": 0, "failed": 0}

    if not missing_columns:
        logger.info(f"[OK] 表 {table_name} 结构完整，无需迁移")
        stats["skipped"] = len(model_columns)
        return stats

    logger.info(f"发现 {len(missing_columns)} 个缺失的列: {missing_columns}")

    # 添加缺失的列
    for col_name in missing_columns:
        column = model_columns[col_name]
        if add_missing_column(table_name, col_name, column):
            stats["added"] += 1
        else:
            stats["failed"] += 1

    return stats


def auto_migrate_database():
    """自动迁移数据库

    检查所有模型表，添加缺失的列。
    这个函数应该在应用启动时调用。
    """
    logger.info("=" * 60)
    logger.info("开始数据库自动迁移检查")
    logger.info("=" * 60)

    from models import Account, FilterRule, Downloader, SystemSettings, DownloadHistory, AuthSession

    # 定义需要检查的模型（按依赖顺序）
    models = [
        Account,
        Downloader,
        FilterRule,
        SystemSettings,
        DownloadHistory,
        AuthSession,
    ]

    total_stats = {"created": 0, "added": 0, "skipped": 0, "failed": 0}

    try:
        for model in models:
            stats = check_and_migrate_table(model)
            for key in total_stats:
                total_stats[key] += stats[key]
        # 特殊数据修复：为 filter_rules 填充 sort_order
        try:
            backfill_filter_rule_sort_order()
        except Exception as e:
            logger.warning(f"填充规则排序失败: {e}")

        try:
            ensure_download_history_unique_index()
        except Exception as e:
            logger.warning(f"下载历史唯一索引处理失败: {e}")

        try:
            ensure_single_admin_index()
        except Exception as e:
            logger.warning(f"单管理员唯一索引处理失败: {e}")

        logger.info("=" * 60)
        logger.info("数据库迁移检查完成")
        logger.info(f"统计: 创建表={total_stats['created']}, "
                   f"添加列={total_stats['added']}, "
                   f"跳过列={total_stats['skipped']}, "
                   f"失败={total_stats['failed']}")
        logger.info("=" * 60)

        if total_stats['failed'] > 0:
            logger.warning(f"[WARNING] 有 {total_stats['failed']} 个操作失败，请检查日志")
        elif total_stats['added'] > 0 or total_stats['created'] > 0:
            logger.info(f"[OK] 成功完成数据库结构更新")
        else:
            logger.info(f"[OK] 数据库结构已是最新")

        return total_stats['failed'] == 0

    except Exception as e:
        logger.error(f"数据库迁移过程发生异常: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return False


def create_all_tables():
    """创建所有表（如果不存在）"""
    logger.info("创建所有数据库表...")
    try:
        Base.metadata.create_all(bind=engine)
        logger.info("[OK] 数据库表创建完成")
        return True
    except Exception as e:
        logger.error(f"[ERROR] 创建数据库表失败: {e}")
        return False


if __name__ == "__main__":
    # 测试迁移
    auto_migrate_database()
