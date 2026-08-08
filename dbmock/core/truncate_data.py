"""清空 warehouse 数据库所有表数据，保留表结构（恢复到 init_db 之后的状态）。"""

import asyncio

import asyncmy
from loguru import logger

from .init_db import MyInit, MySQLCfg, prepare


async def main() -> None:
    cfg = MySQLCfg(
        host="127.0.0.1",
        port=3306,
        user="root",
        password="123321",
    )
    conn_conf = cfg.model_dump()

    # 获取所有 SQL 文件名 -> 数据库名
    db_sql_orm = prepare()
    db_names = {db_name for db_name, _, _ in db_sql_orm}

    for db_name in db_names:
        conn = await asyncmy.connect(**conn_conf, db=db_name, autocommit=True)
        try:
            # 获取所有表名
            async with conn.cursor() as cur:
                await cur.execute("SHOW TABLES")
                tables = [row[0] async for row in cur]

            if not tables:
                logger.info("数据库 {} 无表，跳过", db_name)
                continue

            # 禁用外键检查后 TRUNCATE
            async with conn.cursor() as cur:
                await cur.execute("SET FOREIGN_KEY_CHECKS = 0")
                for table in tables:
                    await cur.execute(f"TRUNCATE TABLE `{table}`")
                    logger.info("TRUNCATE {}.{}", db_name, table)
                await cur.execute("SET FOREIGN_KEY_CHECKS = 1")

            logger.info("数据库 {} 清空完成，共 {} 张表", db_name, len(tables))
        finally:
            conn.close()

    logger.info("所有数据库数据已清空")


if __name__ == "__main__":
    asyncio.run(main())
