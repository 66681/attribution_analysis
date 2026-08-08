"""批次6：生成评论反馈分析和市场表现分析的派生事实数据。

依赖 batch1-5 的输出，必须最后执行。
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from loguru import logger
from sqlalchemy import MetaData, func, select

from ..catalogs import (
    AD_PERFORMANCE_CTR_RANGE,
    AD_PERFORMANCE_CVR_RANGE,
    AD_PERFORMANCE_DAILY_IMPRESSION_RANGE,
)
from ..settings import RunContext
from ..utils.loaders import bulk_insert

MONEY_ZERO = Decimal("0.00")
MONEY_QUANT = Decimal("0.01")


def _money(value: Decimal | int | float) -> Decimal:
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def _has_rows(conn, table) -> bool:
    stmt = select(table.c.id).limit(1)
    return conn.execute(stmt).first() is not None


def _load_all_rows(conn, table) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(select(table)).mappings()]


def _flush_buffer(
    conn,
    table,
    buffer: list[dict[str, Any]],
    batch_size: int,
    inserted_total: int,
) -> tuple[int, int]:
    inserted = bulk_insert(conn, table, buffer, batch_size=batch_size)
    if inserted <= 0:
        return 0, inserted_total
    buffer.clear()
    inserted_total += inserted
    return inserted, inserted_total


# ---------------------------------------------------------------------------
# 1. 评论标签关联
# ---------------------------------------------------------------------------

# 标签关键词匹配规则：关键词 -> 匹配到的 tag_id 列表
TAG_KEYWORD_MAP: dict[str, list[int]] = {
    # 商品质量
    "好": [10001],
    "不错": [10001, 10002],
    "质量": [10001],
    "精细": [10003],
    "差": [10004],
    "瑕疵": [10005],
    "做工": [10003],
    "材质": [10002],
    "手感": [10021],
    # 物流
    "物流": [10006, 10008],
    "快": [10006],
    "慢": [10008],
    "包装": [10007, 10009],
    "完好": [10007],
    "破损": [10009],
    # 客服
    "客服": [10010, 10012],
    "回复": [10011],
    "服务": [10010],
    "态度": [10010, 10012],
    # 性价比
    "性价比": [10013],
    "实惠": [10014],
    "贵": [10015],
    "价格": [10014, 10015],
    # 尺码
    "尺码": [10016, 10017, 10018],
    "偏大": [10017],
    "偏小": [10018],
    "合适": [10016],
    # 其他
    "颜色": [10019],
    "描述": [10020],
    "不符": [10020],
    "一般": [10022],
}

# 按情感方向的标签分类
TAGS_BY_SENTIMENT: dict[str, list[int]] = {
    "正向": [10001, 10002, 10003, 10006, 10007, 10010, 10011, 10013, 10014, 10016, 10019, 10021],
    "中性": [10022],
    "负向": [10004, 10005, 10008, 10009, 10012, 10015, 10017, 10018, 10020],
}


def _match_tags_for_comment(
    comment_content: str | None,
    sentiment: str | None,
    comment_id: int,
    seed: int,
) -> list[dict[str, Any]]:
    """基于评论内容和情感方向匹配标签。"""
    matched_tag_ids: set[int] = set()

    # 关键词匹配
    if comment_content:
        for keyword, tag_ids in TAG_KEYWORD_MAP.items():
            if keyword in comment_content:
                matched_tag_ids.update(tag_ids)

    # 情感兜底：至少匹配 1 个同情感方向的标签
    if sentiment and sentiment in TAGS_BY_SENTIMENT:
        sentiment_tags = TAGS_BY_SENTIMENT[sentiment]
        if not matched_tag_ids or (seed + comment_id) % 3 == 0:
            fallback_idx = (seed + comment_id) % len(sentiment_tags)
            matched_tag_ids.add(sentiment_tags[fallback_idx])

    # 确保至少有 1 个标签
    if not matched_tag_ids:
        matched_tag_ids.add(10022)  # "一般般"

    # 限制最多 3 个标签
    sorted_tags = sorted(matched_tag_ids)[:3]

    return [
        {
            "tag_id": tid,
            "tag_name": _TAG_NAME_LOOKUP.get(tid, ""),
            "tag_category": _TAG_CATEGORY_LOOKUP.get(tid, ""),
            "sentiment": _TAG_SENTIMENT_LOOKUP.get(tid, ""),
        }
        for tid in sorted_tags
    ]


# ---------------------------------------------------------------------------
# 2. 评论评分汇总
# ---------------------------------------------------------------------------

DIMENSIONS = ["sku", "spu", "shop", "category", "brand"]


def _dimension_key(dimension: str, comment_row: dict[str, Any]) -> tuple:
    """构建维度聚合键。"""
    if dimension == "sku":
        return ("sku", comment_row["sku_id"])
    if dimension == "spu":
        return ("spu", comment_row["spu_id"])
    if dimension == "shop":
        return ("shop", comment_row["shop_id"])
    if dimension == "category":
        return ("category", comment_row.get("category_id") or 0)
    if dimension == "brand":
        return ("brand", comment_row.get("brand_id") or 0)
    return ("unknown", 0)


# ---------------------------------------------------------------------------
# 3. 投放效果模拟
# ---------------------------------------------------------------------------

AD_IMPRESSION_MIN, AD_IMPRESSION_MAX = AD_PERFORMANCE_DAILY_IMPRESSION_RANGE
AD_CTR_MIN, AD_CTR_MAX = AD_PERFORMANCE_CTR_RANGE
AD_CVR_MIN, AD_CVR_MAX = AD_PERFORMANCE_CVR_RANGE


def _simulate_ad_performance(
    campaign_row: dict[str, Any],
    channel_row: dict[str, Any] | None,
    idx: int,
) -> dict[str, Any]:
    """为单个 campaign+日期生成模拟效果数据。"""
    campaign_id = campaign_row["campaign_id"]
    etl_date_val = campaign_row["etl_date"]
    seed_val = campaign_id * 7919 + idx * 6271

    # 确定性伪随机
    def _det_random(lo: float, hi: float) -> float:
        nonlocal seed_val
        seed_val = (seed_val * 1103515245 + 12345) & 0x7FFFFFFF
        return lo + (hi - lo) * (seed_val % 10000) / 10000.0

    daily_budget = float(campaign_row.get("daily_budget_amount") or 500)
    impression = int(_det_random(AD_IMPRESSION_MIN, AD_IMPRESSION_MAX))
    ctr = Decimal(str(round(_det_random(AD_CTR_MIN, AD_CTR_MAX), 6)))
    click = int(impression * float(ctr))
    cost = _money(min(Decimal(str(daily_budget)), Decimal(str(click)) * campaign_row.get("bid_price", Decimal("1.0"))))
    cvr = Decimal(str(round(_det_random(AD_CVR_MIN, AD_CVR_MAX), 6)))
    conversion = int(click * float(cvr))
    cpc = _money(cost / Decimal(str(click))) if click > 0 else MONEY_ZERO
    cpm = _money(cost / Decimal(str(impression)) * 1000) if impression > 0 else MONEY_ZERO
    cpa = _money(cost / Decimal(str(conversion))) if conversion > 0 else None
    conversion_rate = Decimal(str(round(float(cvr), 6)))

    # 模拟 GMV: 每次转化 80~500 元
    avg_order_value = Decimal(str(80 + (seed_val % 421)))
    gmv = _money(Decimal(str(conversion)) * avg_order_value)
    roi = Decimal(str(round(float(gmv) / float(cost), 4))) if float(cost) > 0 else None
    order_cnt = conversion
    order_user_cnt = max(1, int(conversion * 0.85))
    new_user_cnt = int(conversion * _det_random(0.2, 0.6))
    add_cart_cnt = int(click * _det_random(0.03, 0.12))
    favor_cnt = int(click * _det_random(0.01, 0.05))

    return {
        "campaign_id": campaign_id,
        "channel_id": campaign_row["channel_id"],
        "channel_code": campaign_row.get("channel_code") or (channel_row["channel_code"] if channel_row else None),
        "report_date": etl_date_val,
        "impression_cnt": impression,
        "click_cnt": click,
        "ctr": ctr,
        "cpc": cpc,
        "cpm": cpm,
        "cost_amount": cost,
        "conversion_cnt": conversion,
        "conversion_rate": conversion_rate,
        "cpa": cpa,
        "order_cnt": order_cnt,
        "order_user_cnt": order_user_cnt,
        "gmv": gmv,
        "roi": roi,
        "new_user_cnt": new_user_cnt,
        "add_cart_cnt": add_cart_cnt,
        "favor_cnt": favor_cnt,
        "etl_date": etl_date_val,
    }


# ---------------------------------------------------------------------------
# 4. 渠道销售汇总
# ---------------------------------------------------------------------------

ORDER_SOURCE_TO_CHANNEL_CODE: dict[str, str] = {
    "APP": "BAIDU_SEARCH",
    "H5": "DOUYIN_FEED",
    "PC": "SEO_ORGANIC",
    "MINI_PROGRAM": "WECHAT_MINI",
}


def _build_sales_summary_rows(
    order_rows: list[dict[str, Any]],
    channel_map: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """从订单明细汇总渠道销售数据。"""
    # 按 (stat_date, channel_id, spu_id) 聚合
    aggregates: dict[tuple, dict[str, Any]] = defaultdict(
        lambda: {
            "order_cnt": 0,
            "order_user_ids": set(),
            "sale_sku_cnt": 0,
            "gmv": MONEY_ZERO,
            "origin_gmv": MONEY_ZERO,
            "discount_amount": MONEY_ZERO,
            "activity_discount_amount": MONEY_ZERO,
            "coupon_discount_amount": MONEY_ZERO,
            "refund_cnt": 0,
            "refund_amount": MONEY_ZERO,
            "shop_id": None,
            "category_id": None,
            "brand_id": None,
            "sku_id": None,
        }
    )

    for row in order_rows:
        stat_date = row.get("etl_date")
        if stat_date is None:
            continue

        order_source = row.get("order_source", "APP")
        channel_code = ORDER_SOURCE_TO_CHANNEL_CODE.get(order_source, "SEO_ORGANIC")
        channel = channel_map.get(channel_code)
        channel_id = channel["channel_id"] if channel else None
        channel_type = channel["channel_type"] if channel else order_source

        spu_id = row.get("spu_id") or 0
        key = (stat_date, channel_id, spu_id)

        agg = aggregates[key]
        agg["channel_code"] = channel_code
        agg["channel_type"] = channel_type
        agg["shop_id"] = agg["shop_id"] or row.get("shop_id")
        agg["spu_id"] = spu_id
        agg["sku_id"] = agg["sku_id"] or row.get("sku_id")
        agg["category_id"] = agg["category_id"] or row.get("category_id")
        agg["brand_id"] = agg["brand_id"] or row.get("brand_id")

        agg["order_cnt"] += 1
        agg["order_user_ids"].add(row.get("user_id"))
        agg["sale_sku_cnt"] += int(row.get("sku_num", 0))
        agg["gmv"] += _money(row.get("paid_amount") or 0)
        agg["origin_gmv"] += _money(row.get("order_detail_amount") or 0)
        agg["discount_amount"] += _money(
            (row.get("activity_discount_amount") or 0)
            + (row.get("coupon_discount_amount") or 0)
            + (row.get("points_discount_amount") or 0)
        )
        agg["activity_discount_amount"] += _money(row.get("activity_discount_amount") or 0)
        agg["coupon_discount_amount"] += _money(row.get("coupon_discount_amount") or 0)

        order_status = row.get("order_status", "")
        if order_status in {"拒收退款", "签收后退款"}:
            agg["refund_cnt"] += 1
            agg["refund_amount"] += _money(row.get("paid_amount") or 0)

    summary_seq = 20_000_000
    rows: list[dict[str, Any]] = []
    for (stat_date, channel_id, spu_id), agg in sorted(aggregates.items()):
        summary_seq += 1
        order_cnt = agg["order_cnt"]
        order_user_cnt = len(agg["order_user_ids"])
        refund_cnt = agg["refund_cnt"]
        gmv = agg["gmv"]
        refund_rate = (
            Decimal(str(refund_cnt / order_cnt)).quantize(Decimal("0.0001"))
            if order_cnt > 0
            else None
        )
        avg_order_amount = (
            _money(gmv / Decimal(str(order_user_cnt))) if order_user_cnt > 0 else None
        )

        rows.append(
            {
                "sales_summary_id": summary_seq,
                "stat_date": stat_date,
                "channel_id": channel_id,
                "channel_code": agg.get("channel_code"),
                "channel_type": agg.get("channel_type"),
                "shop_id": agg["shop_id"],
                "spu_id": agg["spu_id"],
                "sku_id": agg["sku_id"],
                "category_id": agg["category_id"],
                "brand_id": agg["brand_id"],
                "order_cnt": order_cnt,
                "order_user_cnt": order_user_cnt,
                "sale_sku_cnt": agg["sale_sku_cnt"],
                "gmv": gmv,
                "origin_gmv": agg["origin_gmv"],
                "discount_amount": agg["discount_amount"],
                "activity_discount_amount": agg["activity_discount_amount"],
                "coupon_discount_amount": agg["coupon_discount_amount"],
                "refund_cnt": refund_cnt,
                "refund_amount": agg["refund_amount"],
                "refund_rate": refund_rate,
                "avg_order_amount": avg_order_amount,
                "is_comparison": 0,
                "comparison_period": None,
                "etl_date": stat_date,
            }
        )

    return rows


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

# 标签查找表（在 run() 中填充）
_TAG_NAME_LOOKUP: dict[int, str] = {}
_TAG_CATEGORY_LOOKUP: dict[int, str] = {}
_TAG_SENTIMENT_LOOKUP: dict[int, str] = {}


def run(ctx: RunContext) -> None:
    logger.info("Run batch6_derived_facts")
    metadata = MetaData()
    metadata.reflect(
        bind=ctx.engine,
        only=[
            "dwd_dim_comment_tag_df",
            "dwd_dim_channel_info_df",
            "dwd_dim_ad_campaign_df",
            "dwd_fact_service_comment_detail_di",
            "dwd_fact_trade_order_detail_di",
            "dwd_fact_service_comment_tag_di",
            "dwd_fact_service_comment_summary_di",
            "dwd_fact_mkt_ad_performance_di",
            "dwd_fact_mkt_sales_summary_di",
        ],
    )
    comment_tag_table = metadata.tables["dwd_dim_comment_tag_df"]
    channel_table = metadata.tables["dwd_dim_channel_info_df"]
    ad_campaign_table = metadata.tables["dwd_dim_ad_campaign_df"]
    comment_detail_table = metadata.tables["dwd_fact_service_comment_detail_di"]
    order_detail_table = metadata.tables["dwd_fact_trade_order_detail_di"]
    comment_tag_rel_table = metadata.tables["dwd_fact_service_comment_tag_di"]
    comment_summary_table = metadata.tables["dwd_fact_service_comment_summary_di"]
    ad_performance_table = metadata.tables["dwd_fact_mkt_ad_performance_di"]
    sales_summary_table = metadata.tables["dwd_fact_mkt_sales_summary_di"]

    with ctx.engine.begin() as conn:
        # --- 1. 评论标签关联 ---
        if _has_rows(conn, comment_tag_rel_table):
            logger.info("comment_tag_rel already has data, skip")
        else:
            tag_rows = _load_all_rows(conn, comment_tag_table)
            if not tag_rows:
                raise ValueError("batch6 缺少评论标签维度数据")

            # 填充全局标签查找表
            for t in tag_rows:
                _TAG_NAME_LOOKUP[t["tag_id"]] = t["tag_name"]
                _TAG_CATEGORY_LOOKUP[t["tag_id"]] = t["tag_category"]
                _TAG_SENTIMENT_LOOKUP[t["tag_id"]] = t["sentiment"]

            comment_rows = _load_all_rows(conn, comment_detail_table)
            if not comment_rows:
                logger.warning("batch6 没有评论数据，跳过评论标签关联")
            else:
                logger.info(
                    "batch6 generating comment tags: tags={} comments={}",
                    len(tag_rows),
                    len(comment_rows),
                )

                tag_rel_buffer: list[dict[str, Any]] = []
                tag_rel_seq = 21_000_000
                tag_rel_inserted = 0

                for idx, comment in enumerate(comment_rows):
                    tags = _match_tags_for_comment(
                        comment.get("comment_content"),
                        comment.get("sentiment"),
                        comment.get("comment_id", 0),
                        idx,
                    )
                    for tag in tags:
                        tag_rel_seq += 1
                        tag_rel_buffer.append(
                            {
                                "comment_tag_rel_id": tag_rel_seq,
                                "comment_detail_id": comment["comment_detail_id"],
                                "comment_id": comment.get("comment_id", 0),
                                "tag_id": tag["tag_id"],
                                "tag_name": tag["tag_name"],
                                "tag_category": tag["tag_category"],
                                "sentiment": tag["sentiment"],
                                "confidence": Decimal("0.8500")
                                + Decimal(str((idx % 15) / 100)),
                                "etl_date": comment.get("etl_date"),
                            }
                        )
                        if len(tag_rel_buffer) >= ctx.gen.batch_size:
                            tag_rel_inserted = _flush_buffer(
                                conn,
                                comment_tag_rel_table,
                                tag_rel_buffer,
                                ctx.gen.batch_size,
                                tag_rel_inserted,
                            )[1]

                flushed = bulk_insert(
                    conn,
                    comment_tag_rel_table,
                    tag_rel_buffer,
                    batch_size=ctx.gen.batch_size,
                )
                tag_rel_inserted += flushed
                logger.info(
                    "batch6 comment_tag_rel: generated_rows={}",
                    tag_rel_inserted,
                )

        # --- 2. 评论评分汇总 ---
        if _has_rows(conn, comment_summary_table):
            logger.info("comment_summary already has data, skip")
        else:
            comment_rows = _load_all_rows(conn, comment_detail_table)
            if not comment_rows:
                logger.warning("batch6 没有评论数据，跳过评论评分汇总")
            else:
                logger.info("batch6 generating comment summary from {} comments", len(comment_rows))

                # 聚合结构: (stat_date, dimension, dimension_id) -> aggregate
                aggs: dict[tuple, dict[str, Any]] = defaultdict(
                    lambda: {
                        "total": 0,
                        "with_image": 0,
                        "with_video": 0,
                        "append": 0,
                        "level_sum": 0,
                        "service_sum": 0,
                        "logistics_sum": 0,
                        "description_sum": 0,
                        "level_1": 0,
                        "level_2": 0,
                        "level_3": 0,
                        "level_4": 0,
                        "level_5": 0,
                        "shop_id": None,
                        "spu_id": None,
                        "sku_id": None,
                        "category_id": None,
                        "brand_id": None,
                    }
                )

                for row in comment_rows:
                    etl_date = row.get("etl_date")
                    if etl_date is None:
                        continue
                    for dim in DIMENSIONS:
                        _, dim_id = _dimension_key(dim, row)
                        key = (etl_date, dim, dim_id)
                        agg = aggs[key]
                        agg["shop_id"] = agg["shop_id"] or row.get("shop_id")
                        agg["spu_id"] = agg["spu_id"] or row.get("spu_id")
                        agg["sku_id"] = agg["sku_id"] or row.get("sku_id")
                        agg["category_id"] = agg["category_id"] or row.get("category_id")
                        agg["brand_id"] = agg["brand_id"] or row.get("brand_id")

                        level = int(row.get("comment_level", 3))
                        agg["total"] += 1
                        agg["with_image"] += 1 if row.get("is_with_image") else 0
                        agg["with_video"] += 1 if row.get("is_with_video") else 0
                        agg["append"] += 1 if row.get("is_append_comment") else 0
                        agg["level_sum"] += level
                        agg["service_sum"] += int(row.get("service_score") or 3)
                        agg["logistics_sum"] += int(row.get("logistics_score") or 3)
                        agg["description_sum"] += int(row.get("description_score") or 3)
                        agg[f"level_{level}"] += 1

                summary_seq = 22_000_000
                summary_buffer: list[dict[str, Any]] = []
                summary_inserted = 0

                for (stat_date, dim, dim_id), agg in sorted(aggs.items()):
                    summary_seq += 1
                    total = agg["total"]
                    avg_level = (
                        Decimal(str(agg["level_sum"] / total)).quantize(Decimal("0.01"))
                        if total > 0
                        else None
                    )
                    avg_service = (
                        Decimal(str(agg["service_sum"] / total)).quantize(Decimal("0.01"))
                        if total > 0
                        else None
                    )
                    avg_logistics = (
                        Decimal(str(agg["logistics_sum"] / total)).quantize(Decimal("0.01"))
                        if total > 0
                        else None
                    )
                    avg_description = (
                        Decimal(str(agg["description_sum"] / total)).quantize(Decimal("0.01"))
                        if total > 0
                        else None
                    )
                    positive_rate = (
                        Decimal(str((agg["level_4"] + agg["level_5"]) / total)).quantize(
                            Decimal("0.0001")
                        )
                        if total > 0
                        else None
                    )
                    negative_rate = (
                        Decimal(str((agg["level_1"] + agg["level_2"]) / total)).quantize(
                            Decimal("0.0001")
                        )
                        if total > 0
                        else None
                    )

                    summary_buffer.append(
                        {
                            "comment_summary_id": summary_seq,
                            "stat_date": stat_date,
                            "stat_dimension": dim,
                            "dimension_id": dim_id,
                            "shop_id": agg["shop_id"],
                            "spu_id": agg["spu_id"],
                            "sku_id": agg["sku_id"],
                            "category_id": agg["category_id"],
                            "brand_id": agg["brand_id"],
                            "comment_total_cnt": total,
                            "comment_with_image_cnt": agg["with_image"],
                            "comment_with_video_cnt": agg["with_video"],
                            "comment_append_cnt": agg["append"],
                            "avg_comment_level": avg_level,
                            "avg_service_score": avg_service,
                            "avg_logistics_score": avg_logistics,
                            "avg_description_score": avg_description,
                            "level_1_cnt": agg["level_1"],
                            "level_2_cnt": agg["level_2"],
                            "level_3_cnt": agg["level_3"],
                            "level_4_cnt": agg["level_4"],
                            "level_5_cnt": agg["level_5"],
                            "positive_rate": positive_rate,
                            "negative_rate": negative_rate,
                            "top_positive_tags_json": None,
                            "top_negative_tags_json": None,
                            "etl_date": stat_date,
                        }
                    )
                    if len(summary_buffer) >= ctx.gen.batch_size:
                        summary_inserted = _flush_buffer(
                            conn,
                            comment_summary_table,
                            summary_buffer,
                            ctx.gen.batch_size,
                            summary_inserted,
                        )[1]

                flushed = bulk_insert(
                    conn,
                    comment_summary_table,
                    summary_buffer,
                    batch_size=ctx.gen.batch_size,
                )
                summary_inserted += flushed
                logger.info("batch6 comment_summary: generated_rows={}", summary_inserted)

        # --- 3. 投放效果 ---
        if _has_rows(conn, ad_performance_table):
            logger.info("ad_performance already has data, skip")
        else:
            ad_campaign_rows = _load_all_rows(conn, ad_campaign_table)
            channel_rows = _load_all_rows(conn, channel_table)
            if not ad_campaign_rows:
                logger.warning("batch6 没有投放活动数据，跳过投放效果生成")
            else:
                logger.info(
                    "batch6 generating ad performance from {} campaign snapshots",
                    len(ad_campaign_rows),
                )
                channel_by_id = {row["channel_id"]: row for row in channel_rows}

                perf_buffer: list[dict[str, Any]] = []
                perf_seq = 23_000_000
                perf_inserted = 0

                for idx, campaign in enumerate(ad_campaign_rows):
                    perf_seq += 1
                    channel = channel_by_id.get(campaign["channel_id"])
                    perf_row = _simulate_ad_performance(campaign, channel, idx)
                    perf_row["ad_performance_id"] = perf_seq
                    perf_buffer.append(perf_row)
                    if len(perf_buffer) >= ctx.gen.batch_size:
                        perf_inserted = _flush_buffer(
                            conn,
                            ad_performance_table,
                            perf_buffer,
                            ctx.gen.batch_size,
                            perf_inserted,
                        )[1]

                flushed = bulk_insert(
                    conn,
                    ad_performance_table,
                    perf_buffer,
                    batch_size=ctx.gen.batch_size,
                )
                perf_inserted += flushed
                logger.info("batch6 ad_performance: generated_rows={}", perf_inserted)

        # --- 4. 渠道销售汇总 ---
        if _has_rows(conn, sales_summary_table):
            logger.info("sales_summary already has data, skip")
        else:
            order_rows = _load_all_rows(conn, order_detail_table)
            channel_rows = _load_all_rows(conn, channel_table)
            if not order_rows:
                logger.warning("batch6 没有订单数据，跳过销售汇总生成")
            else:
                logger.info(
                    "batch6 generating sales summary from {} order rows",
                    len(order_rows),
                )
                channel_map = {row["channel_code"]: row for row in channel_rows}
                summary_rows = _build_sales_summary_rows(order_rows, channel_map)
                inserted = bulk_insert(
                    conn,
                    sales_summary_table,
                    summary_rows,
                    batch_size=ctx.gen.batch_size,
                )
                logger.info("batch6 sales_summary: generated_rows={}", inserted)

    logger.info("batch6_derived_facts completed")
